"""Shared platform/service records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

StartType = Literal["auto", "disabled", "manual", "boot", "system", "unknown"]
ServiceState = Literal["running", "stopped", "start_pending", "stop_pending", "paused", "unknown"]
AccessKind = Literal["read", "read_execute", "modify"]
AclKind = Literal["file", "directory"]


@dataclass(frozen=True)
class SubprocessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(frozen=True)
class ServiceRecord:
    name: str
    display_name: str = ""
    description: str = ""
    image_path: str = ""
    python_class: str = ""
    account: str = ""
    start_type: StartType = "unknown"
    state: ServiceState = "unknown"
    failure_actions: tuple[tuple[str, int], ...] = ()
    failure_on_non_crash: bool = False
    failure_reset_seconds: int = 0
    install_id: str | None = None
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def is_running(self) -> bool:
        return self.state == "running"


class ServiceAccessError(RuntimeError):
    pass


class ServiceOperationError(RuntimeError):
    pass


class ServiceTimeoutError(RuntimeError):
    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


class ServiceNotInstalledError(RuntimeError):
    pass
