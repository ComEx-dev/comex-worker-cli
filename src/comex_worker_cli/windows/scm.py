"""Windows Service Control Manager backend using pywin32 + registry reads."""

from __future__ import annotations

import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

from ..errors import ErrorCode, WorkerError
from ..limits import RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS
from ..platform_types import (
    ServiceAccessError,
    ServiceOperationError,
    ServiceRecord,
    ServiceTimeoutError,
)
from .acl import resolve_account_sid

_SERVICES_KEY = r"SYSTEM\CurrentControlSet\Services"
_INSTALL_ID_RE = re.compile(r"install_id=([0-9a-fA-F-]{36})")
_STATE_MAP = {
    1: "stopped", 2: "start_pending", 3: "stop_pending", 4: "running", 5: "continue_pending",
    6: "pause_pending", 7: "paused",
}
_START_MAP = {0: "boot", 1: "system", 2: "auto", 3: "manual", 4: "disabled"}
_ACTION_TYPES = {0: "none", 1: "restart", 2: "reboot", 3: "run_command"}


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WorkerError(ErrorCode.NOT_WINDOWS, "Windows SCM operations require a Windows host.")


def _image_exe(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        end = raw.find('"', 1)
        return raw[1:end] if end > 0 else raw.strip('"')
    return raw.split(" ", 1)[0]


def _parse_failure_actions(data: bytes) -> tuple[tuple[tuple[str, int], ...], int]:
    if len(data) < 16:
        return (), 0
    reset, _reboot_off, _cmd_off, count = struct.unpack_from("<IIII", data, 0)
    if count > 64:
        return (), reset
    start = 16
    if len(data) >= 20:
        candidate = struct.unpack_from("<I", data, 16)[0]
        if 20 <= candidate <= len(data) - 8 * count:
            start = candidate
    if len(data) < start + 8 * count:
        return (), int(reset)
    actions: list[tuple[str, int]] = []
    for i in range(count):
        action_type, delay_ms = struct.unpack_from("<II", data, start + 8 * i)
        actions.append((_ACTION_TYPES.get(action_type, "unknown"), int(delay_ms // 1000)))
    return tuple(actions), int(reset)


def _to_pywin32_start_type(start_type: str) -> int:
    if start_type == "auto":
        return 2
    if start_type == "disabled":
        return 4
    if start_type == "manual":
        return 3
    raise ServiceOperationError("unsupported start type")


class WindowsSCM:
    """Real SCM backend. Only imported/called on Windows."""

    def __init__(self) -> None:
        _require_windows()

    # -- registry reads -------------------------------------------------
    def _read_registry(self, name: str) -> dict[str, object] | None:
        import winreg

        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{_SERVICES_KEY}\\{name}", 0, winreg.KEY_READ)
        except FileNotFoundError:
            return None
        except PermissionError:
            raise ServiceAccessError("scm_inaccessible") from None
        except OSError:
            raise ServiceAccessError("scm_inaccessible") from None
        try:
            def q(value: str, default=None):
                try:
                    return winreg.QueryValueEx(key, value)[0]
                except FileNotFoundError:
                    return default

            raw_image = str(q("ImagePath", "") or "")
            description = str(q("Description", "") or "")
            account = str(q("ObjectName", "") or "")
            start_raw = q("Start", None)
            start_type = _START_MAP.get(int(start_raw), "unknown") if isinstance(start_raw, int) else "unknown"
            failure_raw = q("FailureActions", b"") or b""
            failure_flag = bool(q("FailureActionsOnNonCrashFailures", 0))
            actions, reset = _parse_failure_actions(bytes(failure_raw))
            python_class = ""
            try:
                pkey = winreg.OpenKey(key, "PythonClass", 0, winreg.KEY_READ)
                try:
                    python_class = str(winreg.QueryValueEx(pkey, "")[0])
                finally:
                    winreg.CloseKey(pkey)
            except OSError:
                pass
            install_match = _INSTALL_ID_RE.search(description)
            return {
                "image_path": _image_exe(raw_image),
                "description": description,
                "account": account,
                "start_type": start_type,
                "failure_actions": actions,
                "failure_on_non_crash": failure_flag,
                "failure_reset_seconds": reset,
                "python_class": python_class,
                "install_id": install_match.group(1) if install_match else None,
            }
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass

    def _query_state(self, name: str) -> str:
        import win32service

        hscm = None
        hs = None
        try:
            hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            hs = win32service.OpenService(hscm, name, win32service.SERVICE_QUERY_STATUS)
            status = win32service.QueryServiceStatus(hs)
            return _STATE_MAP.get(int(status[1]), "unknown")
        except win32service.error:
            raise ServiceAccessError("service_state_unavailable") from None
        finally:
            for handle in (hs, hscm):
                if handle is not None:
                    try:
                        win32service.CloseServiceHandle(handle)
                    except Exception:
                        pass

    def query(self, name: str) -> ServiceRecord | None:
        info = self._read_registry(name)
        if info is None:
            return None
        state = self._query_state(name)
        display = ""
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{_SERVICES_KEY}\\{name}", 0, winreg.KEY_READ)
            try:
                display = str(winreg.QueryValueEx(key, "DisplayName")[0])
            finally:
                winreg.CloseKey(key)
        except OSError:
            pass
        return ServiceRecord(
            name=name,
            display_name=display,
            description=str(info["description"]),
            image_path=str(info["image_path"]),
            python_class=str(info["python_class"]),
            account=str(info["account"]) or "LocalSystem",
            start_type=info["start_type"],
            state=state,
            failure_actions=tuple(info["failure_actions"]),
            failure_on_non_crash=bool(info["failure_on_non_crash"]),
            failure_reset_seconds=int(info["failure_reset_seconds"]),
            install_id=info["install_id"],
        )

    def list_names(self, prefix: str) -> list[str]:
        import winreg

        names: list[str] = []
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SERVICES_KEY, 0, winreg.KEY_READ)
        except OSError:
            raise ServiceAccessError("scm_inaccessible") from None
        try:
            index = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, index)
                except OSError:
                    break
                index += 1
                if sub.startswith(prefix):
                    names.append(sub)
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
        return sorted(names)

    # -- mutations -------------------------------------------------------
    def _run_sc(self, args: list[str], *, timeout: float = 15.0) -> None:
        try:
            result = subprocess.run(
                ["sc.exe", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise ServiceOperationError("sc.exe invocation failed") from None
        if result.returncode != 0:
            raise ServiceOperationError(f"sc.exe exited with {result.returncode}")

    def install(
        self,
        *,
        name: str,
        display_name: str,
        description: str,
        image_path: str,
        python_class: str,
        account: str | None,
        password: str | None,
        install_id: str,
        start_type: str = "auto",
    ) -> None:
        import win32service
        import win32serviceutil

        marked_description = f"{description} install_id={install_id}"
        try:
            win32serviceutil.InstallService(
                python_class,
                name,
                display_name,
                startType=_to_pywin32_start_type(start_type),
                userName=account,
                password=password,
                exeName=str(Path(image_path)),
                description=marked_description,
            )
        except Exception as exc:
            code = getattr(exc, "winerror", None)
            if code is None and getattr(exc, "args", None) and isinstance(exc.args[0], int):
                code = exc.args[0]
            if code != 1073:  # ERROR_SERVICE_EXISTS
                try:
                    self.uninstall(name)
                except Exception:
                    pass
            raise ServiceOperationError("service registration failed") from None
        try:
            self.set_recovery(name, RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS, True)
        except Exception:
            # Roll back a half-installed registration so retries are clean.
            try:
                self.uninstall(name)
            except Exception:
                pass
            raise

    def uninstall(self, name: str) -> None:
        self._run_sc(["delete", name])
        # sc delete marks for deletion; removal completes once handles close.

    def set_recovery(
        self,
        name: str,
        actions: tuple[tuple[str, int], ...],
        reset_seconds: int,
        on_non_crash: bool,
    ) -> None:
        action_codes = {"none": 0, "restart": 1, "reboot": 2}
        entries: list[tuple[int, int]] = []
        for action, delay in actions:
            if action not in action_codes or not isinstance(delay, int) or delay < 0:
                raise ServiceOperationError("unsupported recovery action")
            entries.append((action_codes[action], delay * 1000))
        if not entries:
            raise ServiceOperationError("unsupported recovery action")
        import win32service

        hscm = None
        hs = None
        try:
            hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            hs = win32service.OpenService(
                hscm,
                name,
                win32service.SERVICE_CHANGE_CONFIG | win32service.SERVICE_START,
            )
            win32service.ChangeServiceConfig2(
                hs,
                2,  # SERVICE_CONFIG_FAILURE_ACTIONS
                {
                    "ResetPeriod": int(reset_seconds),
                    "RebootMsg": "",
                    "Command": "",
                    "Actions": tuple(entries),
                },
            )
            win32service.ChangeServiceConfig2(hs, 4, bool(on_non_crash))  # SERVICE_CONFIG_FAILURE_ACTIONS_FLAG
        except Exception as exc:
            code = getattr(exc, "winerror", None)
            if code is None and getattr(exc, "args", None) and isinstance(exc.args[0], int):
                code = exc.args[0]
            raise ServiceOperationError(
                f"recovery configuration failed ({code})" if code else "recovery configuration failed"
            ) from None
        finally:
            for handle in (hs, hscm):
                if handle is not None:
                    try:
                        win32service.CloseServiceHandle(handle)
                    except Exception:
                        pass

    def set_start_type(self, name: str, start_type: str) -> None:
        if start_type not in {"auto", "disabled", "manual"}:
            raise ServiceOperationError("unsupported start type")
        self._run_sc(["config", name, "start=", start_type])

    def change_account(self, name: str, account: str, password: str | None) -> None:
        import win32service

        hscm = None
        hs = None
        try:
            hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            hs = win32service.OpenService(hscm, name, win32service.SERVICE_CHANGE_CONFIG)
            win32service.ChangeServiceConfig(
                hs,
                win32service.SERVICE_NO_CHANGE,
                win32service.SERVICE_NO_CHANGE,
                win32service.SERVICE_NO_CHANGE,
                None,
                None,
                0,
                None,
                account,
                password,
                None,
            )
        except Exception:
            raise ServiceOperationError("service account change failed") from None
        finally:
            for handle in (hs, hscm):
                if handle is not None:
                    try:
                        win32service.CloseServiceHandle(handle)
                    except Exception:
                        pass

    def _wait_state(self, name: str, wanted: str, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            state = self._query_state(name)
            if state == wanted:
                return state
            if time.monotonic() >= deadline:
                raise ServiceTimeoutError(state)
            time.sleep(0.25)

    def start(self, name: str, timeout: float) -> str:
        import win32service

        record = self.query(name)
        if record is None:
            raise ServiceOperationError("service_not_found")
        if record.state == "running":
            return "running"
        hscm = None
        hs = None
        try:
            hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            hs = win32service.OpenService(hscm, name, win32service.SERVICE_START)
            win32service.StartService(hs, None)
        except win32service.error as exc:
            code = getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)
            if code == 1056:  # ERROR_SERVICE_ALREADY_RUNNING
                pass
            elif code == 1069:  # ERROR_SERVICE_LOGON_FAILED
                raise ServiceOperationError(
                    "service logon failed (1069): grant Log on as a service (SeServiceLogonRight) to the service account"
                ) from None
            elif code == 1057:  # ERROR_INVALID_SERVICE_ACCOUNT
                raise ServiceOperationError(
                    "service start failed (1057): the service account name or password is invalid"
                ) from None
            elif code == 1058:  # ERROR_SERVICE_DISABLED
                raise ServiceOperationError("service is disabled (1058): enable the service before starting") from None
            else:
                raise ServiceOperationError(f"service start failed ({code})" if code else "service start failed") from None
        finally:
            for handle in (hs, hscm):
                if handle is not None:
                    try:
                        win32service.CloseServiceHandle(handle)
                    except Exception:
                        pass
        return self._wait_state(name, "running", timeout)

    def stop(self, name: str, timeout: float) -> str:
        import win32service

        record = self.query(name)
        if record is None:
            raise ServiceOperationError("service_not_found")
        if record.state == "stopped":
            return "stopped"
        hscm = None
        hs = None
        try:
            hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            hs = win32service.OpenService(hscm, name, win32service.SERVICE_STOP)
            win32service.ControlService(hs, win32service.SERVICE_CONTROL_STOP)
        except win32service.error as exc:
            code = getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)
            if code != 1062:  # ERROR_SERVICE_NOT_ACTIVE
                raise ServiceOperationError("service stop failed") from None
        finally:
            for handle in (hs, hscm):
                if handle is not None:
                    try:
                        win32service.CloseServiceHandle(handle)
                    except Exception:
                        pass
        return self._wait_state(name, "stopped", timeout)
