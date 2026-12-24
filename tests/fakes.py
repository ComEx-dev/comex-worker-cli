"""Deterministic test doubles for the host boundary (tests only; excluded from wheels)."""

from __future__ import annotations

import base64
import io
import os
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from comex_worker_cli.config import InstanceConfig
from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.fs import FileLock
from comex_worker_cli.health import HealthSnapshot, write_snapshot
from comex_worker_cli.platform_types import (
    ServiceAccessError,
    ServiceOperationError,
    ServiceRecord,
    ServiceTimeoutError,
    SubprocessResult,
)
from comex_worker_cli.runtime_releases import RuntimeBuilder
from comex_worker_cli.system import System, SystemInfo


class FakeProtector:
    PREFIX = b"FAKE-DPAPI:"

    def protect(self, plaintext: bytes, description: str) -> bytes:
        return self.PREFIX + base64.b64encode(plaintext)

    def unprotect(self, blob: bytes) -> bytes:
        if not blob.startswith(self.PREFIX):
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Fake DPAPI blob is invalid.")
        try:
            return base64.b64decode(blob[len(self.PREFIX):], validate=True)
        except Exception:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Fake DPAPI blob is invalid.") from None


class FakeSCM:
    def __init__(self) -> None:
        self.records: dict[str, ServiceRecord] = {}
        self.passwords: dict[str, str | None] = {}
        self.calls: list[tuple[str, Any]] = []
        self.inaccessible = False
        self.list_inaccessible = False
        self.start_timeout = False
        self.stop_timeout = False
        self.stop_timeout_state = "running"
        self.install_failure: str | None = None
        self.account_change_failure: bool = False
        self.uninstall_failure: bool = False
        self._lock = threading.Lock()

    def add_record(self, record: ServiceRecord, password: str | None = None) -> None:
        self.records[record.name] = record
        self.passwords[record.name] = password

    def _require(self, name: str) -> ServiceRecord:
        if self.inaccessible:
            raise ServiceAccessError("inaccessible")
        if name not in self.records:
            raise ServiceOperationError("service_not_found")
        return self.records[name]

    def query(self, name: str) -> ServiceRecord | None:
        if self.inaccessible:
            raise ServiceAccessError("inaccessible")
        return self.records.get(name)

    def list_names(self, prefix: str) -> list[str]:
        if self.list_inaccessible:
            raise ServiceAccessError("inaccessible")
        return sorted(name for name in self.records if name.startswith(prefix))

    def install(self, *, name: str, display_name: str, description: str, image_path: str, python_class: str, account: str | None, password: str | None, install_id: str, start_type: str = "auto") -> None:
        with self._lock:
            self.calls.append(("install", {"name": name, "account": account, "image_path": image_path, "python_class": python_class}))
            if self.install_failure:
                raise ServiceOperationError(self.install_failure)
            self.records[name] = ServiceRecord(
                name=name,
                display_name=display_name,
                description=description,
                image_path=image_path,
                python_class=python_class,
                account=account or "LocalSystem",
                start_type=start_type,  # type: ignore[arg-type]
                state="stopped",
                failure_actions=(("restart", 5), ("restart", 15), ("restart", 60), ("none", 0)),
                failure_on_non_crash=True,
                failure_reset_seconds=86400,
                install_id=install_id,
            )
            self.passwords[name] = password

    def uninstall(self, name: str) -> None:
        with self._lock:
            self.calls.append(("uninstall", name))
            self._require(name)
            if self.uninstall_failure:
                raise ServiceOperationError("uninstall_failed")
            self.records.pop(name, None)
            self.passwords.pop(name, None)

    def start(self, name: str, timeout: float) -> str:
        with self._lock:
            self.calls.append(("start", name))
            record = self._require(name)
            if record.start_type == "disabled":
                raise ServiceOperationError("service_disabled")
            if record.state == "running":
                return "running"
            if self.start_timeout:
                self.records[name] = replace(record, state="start_pending")
                raise ServiceTimeoutError("start_pending")
            self.records[name] = replace(record, state="running")
            return "running"

    def stop(self, name: str, timeout: float) -> str:
        with self._lock:
            self.calls.append(("stop", name))
            record = self._require(name)
            if record.state == "stopped":
                return "stopped"
            if self.stop_timeout:
                self.records[name] = replace(record, state=self.stop_timeout_state)  # type: ignore[arg-type]
                raise ServiceTimeoutError(self.stop_timeout_state)
            self.records[name] = replace(record, state="stopped")
            return "stopped"

    def set_start_type(self, name: str, start_type: str) -> None:
        with self._lock:
            self.calls.append(("set_start_type", (name, start_type)))
            record = self._require(name)
            self.records[name] = replace(record, start_type=start_type)  # type: ignore[arg-type]

    def change_account(self, name: str, account: str, password: str | None) -> None:
        with self._lock:
            self.calls.append(("change_account", {"name": name, "account": account, "has_password": password is not None}))
            record = self._require(name)
            if self.account_change_failure:
                raise ServiceOperationError("account_change_failed")
            self.records[name] = replace(record, account=account)
            self.passwords[name] = password

    def set_recovery(self, name: str, actions: tuple[tuple[str, int], ...], reset_seconds: int, on_non_crash: bool) -> None:
        with self._lock:
            self.calls.append(("set_recovery", name))
            record = self._require(name)
            self.records[name] = replace(record, failure_actions=actions, failure_reset_seconds=reset_seconds, failure_on_non_crash=on_non_crash)


class FakeProcess:
    def __init__(self, pid: int = 4242, stdout_bytes: bytes = b"", exit_code: int | None = None, *, graceful_exit_code: int = 0, hang_on_stop: bool = False) -> None:
        self.pid = pid
        self.stdout = io.BytesIO(stdout_bytes)
        self._exit_code = exit_code
        self.graceful_exit_code = graceful_exit_code
        self.hang_on_stop = hang_on_stop
        self.stop_requested = False
        self.terminated = False
        self.killed = False
        self._lock = threading.Lock()

    def poll(self) -> int | None:
        with self._lock:
            return self._exit_code

    def signal_stop(self) -> None:
        with self._lock:
            self.stop_requested = True
            if not self.hang_on_stop and self._exit_code is None:
                self._exit_code = self.graceful_exit_code

    def terminate(self) -> None:
        with self._lock:
            self.terminated = True
            if self._exit_code is None:
                self._exit_code = 1

    def kill(self) -> None:
        with self._lock:
            self.killed = True
            self._exit_code = 1


class FakeJob:
    def __init__(self) -> None:
        self.assigned: list[int] = []
        self.terminated = False
        self.closed = False
        self.fail_assign = False
        self.process: FakeProcess | None = None

    def assign(self, pid: int) -> None:
        if self.fail_assign:
            raise OSError("assign failed")
        self.assigned.append(pid)

    def terminate(self, exit_code: int = 1) -> None:
        self.terminated = True
        if self.process is not None:
            self.process.terminate()

    def close(self) -> None:
        self.closed = True


class FakeSystem:
    def __init__(self, *, root: Path | None = None) -> None:
        self.windows = True
        self.elevated = True
        self.terminal = True
        self.user = "CORP\\svc-conductor-worker"
        self.now_value = "2026-12-24T00:00:00Z"
        self.boot = "boot-test-1"
        self.stdin_values: deque[str] = deque()
        self.prompt_values: deque[str] = deque()
        self.odbc = {"ODBC Driver 18 for SQL Server"}
        self.scm = FakeSCM()
        self.protector = FakeProtector()
        self.acl_calls: list[tuple[str, str, str | None, str | None, str | None]] = []
        self.proxies: dict[str, str] = {}
        self.subprocess_responses: dict[tuple[str, ...], SubprocessResult] = {}
        self.subprocess_handler: Callable[[list[str]], SubprocessResult] | None = None
        self.subprocess_calls: list[list[str]] = []
        self.spawn_calls: list[dict[str, Any]] = []
        self.process_factory: Callable[[list[str], dict[str, str], str], FakeProcess] | None = None
        self.job_factory: Callable[[], FakeJob] = FakeJob
        self.spawned_processes: list[FakeProcess] = []
        self.lock_calls: list[Path] = []
        self.release_python_relative = Path(".venv/bin/python")
        self._host_file: Path | None = None
        self.deny_paths: set[str] = set()
        self.symlink_reject = True
        self.terminal_after_prompt: bool = True
        self._counter = 100

    def set_time(self, value: str) -> None:
        self.now_value = value

    def host_file(self, base: Path) -> Path:
        path = base / "pythonservice.exe"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-service-host")
        self._host_file = path
        return path

    def info(self) -> SystemInfo:
        return SystemInfo("win32" if self.windows else "linux", "AMD64" if self.windows else "x86_64", (3, 12, 14), self.elevated, self.user, self.terminal)

    def is_windows_x64(self) -> bool:
        return self.windows

    def is_elevated(self) -> bool:
        return self.elevated

    def current_user(self) -> str:
        return self.user

    def boot_id(self) -> str:
        return self.boot

    def now_utc(self) -> str:
        return self.now_value

    def is_terminal(self) -> bool:
        return self.terminal

    def prompt_secret(self, prompt: str) -> str:
        if not self.terminal:
            raise WorkerError(ErrorCode.NO_INPUT, "No interactive terminal is available for password input.")
        if not self.prompt_values:
            raise WorkerError(ErrorCode.NO_INPUT, "No prompt value queued in test.")
        return self.prompt_values.popleft()

    def read_stdin_line(self) -> str | None:
        if not self.stdin_values:
            return None
        return self.stdin_values.popleft()

    def odbc_drivers(self) -> set[str]:
        return set(self.odbc)

    def canonicalize_root(self, text: str) -> Path:
        if not text or "\x00" in text:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is empty or invalid.")
        path = Path(text)
        if str(path) in self.deny_paths:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is denied by test policy.")
        if self.symlink_reject:
            current = path
            parts = []
            while True:
                parts.append(current)
                if current.parent == current:
                    break
                current = current.parent
            for part in reversed(parts):
                if part.exists() and part.is_symlink():
                    raise WorkerError(ErrorCode.INVALID_INPUT, "Root path must not traverse a link or reparse point.")
        if not path.is_absolute():
            raise WorkerError(ErrorCode.INVALID_INPUT, "Root path must be absolute.")
        return path.resolve(strict=False)

    def canonicalize_path(self, text: str) -> Path:
        return Path(text).resolve(strict=False)

    def lock(self, path: Path, timeout: float = 30.0):
        self.lock_calls.append(Path(path))
        return FileLock(path, timeout=timeout)

    def restrict_acl(self, path: Path, kind: str) -> None:
        self.acl_calls.append(("restrict", str(path), None, None, kind))

    def grant_acl(self, path: Path, account: str, access: str, kind: str) -> None:
        self.acl_calls.append(("grant", str(path), account, access, kind))

    def revoke_acl(self, path: Path, account: str, kind: str) -> None:
        self.acl_calls.append(("revoke", str(path), account, None, kind))

    def credential_protector(self):
        return self.protector

    def service_backend(self):
        return self.scm

    def locate_service_host(self) -> Path:
        if self._host_file is None:
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Test host file not configured.")
        return self._host_file

    def locate_python_for_release(self, release_dir: Path) -> Path:
        return Path(release_dir) / self.release_python_relative

    def run_subprocess(self, args: list[str], *, timeout: float, env=None, cwd=None) -> SubprocessResult:
        self.subprocess_calls.append(list(args))
        if self.subprocess_handler is not None:
            return self.subprocess_handler(list(args))
        key = tuple(args)
        if key in self.subprocess_responses:
            return self.subprocess_responses[key]
        return SubprocessResult(127, "", "not found", False)

    def spawn_worker(self, args: list[str], *, env: dict[str, str], cwd: str):
        self.spawn_calls.append({"args": list(args), "env": dict(env), "cwd": cwd})
        if self.process_factory is not None:
            process = self.process_factory(list(args), dict(env), cwd)
        else:
            self._counter += 1
            process = FakeProcess(pid=self._counter)
        self.spawned_processes.append(process)
        return process

    def graceful_stop(self, process) -> None:
        if hasattr(process, "signal_stop"):
            process.signal_stop()
        else:
            process.terminate()

    def get_proxies(self) -> dict[str, str]:
        return dict(self.proxies)

    def resolve_service_account_sid(self, account: str) -> str:
        return "*S-1-5-21-1000-2000-3000-" + str(abs(hash(account.lower())) % 10000)


class FakeRuntimeBuilder(RuntimeBuilder):
    def __init__(self, *, fail_suffixes: list[str] | None = None, fail_always: bool = False) -> None:
        self.builds = 0
        self.stage_dirs: list[Path] = []
        self.fail_suffixes: list[str] = list(fail_suffixes or [])
        self.fail_always = fail_always
        self._lock = threading.Lock()

    def build(self, stage_dir: Path, lock_file: Path) -> None:
        with self._lock:
            self.builds += 1
            self.stage_dirs.append(stage_dir)
            if self.fail_always or (self.fail_suffixes and any(stage_dir.name.endswith(suffix) for suffix in self.fail_suffixes)):
                raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Injected runtime build failure.")
        python = stage_dir / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_bytes(b"#!/bin/sh\nexit 0\n")
        try:
            python.chmod(0o700)
        except OSError:
            pass


def make_release_fixture(system: FakeSystem, root: Path, builder: FakeRuntimeBuilder | None = None) -> FakeRuntimeBuilder:
    from comex_worker_cli.runtime_releases import RuntimeReleaseManager

    builder = builder or FakeRuntimeBuilder()
    RuntimeReleaseManager(root, system, builder=builder).ensure_release()
    return builder


def make_health_snapshot(instance_dir: Path, *, instance: str = "default", heartbeat: str | None = None, poll_outcome: str = "ok", state: str = "running", worker_id: str | None = "win-sql-03", config_revision: int = 1, pair_generation: int = 1, credential_generation: int | None = 1, failure_category: str | None = None, last_accepted_update: dict[str, Any] | None = None, in_flight: int = 0) -> HealthSnapshot:
    systems = FakeSystem()
    now = heartbeat or systems.now_utc()
    snapshot = HealthSnapshot(
        schema=1,
        instance=instance,
        boot_id="boot-test-1",
        pid=4242,
        worker_id=worker_id,
        config_revision=config_revision,
        pair_generation=pair_generation,
        credential_generation=credential_generation,
        started_utc=now,
        heartbeat_utc=now,
        state=state,  # type: ignore[arg-type]
        poll_outcome=poll_outcome,  # type: ignore[arg-type]
        last_poll_utc=now,
        polls_ok=1 if poll_outcome == "ok" else 0,
        polls_failed=0 if poll_outcome == "ok" else 1,
        poll_gets=1,
        v2_handoffs=0,
        in_flight=in_flight,
        last_accepted_update=last_accepted_update,
        sql_evidence="true" if last_accepted_update and last_accepted_update.get("sql_ok") is True else "unknown",
        end_to_end_evidence="true" if last_accepted_update and last_accepted_update.get("sql_ok") is True else "unknown",
        failure_category=failure_category,
        version="0.1.0",
        source_revision="test",
    )
    write_snapshot(instance_dir, snapshot)
    return snapshot
