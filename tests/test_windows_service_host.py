from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="requires a real Windows host"),
]

SERVICE_STOPPED = 1

SERVICE_MODULE = '''\
from pathlib import Path
import time

from comex_worker_cli.service_host import ServiceHost

HERE = Path(__file__).resolve().parent


class TestService(ServiceHost):
    _svc_name_ = __NAME__
    _svc_display_name_ = "Comex W05a Test"
    _svc_description_ = __DESCRIPTION__
    INSTANCE_DIR = None
    INSTANCE_NAME = "w05a"

    def ReportServiceStatus(self, serviceStatus, waitHint=5000, win32ExitCode=0, svcExitCode=0):
        with open(HERE / "reports.log", "a", encoding="utf-8") as handle:
            handle.write(f"{serviceStatus} {win32ExitCode} {svcExitCode}\\n")
        return super().ReportServiceStatus(serviceStatus, waitHint, win32ExitCode, svcExitCode)

    def SvcDoRun(self):
        with open(HERE / "starts.log", "a", encoding="utf-8") as handle:
            handle.write(f"{time.time()}\\n")
        mode = (HERE / "mode.txt").read_text(encoding="utf-8").strip()
        if mode == "error":
            return 3
        while not self._stop_event.is_set():
            time.sleep(0.1)
        return 0
'''

def _make_service(base: Path, mode: str) -> tuple[Path, str, str, str, str]:
    directory = Path(base) / f"comex-w05a-{uuid.uuid4().hex[:8]}"
    directory.mkdir(parents=True, exist_ok=False)
    name = f"ComexConductorWorkerW05a{uuid.uuid4().hex[:8]}"
    install_id = str(uuid.uuid4())
    description = "W05a test"
    (directory / "svc_mod.py").write_text(
        SERVICE_MODULE.replace("__NAME__", repr(name)).replace("__DESCRIPTION__", repr(description)),
        encoding="utf-8",
    )
    (directory / "mode.txt").write_text(mode, encoding="utf-8")
    python_class = str(directory / "svc_mod.TestService")
    return directory, name, description, install_id, python_class

def _install(scm, *, name, description, python_class, install_id, account=None, password=None) -> Path:
    from comex_worker_cli.windows.system import WindowsSystem

    host = WindowsSystem().locate_service_host()
    assert host.is_file(), f"missing service host: {host}"
    scm.install(
        name=name,
        display_name="Comex W05a Test",
        description=description,
        image_path=str(host),
        python_class=python_class,
        account=account,
        password=password,
        install_id=install_id,
        start_type="auto",
    )
    return host

def _start_direct(name: str) -> None:
    import win32service

    hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    hs = None
    try:
        hs = win32service.OpenService(hscm, name, win32service.SERVICE_START)
        try:
            win32service.StartService(hs, None)
        except win32service.error as exc:
            code = getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)
            if code != 1056:  # ERROR_SERVICE_ALREADY_RUNNING
                raise
    finally:
        for handle in (hs, hscm):
            if handle is not None:
                win32service.CloseServiceHandle(handle)

def _line_count(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0

def _wait(predicate, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timeout: {message}")
        time.sleep(0.25)

def _state(scm, name: str) -> str:
    record = scm.query(name)
    return record.state if record is not None else "missing"

def _cleanup(scm, name: str, directory: Path) -> None:
    for action in (lambda: scm.stop(name, 5), lambda: scm.uninstall(name)):
        try:
            action()
        except Exception:
            pass
    shutil.rmtree(directory, ignore_errors=True)

def test_windows_service_reported_error_triggers_bounded_recovery():
    from comex_worker_cli.limits import RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS
    from comex_worker_cli.windows.scm import WindowsSCM

    scm = WindowsSCM()
    directory, name, description, install_id, python_class = _make_service(Path(r"C:\ProgramData"), "error")
    try:
        host = _install(scm, name=name, description=description, python_class=python_class, install_id=install_id)
        record = scm.query(name)
        assert record is not None
        assert Path(record.image_path).resolve() == host.resolve()
        assert record.python_class == python_class
        assert record.start_type == "auto"
        assert list(record.failure_actions) == list(RECOVERY_ACTIONS)
        assert record.failure_on_non_crash is True
        assert record.failure_reset_seconds == RECOVERY_RESET_SECONDS
        _start_direct(name)
        starts = directory / "starts.log"
        _wait(lambda: _line_count(starts) >= 4, 130.0, "four starts (initial + 5/15/60 s restarts)")
        assert _line_count(starts) == 4
        times = [float(line) for line in starts.read_text(encoding="utf-8").splitlines()]
        assert times[1] - times[0] >= 4.0
        assert times[2] - times[1] >= 14.0
        assert times[3] - times[2] >= 59.0
        _wait(lambda: _state(scm, name) == "stopped", 10.0, "service stopped after fourth failure")
        time.sleep(8.0)
        assert _line_count(starts) == 4
        assert _state(scm, name) == "stopped"
        reports = (directory / "reports.log").read_text(encoding="utf-8").splitlines()
        assert reports and all(not line.startswith(f"{SERVICE_STOPPED} ") for line in reports)
    finally:
        _cleanup(scm, name, directory)

def test_windows_service_clean_stop_triggers_no_recovery():
    from comex_worker_cli.windows.scm import WindowsSCM

    scm = WindowsSCM()
    directory, name, description, install_id, python_class = _make_service(Path(r"C:\ProgramData"), "loop")
    try:
        _install(scm, name=name, description=description, python_class=python_class, install_id=install_id)
        _start_direct(name)
        starts = directory / "starts.log"
        _wait(lambda: _line_count(starts) >= 1, 15.0, "initial start")
        _wait(lambda: _state(scm, name) == "running", 15.0, "service running")
        assert scm.stop(name, 10) == "stopped"
        time.sleep(8.0)
        assert _line_count(starts) == 1
        assert _state(scm, name) == "stopped"
        reports = (directory / "reports.log").read_text(encoding="utf-8").splitlines()
        assert reports and all(not line.startswith(f"{SERVICE_STOPPED} ") for line in reports)
    finally:
        _cleanup(scm, name, directory)

def test_windows_service_missing_logon_right_is_a_stable_error():
    from comex_worker_cli.errors import ErrorCode, WorkerError
    from comex_worker_cli.ops_run import _start_service
    from comex_worker_cli.windows.scm import WindowsSCM

    username = f"comexw05a{uuid.uuid4().hex[:6]}"
    password = f"W05a!{uuid.uuid4().hex[:8]}!"
    created = subprocess.run(
        ["net", "user", username, password, "/add", "/passwordchg:no", "/expires:never"],
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    scm = WindowsSCM()
    directory, name, description, install_id, python_class = _make_service(Path(r"C:\ProgramData"), "loop")
    try:
        _install(
            scm,
            name=name,
            description=description,
            python_class=python_class,
            install_id=install_id,
            account=f".\\{username}",
            password=password,
        )

        class _System:
            def service_backend(self):
                return scm

        with pytest.raises(WorkerError) as exc:
            _start_service(SimpleNamespace(system=_System()), name)
        assert exc.value.code is ErrorCode.SERVICE_OPERATION_FAILED
        message = str(exc.value)
        assert "1069" in message and "Log on as a service" in message
        assert _state(scm, name) == "stopped"
    finally:
        _cleanup(scm, name, directory)
        subprocess.run(["net", "user", username, "/delete"], capture_output=True, text=True)
