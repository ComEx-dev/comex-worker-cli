"""System boundary used by the CLI and service supervisor."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .errors import ErrorCode, WorkerError
from .platform_types import AccessKind, AclKind, ServiceRecord, SubprocessResult


@runtime_checkable
class CredentialProtector(Protocol):
    def protect(self, plaintext: bytes, description: str) -> bytes: ...
    def unprotect(self, blob: bytes) -> bytes: ...


@runtime_checkable
class ServiceBackend(Protocol):
    def query(self, name: str) -> ServiceRecord | None: ...
    def list_names(self, prefix: str) -> list[str]: ...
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
    ) -> None: ...
    def uninstall(self, name: str) -> None: ...
    def start(self, name: str, timeout: float) -> str: ...
    def stop(self, name: str, timeout: float) -> str: ...
    def set_start_type(self, name: str, start_type: str) -> None: ...
    def change_account(self, name: str, account: str, password: str | None) -> None: ...
    def set_recovery(
        self,
        name: str,
        actions: tuple[tuple[str, int], ...],
        reset_seconds: int,
        on_non_crash: bool,
    ) -> None: ...


@dataclass(frozen=True)
class SystemInfo:
    platform: str
    machine: str
    python_version: tuple[int, int, int]
    elevated: bool
    user: str
    terminal: bool


@runtime_checkable
class System(Protocol):
    """All host interactions go through this boundary for offline tests."""

    def info(self) -> SystemInfo: ...
    def is_windows_x64(self) -> bool: ...
    def is_elevated(self) -> bool: ...
    def current_user(self) -> str: ...
    def boot_id(self) -> str: ...
    def now_utc(self) -> str: ...
    def is_terminal(self) -> bool: ...
    def prompt_secret(self, prompt: str) -> str: ...
    def read_stdin_line(self) -> str | None: ...
    def odbc_drivers(self) -> set[str]: ...
    def canonicalize_root(self, text: str) -> Path: ...
    def canonicalize_path(self, text: str) -> Path: ...
    def lock(self, path: Path, timeout: float = 30.0): ...
    def restrict_acl(self, path: Path, kind: AclKind) -> None: ...
    def grant_acl(self, path: Path, account: str, access: AccessKind, kind: AclKind) -> None: ...
    def revoke_acl(self, path: Path, account: str, kind: AclKind) -> None: ...
    def credential_protector(self) -> CredentialProtector: ...
    def service_backend(self) -> ServiceBackend: ...
    def locate_service_host(self) -> Path: ...
    def locate_python_for_release(self, release_dir: Path) -> Path: ...
    def run_subprocess(
        self,
        args: list[str],
        *,
        timeout: float,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> SubprocessResult: ...
    def spawn_worker(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        cwd: str,
    ) -> Any: ...
    def graceful_stop(self, process: Any) -> None: ...
    def get_proxies(self) -> dict[str, str]: ...
    def resolve_service_account_sid(self, account: str) -> str: ...


class UnsupportedSystem:
    """Non-Windows host: read-only discovery works; host mutations fail closed."""

    def info(self) -> SystemInfo:
        return SystemInfo(sys.platform, getattr(sys, "platform", ""), tuple(sys.version_info[:3]), False, "", False)

    def is_windows_x64(self) -> bool:
        return False

    def is_elevated(self) -> bool:
        return False

    def current_user(self) -> str:
        return ""

    def boot_id(self) -> str:
        return "unsupported"

    def now_utc(self) -> str:
        from .contract import utc_now_iso

        return utc_now_iso()

    def is_terminal(self) -> bool:
        return sys.stdin.isatty() if hasattr(sys.stdin, "isatty") else False

    def _fail(self) -> WorkerError:
        return WorkerError(ErrorCode.NOT_WINDOWS, "This operation requires an approved x64 Windows host.")

    def prompt_secret(self, prompt: str) -> str:
        raise self._fail()

    def read_stdin_line(self) -> str | None:
        raise self._fail()

    def odbc_drivers(self) -> set[str]:
        return set()

    def canonicalize_root(self, text: str) -> Path:
        raise self._fail()

    def canonicalize_path(self, text: str) -> Path:
        raise self._fail()

    def lock(self, path: Path, timeout: float = 30.0):
        raise self._fail()

    def restrict_acl(self, path: Path, kind: AclKind) -> None:
        raise self._fail()

    def grant_acl(self, path: Path, account: str, access: AccessKind, kind: AclKind) -> None:
        raise self._fail()

    def revoke_acl(self, path: Path, account: str, kind: AclKind) -> None:
        raise self._fail()

    def credential_protector(self) -> CredentialProtector:
        raise self._fail()

    def service_backend(self) -> ServiceBackend:
        raise self._fail()

    def locate_service_host(self) -> Path:
        raise self._fail()

    def locate_python_for_release(self, release_dir: Path) -> Path:
        raise self._fail()

    def run_subprocess(self, args: list[str], *, timeout: float, env=None, cwd=None) -> SubprocessResult:
        raise self._fail()

    def spawn_worker(self, args: list[str], *, env: dict[str, str], cwd: str) -> Any:
        raise self._fail()

    def graceful_stop(self, process: Any) -> None:
        raise self._fail()

    def get_proxies(self) -> dict[str, str]:
        return {}

    def resolve_service_account_sid(self, account: str) -> str:
        raise self._fail()


def default_system() -> System:
    if sys.platform == "win32":
        from .windows.system import WindowsSystem

        return WindowsSystem()
    return UnsupportedSystem()
