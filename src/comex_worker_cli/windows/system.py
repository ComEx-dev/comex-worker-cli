"""Real Windows host boundary implementation."""

from __future__ import annotations

import ctypes
import getpass
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ..errors import ErrorCode, WorkerError
from ..fs import FileLock
from ..platform_types import AccessKind, AclKind, SubprocessResult
from ..system import SystemInfo
from . import acl as acl_mod
from .dpapi import DpapiProtector
from .scm import WindowsSCM

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class WindowsSystem:
    def __init__(self) -> None:
        self._scm = None

    def open_log_follow(self, path: Path):
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        generic_read = 0x80000000
        share_read_write_delete = 0x1 | 0x2 | 0x4
        open_existing = 3
        normal_attributes = 0x80
        handle = create(str(path), generic_read, share_read_write_delete, None, open_existing, normal_attributes, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except Exception:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
            raise
        return os.fdopen(fd, "rb")

    def info(self) -> SystemInfo:
        terminal = bool(getattr(sys.stdin, "isatty", lambda: False)() and getattr(sys.stdout, "isatty", lambda: False)())
        return SystemInfo(
            platform=sys.platform,
            machine=os.environ.get("PROCESSOR_ARCHITECTURE", ""),
            python_version=(sys.version_info[0], sys.version_info[1], sys.version_info[2]),
            elevated=self.is_elevated(),
            user=self.current_user(),
            terminal=terminal,
        )

    def is_windows_x64(self) -> bool:
        machine = os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
        return sys.platform == "win32" and machine in {"amd64", "x86_64"}

    def is_elevated(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def current_user(self) -> str:
        try:
            import win32api  # type: ignore

            # NameSamCompatible = 2 -> DOMAIN\user
            return str(win32api.GetUserNameEx(2))
        except Exception:
            try:
                return getpass.getuser()
            except Exception:
                return ""

    def boot_id(self) -> str:
        if sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32
                uptime_ms = int(kernel32.GetTickCount64())
                boot_epoch = int(time.time() - uptime_ms / 1000.0)
                return f"boot-{boot_epoch}"
            except Exception:
                pass
        return "boot-unknown"

    def now_utc(self) -> str:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def is_terminal(self) -> bool:
        try:
            return bool(sys.stdin.isatty() and sys.stdout.isatty())
        except Exception:
            return False

    def prompt_secret(self, prompt: str) -> str:
        if not self.is_terminal():
            raise WorkerError(ErrorCode.NO_INPUT, "Interactive input is unavailable; use an approved non-interactive input source.")
        try:
            return getpass.getpass(prompt)
        except Exception:
            raise WorkerError(ErrorCode.NO_INPUT, "Interactive secret input failed.") from None

    def read_stdin_line(self) -> str | None:
        try:
            line = sys.stdin.readline()
        except Exception:
            return None
        if line == "":
            return None
        return line.rstrip("\r\n")

    def odbc_drivers(self) -> set[str]:
        if sys.platform != "win32":
            return set()
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers",
                0,
                winreg.KEY_READ,
            )
            try:
                names: set[str] = set()
                index = 0
                while True:
                    try:
                        names.add(str(winreg.EnumValue(key, index)[0]))
                    except OSError:
                        break
                    index += 1
                return names
            finally:
                winreg.CloseKey(key)
        except OSError:
            return set()

    def _has_reparse_component(self, path: Path) -> bool:
        if sys.platform != "win32":
            return False
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        except Exception:
            return False
        if attrs == -1:
            return False
        return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)

    def canonicalize_root(self, text: str) -> Path:
        if not text or "\x00" in text:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is empty or invalid.")
        path = Path(text)
        if not path.is_absolute():
            raise WorkerError(ErrorCode.INVALID_INPUT, "Root path must be absolute.")
        # Walk existing prefix and reject reparse points/symlinks (links/aliases).
        current = path
        parts: list[Path] = []
        while True:
            parts.append(current)
            if current.parent == current:
                break
            current = current.parent
        for item in reversed(parts):
            if item.exists() and (self._has_reparse_component(item) or item.is_symlink()):
                raise WorkerError(ErrorCode.INVALID_INPUT, "Root path must not traverse a link or reparse point.")
        resolved = path.resolve(strict=False)
        if str(resolved).lower().rstrip("\\/") != str(path).lower().rstrip("\\/"):
            # Normalize but never accept alias resolution to another target.
            if any(part != part.parent for part in [path]) and self._has_reparse_component(path):
                raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is an alias.")
        return resolved

    def canonicalize_path(self, text: str) -> Path:
        return Path(text).resolve(strict=False)

    def lock(self, path: Path, timeout: float = 30.0):
        return FileLock(Path(path), timeout=timeout)

    def restrict_acl(self, path: Path, kind: AclKind) -> None:
        acl_mod.restrict(path, kind)

    def grant_acl(self, path: Path, account: str, access: AccessKind, kind: AclKind) -> None:
        acl_mod.grant(path, account, access, kind)

    def revoke_acl(self, path: Path, account: str, kind: AclKind) -> None:
        acl_mod.revoke(path, account, kind)

    def credential_protector(self):
        return DpapiProtector()

    def service_backend(self):
        if self._scm is None:
            self._scm = WindowsSCM()
        return self._scm

    def locate_service_host(self) -> Path:
        try:
            if sys.prefix != sys.base_prefix:
                return self._stage_venv_service_host()
            import win32serviceutil  # type: ignore

            return Path(win32serviceutil.LocatePythonServiceExe())
        except Exception:
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Could not locate the pywin32 service host executable.") from None

    def _stage_venv_service_host(self) -> Path:
        import pywintypes  # type: ignore
        import win32service  # type: ignore

        scripts = Path(sys.exec_prefix) / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        target = scripts / "pythonservice.exe"
        shutil.copy2(Path(win32service.__file__).parent / "pythonservice.exe", target)
        pywintypes_dll = Path(pywintypes.__file__)
        shutil.copy2(pywintypes_dll, scripts / pywintypes_dll.name)
        python_dll_name = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
        runtime_names = (python_dll_name, "vcruntime140.dll", "vcruntime140_1.dll")
        for base in (Path(sys.base_prefix), Path(sys.base_exec_prefix)):
            for runtime_name in runtime_names:
                runtime_file = base / runtime_name
                if runtime_file.is_file():
                    shutil.copy2(runtime_file, scripts / runtime_name)
        return target

    def locate_python_for_release(self, release_dir: Path) -> Path:
        candidate = Path(release_dir) / ".venv" / "Scripts" / "python.exe"
        if not candidate.is_file():
            raise WorkerError(ErrorCode.RUNTIME_NOT_FOUND, "Release Python interpreter is missing.")
        return candidate

    def run_subprocess(self, args: list[str], *, timeout: float, env=None, cwd=None) -> SubprocessResult:
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
                env=env,
                cwd=cwd,
                check=False,
            )
            return SubprocessResult(proc.returncode, proc.stdout[:65536], proc.stderr[:65536], False)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            return SubprocessResult(124, out[:65536], err[:65536], True)
        except OSError:
            return SubprocessResult(127, "", "", False)

    def spawn_worker(self, args: list[str], *, env: dict[str, str], cwd: str):
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=False,
            creationflags=creationflags,
            close_fds=True,
        )

    def graceful_stop(self, process) -> None:
        """Ask the child worker to stop accepting claims and finish active work."""
        try:
            import signal

            os.kill(int(process.pid), signal.CTRL_BREAK_EVENT)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass

    def get_proxies(self) -> dict[str, str]:
        try:
            return {str(k): str(v) for k, v in urllib.request.getproxies().items()}
        except Exception:
            return {}

    def resolve_service_account_sid(self, account: str) -> str:
        return acl_mod.resolve_account_sid(account)
