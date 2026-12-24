"""Pywin32 SCM host base class for generated worker_service.py."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

try:  # Windows only; importable on other hosts for packaging/tests.
    import win32serviceutil  # type: ignore

    _ServiceFramework = win32serviceutil.ServiceFramework
except Exception:  # pragma: no cover - exercised on Windows
    _ServiceFramework = object


class ServiceHost(_ServiceFramework):  # type: ignore[misc,valid-type]
    _svc_name_ = "ComexConductorWorker"
    _svc_display_name_ = "ComEx Conductor OSS Worker"
    _svc_description_ = "Runs the ComEx Conductor OSS Python worker."
    INSTANCE_DIR = None
    INSTANCE_NAME = "default"

    def __init__(self, args):
        if _ServiceFramework is not object:
            super().__init__(args)
        self._stop_event = threading.Event()

    def GetAcceptedControls(self):  # pragma: no cover - Windows only
        import win32service  # type: ignore

        return win32service.SERVICE_ACCEPT_STOP | win32service.SERVICE_ACCEPT_SHUTDOWN

    def SvcStop(self):  # pragma: no cover - Windows only
        import win32service  # type: ignore

        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self._stop_event.set()

    def SvcShutdown(self):  # pragma: no cover - Windows only
        self.SvcStop()

    def SvcDoRun(self):
        from .system import default_system
        from .supervisor import Supervisor

        if self.INSTANCE_DIR is None:
            return 1
        return Supervisor(
            system=default_system(),
            instance_dir=Path(self.INSTANCE_DIR),
            instance_name=self.INSTANCE_NAME,
        ).run(self._stop_event)

    def SvcRun(self):  # pragma: no cover - Windows only
        import win32service  # type: ignore

        self.ReportServiceStatus(win32service.SERVICE_RUNNING)
        try:
            rc = int(self.SvcDoRun() or 0)
        except BaseException:
            rc = 1
        if rc:
            # Non-crash failure: set a service-specific error so SCM failure
            # actions (configured with ActionsOnNonCrashFailures) fire.
            self.ReportServiceStatus(
                win32service.SERVICE_STOPPED,
                win32ExitCode=1066,
                svcExitCode=rc,
            )
        else:
            self.ReportServiceStatus(win32service.SERVICE_STOPPED)
