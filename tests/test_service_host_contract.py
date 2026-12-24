from __future__ import annotations

import sys
import threading
import types

import pytest

from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.ops_run import _start_service
from comex_worker_cli.platform_types import ServiceOperationError
from comex_worker_cli.service_host import ServiceHost
from comex_worker_cli.windows.scm import WindowsSCM, _parse_failure_actions

SERVICE_RUNNING = 4
SERVICE_STOP_PENDING = 3

class _Host(ServiceHost):
    def __init__(self, rc):
        self._stop_event = threading.Event()
        self.rc = rc
        self.reports = []

    def ReportServiceStatus(self, status, waitHint=5000, win32ExitCode=0, svcExitCode=0):
        self.reports.append((status, win32ExitCode, svcExitCode))

    def SvcDoRun(self):
        return self.rc

def _fake_win32service(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "win32service",
        types.SimpleNamespace(SERVICE_RUNNING=SERVICE_RUNNING, SERVICE_STOP_PENDING=SERVICE_STOP_PENDING),
    )

def test_svc_run_success_reports_only_running_from_python(monkeypatch):
    _fake_win32service(monkeypatch)
    host = _Host(0)
    host.SvcRun()
    assert host.reports == [(SERVICE_RUNNING, 0, 0)]

def test_svc_run_failure_raises_without_reporting_stopped(monkeypatch):
    _fake_win32service(monkeypatch)
    host = _Host(2)
    with pytest.raises(RuntimeError):
        host.SvcRun()
    assert host.reports == [(SERVICE_RUNNING, 0, 0)]

def test_svc_stop_sets_event_and_reports_pending(monkeypatch):
    _fake_win32service(monkeypatch)
    host = _Host(0)
    host.SvcStop()
    assert host._stop_event.is_set()
    assert host.reports == [(SERVICE_STOP_PENDING, 0, 0)]

def test_set_recovery_rejects_unsupported_action():
    scm = WindowsSCM.__new__(WindowsSCM)
    with pytest.raises(ServiceOperationError):
        scm.set_recovery("ComexConductorWorker", (("run_command", 1),), 86400, True)
    with pytest.raises(ServiceOperationError):
        scm.set_recovery("ComexConductorWorker", (), 86400, True)

def test_start_service_surfaces_logon_failure():
    class Backend:
        def start(self, name, timeout):
            raise ServiceOperationError(
                "service logon failed (1069): grant Log on as a service (SeServiceLogonRight) to the service account"
            )

    ctx = types.SimpleNamespace(system=types.SimpleNamespace(service_backend=lambda: Backend()))
    with pytest.raises(WorkerError) as exc:
        _start_service(ctx, "ComexConductorWorker")
    assert exc.value.code is ErrorCode.SERVICE_OPERATION_FAILED
    assert "1069" in str(exc.value) and "Log on as a service" in str(exc.value)

def test_windows_system_module_imports_platform_types():
    from comex_worker_cli.windows.system import WindowsSystem

    assert callable(WindowsSystem().info)

def test_failure_actions_registry_blob_parses_actions_offset():
    raw = bytes.fromhex(
        "8051010001000000010000000400000014000000"
        "010000008813000001000000983a00000100000060ea00000000000000000000"
    )
    assert _parse_failure_actions(raw) == (
        (("restart", 5), ("restart", 15), ("restart", 60), ("none", 0)),
        86400,
    )
