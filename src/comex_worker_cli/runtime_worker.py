"""Hardened worker entry executed as the service child process."""

from __future__ import annotations

import base64
import json
import os
import signal
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from .contract import utc_now_iso
from .errors import ErrorCode, WorkerError
from .health import HealthSnapshot, health_path, write_snapshot
from .limits import CLI_VERSION, FIXED_SERVER_URL, FIXED_TASK_TYPE, HEARTBEAT_CRITICAL_SECONDS, HEARTBEAT_WARNING_SECONDS, POLL_INTERVAL_SECONDS
from .logging_safe import EventLogger, PROTOCOL_PREFIX, SecretScrubber, sanitize_text
from .network import NetworkPolicy
from .probe import ProbeFailure, ProbeInputError, PyodbcSqlAdapter, SqlAdapter, make_probe_callable
from .sql import parse_sql_connection

SOURCE_REVISION = "comex-worker-cli-0.1.0"
EXIT_CONFIG = 10
EXIT_NETWORK_POLICY = 11
EXIT_RUNTIME = 12
REPORTED_EXIT_CODES = {
    EXIT_CONFIG: "config_error",
    EXIT_NETWORK_POLICY: "network_policy_error",
    EXIT_RUNTIME: "runtime_error",
}


class RuntimeConfigError(RuntimeError):
    pass


def _safe_task_id(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return sanitize_text(value, max_bytes=80)


def _now() -> str:
    return utc_now_iso()


class HealthObserver:
    """SDK event listener + health snapshot writer; never stores raw payloads."""

    def __init__(
        self,
        *,
        instance: str,
        instance_dir: Path,
        boot_id: str,
        worker_id: str,
        config_revision: int,
        pair_generation: int,
        credential_generation: int | None,
        logger: EventLogger,
        stop_event: threading.Event | None = None,
        version: str = CLI_VERSION,
        source_revision: str = SOURCE_REVISION,
    ) -> None:
        self.instance = instance
        self.instance_dir = Path(instance_dir)
        self.logger = logger
        self.stop_event = stop_event or threading.Event()
        self._lock = threading.RLock()
        now = _now()
        self._snapshot = HealthSnapshot(
            schema=1,
            instance=instance,
            boot_id=boot_id,
            pid=os.getpid(),
            worker_id=worker_id,
            config_revision=config_revision,
            pair_generation=pair_generation,
            credential_generation=credential_generation,
            started_utc=now,
            heartbeat_utc=now,
            state="starting",
            poll_outcome="unknown",
            last_poll_utc=None,
            polls_ok=0,
            polls_failed=0,
            poll_gets=0,
            v2_handoffs=0,
            in_flight=0,
            last_accepted_update=None,
            sql_evidence="unknown",
            end_to_end_evidence="unknown",
            failure_category=None,
            version=version,
            source_revision=source_revision,
        )

    # -- snapshot maintenance -------------------------------------------
    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, **changes)
            try:
                write_snapshot(self.instance_dir, self._snapshot)
            except Exception:
                pass

    def _heartbeat(self, **changes: Any) -> None:
        changes.setdefault("heartbeat_utc", _now())
        self._update(**changes)

    def current(self) -> HealthSnapshot:
        with self._lock:
            return self._snapshot

    def mark_ready(self) -> None:
        self._heartbeat(state="running")
        self.logger.emit("worker_ready", instance=self.instance, boot_id=self._snapshot.boot_id, pid=os.getpid())

    def finalize(self, state: str, *, failure_category: str | None = None) -> None:
        self._heartbeat(state=state, failure_category=failure_category)

    # -- SDK event listener methods ------------------------------------
    def on_poll_started(self, event: Any) -> None:
        self._heartbeat(state="running", last_poll_utc=_now())

    def on_poll_completed(self, event: Any) -> None:
        with self._lock:
            snap = self._snapshot
            changes = {
                "poll_gets": snap.poll_gets + 1,
                "polls_ok": snap.polls_ok + 1,
                "poll_outcome": "ok",
                "last_poll_utc": _now(),
                "failure_category": None,
            }
            self._heartbeat(state="running", **changes)
        self.logger.emit(
            "poll_completed",
            instance=self.instance,
            ok=True,
            duration_ms=int(getattr(event, "duration_ms", 0) or 0),
            tasks_received=int(getattr(event, "tasks_received", 0) or 0),
        )

    def on_poll_failure(self, event: Any) -> None:
        from .sdk_policy import classify_sdk_exception

        cause = getattr(event, "cause", None)
        outcome, category = classify_sdk_exception(cause) if isinstance(cause, BaseException) else ("error", "unknown")
        with self._lock:
            snap = self._snapshot
            changes = {
                "poll_gets": snap.poll_gets + 1,
                "polls_failed": snap.polls_failed + 1,
                "poll_outcome": outcome,
                "last_poll_utc": _now(),
            }
            self._heartbeat(state="running", **changes)
        self.logger.emit(
            "poll_failed",
            level="warning",
            instance=self.instance,
            category=category,
            duration_ms=int(getattr(event, "duration_ms", 0) or 0),
        )

    def on_task_execution_started(self, event: Any) -> None:
        task_id = _safe_task_id(getattr(event, "task_id", None))
        with self._lock:
            in_flight = self._snapshot.in_flight + 1
            self._heartbeat(in_flight=in_flight)
        self.logger.emit("task_started", instance=self.instance, task_id=task_id, in_flight=in_flight)

    def on_task_execution_completed(self, event: Any) -> None:
        # Update acknowledgement is the completion boundary for in-flight accounting.
        return

    def on_task_execution_failure(self, event: Any) -> None:
        cause = getattr(event, "cause", None)
        category = "task_error"
        terminal = False
        if isinstance(cause, BaseException):
            msg = str(cause)
            if msg in {"invalid_request_id", "invalid_request_input", "driver_unavailable", "tls_failure", "login_denied", "database_unavailable", "unexpected_result", "sql_error", "route_unavailable", "timeout"}:
                category = msg
            elif type(cause).__name__ == "NonRetryableException":
                terminal = True
                category = msg if msg and len(msg) < 40 and msg.replace("_", "").isalnum() else "terminal_error"
            else:
                category = "task_error"
            terminal = terminal or type(cause).__name__ == "NonRetryableException"
        task_id = _safe_task_id(getattr(event, "task_id", None))
        self._heartbeat()
        self.logger.emit(
            "task_failed",
            level="warning",
            instance=self.instance,
            task_id=task_id,
            category=category,
            terminal=terminal,
        )

    def on_update_accepted(self, task_result: Any, next_task: Any) -> None:
        task_id = _safe_task_id(getattr(task_result, "task_id", None))
        status_raw = getattr(task_result, "status", None)
        status = sanitize_text(str(getattr(status_raw, "value", status_raw) or "unknown"), max_bytes=32)
        if not all(ch.isalnum() or ch in "._-" for ch in status):
            status = "unknown"
        output = getattr(task_result, "output_data", None)
        sql_ok: bool | None = None
        request_id: str | None = None
        if isinstance(output, dict):
            val = output.get("sql_ok")
            if val is True:
                sql_ok = True
            elif val is False:
                sql_ok = False
            rid = output.get("request_id")
            if isinstance(rid, str):
                try:
                    request_id = str(uuid.UUID(rid))
                except Exception:
                    request_id = None
        now = _now()
        with self._lock:
            snap = self._snapshot
            sql_evidence = snap.sql_evidence
            end_to_end = snap.end_to_end_evidence
            if sql_ok is True:
                sql_evidence = "true"
                end_to_end = "true"
            elif sql_ok is False:
                sql_evidence = "false"
                end_to_end = "false"
            accepted = {
                "utc": now,
                "status": status,
                "sql_ok": sql_ok,
                "task_id": task_id,
            }
            changes = {
                "in_flight": max(0, snap.in_flight - 1),
                "last_accepted_update": accepted,
                "sql_evidence": sql_evidence,
                "end_to_end_evidence": end_to_end,
            }
            if next_task is not None:
                changes["v2_handoffs"] = snap.v2_handoffs + 1
            self._heartbeat(**changes)
        abandoned = bool(next_task is not None and self.stop_event.is_set())
        if "FAILED" in status.upper():
            cause = getattr(task_result, "reason_for_incompletion", None)
            known = {"invalid_request_id", "invalid_request_input", "driver_unavailable", "tls_failure", "login_denied", "database_unavailable", "unexpected_result", "route_unavailable", "timeout", "sql_error"}
            category = cause if isinstance(cause, str) and cause in known else "task_error"
            self.logger.emit(
                "task_failed",
                level="warning",
                instance=self.instance,
                task_id=task_id,
                category=category,
                terminal="TERMINAL" in status.upper(),
            )
        self.logger.emit(
            "task_update_accepted",
            instance=self.instance,
            task_id=task_id,
            status=status,
            next_task=next_task is not None,
            v2_handoff=next_task is not None,
        )
        if abandoned:
            self.logger.emit("v2_handoff_abandoned", level="warning", instance=self.instance, task_id=_safe_task_id(getattr(next_task, "task_id", None)))

    def on_update_failed(self, task_result: Any, category: str) -> None:
        task_id = _safe_task_id(getattr(task_result, "task_id", None))
        with self._lock:
            snap = self._snapshot
            self._heartbeat(in_flight=max(0, snap.in_flight - 1))
        self.logger.emit(
            "task_update_failed",
            level="warning",
            instance=self.instance,
            task_id=task_id,
            category=category,
            ambiguous=True,
            attempts=1,
        )


def _validate_env(env: dict[str, str]) -> dict[str, Any]:
    url = env.get("CONDUCTOR_SERVER_URL", "")
    if url != FIXED_SERVER_URL:
        raise RuntimeConfigError("config_error")
    if env.get("CONDUCTOR_HTTP2_ENABLED", "").lower() != "false":
        raise RuntimeConfigError("config_error")
    ca = env.get("SSL_CERT_FILE", "")
    if not ca or not Path(ca).is_file():
        raise RuntimeConfigError("config_error")
    if env.get("CONDUCTOR_AUTH_KEY") or env.get("CONDUCTOR_AUTH_SECRET"):
        raise RuntimeConfigError("config_error")
    user = env.get("COMEX_WORKER_USER", "")
    password = env.pop("COMEX_WORKER_PASSWORD", "")
    if not user or ":" in user or not password:
        raise RuntimeConfigError("config_error")
    if not password.isascii() or not user.isascii():
        raise RuntimeConfigError("config_error")
    try:
        base64.b64encode(f"{user}:{password}".encode("ascii"))
    except Exception:
        raise RuntimeConfigError("config_error") from None
    connection = env.get("COMEX_SQL_CONNECTION", "")
    try:
        target = parse_sql_connection(connection)
    except WorkerError:
        raise RuntimeConfigError("config_error") from None
    instance = env.get("COMEX_WORKER_INSTANCE", "unknown")
    instance_dir = env.get("COMEX_WORKER_INSTANCE_DIR", "")
    if not instance_dir:
        raise RuntimeConfigError("config_error")
    try:
        config_revision = int(env.get("COMEX_WORKER_CONFIG_REVISION", "1"))
        pair_generation = int(env.get("COMEX_WORKER_PAIR_GENERATION", "1"))
        cred_generation = env.get("COMEX_WORKER_CREDENTIAL_GENERATION")
        cred_generation_int = int(cred_generation) if cred_generation not in (None, "") else None
    except ValueError:
        raise RuntimeConfigError("config_error") from None
    network_mode = env.get("COMEX_WORKER_NETWORK_MODE", "system")
    network_proxy = env.get("COMEX_WORKER_NETWORK_PROXY") or None
    return {
        "url": url,
        "ca": ca,
        "user": user,
        "password": password,
        "connection": connection,
        "sql_target": target,
        "instance": instance,
        "instance_dir": Path(instance_dir),
        "config_revision": config_revision,
        "pair_generation": pair_generation,
        "credential_generation": cred_generation_int,
        "network_mode": network_mode,
        "network_proxy": network_proxy,
        "boot_id": env.get("COMEX_WORKER_BOOT_ID", "boot-unknown"),
        "version": env.get("COMEX_WORKER_VERSION", CLI_VERSION),
        "source_revision": env.get("COMEX_WORKER_SOURCE_REVISION", SOURCE_REVISION),
    }


def _make_probe(adapter: SqlAdapter, connection: str):
    from conductor.client.http.models.task import Task
    from conductor.client.worker.exception import NonRetryableException

    base_probe = make_probe_callable(adapter, connection)

    def probe(task):
        data = getattr(task, "input_data", None)
        try:
            return base_probe(data)
        except ProbeFailure as exc:
            if exc.terminal:
                raise NonRetryableException(exc.category) from None
            raise RuntimeError(exc.category) from None
        except ProbeInputError as exc:
            category = str(exc) if str(exc) in {"invalid_request_id", "invalid_request_input"} else "invalid_request_input"
            raise NonRetryableException(category) from None
        except Exception:
            # Never forward raw driver/exception text into SDK task logs.
            raise RuntimeError("sql_error") from None

    # runtime_worker uses postponed annotations; the SDK inspects real types.
    probe.__annotations__ = {"task": Task}
    return probe


def build_worker_environment(
    *,
    instance: str,
    instance_dir: Path,
    boot_id: str,
    config_revision: int,
    pair_generation: int,
    credential_generation: int | None,
    worker_id: str,
    password: str,
    connection_string: str,
    ca_bundle: str,
    network_mode: str = "system",
    network_proxy: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct the strict allowlisted child environment."""
    source = base_env if base_env is not None else dict(os.environ)
    env: dict[str, str] = {}
    for key in ("SystemDrive", "WINDIR", "TEMP", "TMP"):
        if key in source:
            env[key] = source[key]
    system_root = source.get("SystemRoot", source.get("SYSTEMROOT"))
    if system_root is not None:
        env["SystemRoot"] = system_root
    else:
        system_root = r"C:\Windows"
    env["PATH"] = f"{system_root}\\System32;{system_root}"
    env.update({
        "PYTHONUNBUFFERED": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONIOENCODING": "utf-8",
        "CONDUCTOR_SERVER_URL": FIXED_SERVER_URL,
        "CONDUCTOR_HTTP2_ENABLED": "false",
        "SSL_CERT_FILE": ca_bundle,
        "COMEX_WORKER_USER": worker_id,
        "COMEX_WORKER_PASSWORD": password,
        "COMEX_SQL_CONNECTION": connection_string,
        "COMEX_WORKER_INSTANCE": instance,
        "COMEX_WORKER_INSTANCE_DIR": str(instance_dir),
        "COMEX_WORKER_BOOT_ID": boot_id,
        "COMEX_WORKER_CONFIG_REVISION": str(config_revision),
        "COMEX_WORKER_PAIR_GENERATION": str(pair_generation),
        "COMEX_WORKER_CREDENTIAL_GENERATION": "" if credential_generation is None else str(credential_generation),
        "COMEX_WORKER_NETWORK_MODE": network_mode,
        "COMEX_WORKER_VERSION": CLI_VERSION,
        "COMEX_WORKER_SOURCE_REVISION": SOURCE_REVISION,
    })
    if network_proxy:
        env["COMEX_WORKER_NETWORK_PROXY"] = network_proxy
    return env


def run_worker(
    env: dict[str, str],
    *,
    adapter: SqlAdapter | None = None,
    transport=None,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    out_stream=None,
) -> int:
    stream = out_stream if out_stream is not None else sys.stdout
    raw_env = dict(env)
    instance_hint = raw_env.get("COMEX_WORKER_INSTANCE", "unknown")
    logger = EventLogger(instance=instance_hint, stream=stream, scrubber=SecretScrubber())
    try:
        cfg = _validate_env(raw_env)
    except RuntimeConfigError:
        try:
            logger.emit("worker_start_failed", level="error", instance=instance_hint, category="config_error", exit_code=EXIT_CONFIG)
        except Exception:
            pass
        return EXIT_CONFIG
    scrubber = SecretScrubber()
    scrubber.add_secret(cfg["password"])
    scrubber.add_auth(cfg["user"], cfg["password"])
    scrubber.add_secret(cfg["connection"])
    logger = EventLogger(instance=cfg["instance"], stream=stream, scrubber=scrubber)
    stop_event = stop_event or threading.Event()
    policy = NetworkPolicy(
        mode=cfg["network_mode"],
        proxy_url=cfg["network_proxy"],
        ca_bundle=Path(cfg["ca"]),
    )
    try:
        policy.validate()
    except WorkerError:
        logger.emit("worker_start_failed", level="error", instance=cfg["instance"], category="network_policy_error", exit_code=EXIT_NETWORK_POLICY)
        return EXIT_NETWORK_POLICY
    observer = HealthObserver(
        instance=cfg["instance"],
        instance_dir=cfg["instance_dir"],
        boot_id=cfg["boot_id"],
        worker_id=cfg["user"],
        config_revision=cfg["config_revision"],
        pair_generation=cfg["pair_generation"],
        credential_generation=cfg["credential_generation"],
        logger=logger,
        stop_event=stop_event,
        version=cfg["version"],
        source_revision=cfg["source_revision"],
    )
    observer._update(state="starting")
    logger.emit(
        "worker_starting",
        instance=cfg["instance"],
        boot_id=cfg["boot_id"],
        pid=os.getpid(),
        config_revision=cfg["config_revision"],
        credential_generation=cfg["credential_generation"],
        version=cfg["version"],
        source_revision=cfg["source_revision"],
    )
    if stop_event.is_set():
        observer.finalize("stopped")
        logger.emit("worker_stopped", instance=cfg["instance"], reason="requested", in_flight=0)
        return 0
    runner_holder: dict[str, Any] = {}
    try:
        import logging

        logging.disable(logging.CRITICAL)
        from conductor.client.configuration.configuration import Configuration
        from conductor.client.worker.worker import Worker
        from .sdk_policy import build_policy_task_runner

        sql_adapter = adapter or PyodbcSqlAdapter()
        probe = _make_probe(sql_adapter, cfg["connection"])
        worker = Worker(
            task_definition_name=FIXED_TASK_TYPE,
            execute_function=probe,
            worker_id=cfg["user"],
            thread_count=1,
            poll_interval=int(POLL_INTERVAL_SECONDS * 1000),
            register_task_def=False,
            register_schema=False,
        )
        runner_cls = build_policy_task_runner(policy, observer, transport=transport)
        configuration = Configuration(server_api_url=cfg["url"], log_level="CRITICAL")
        runner = runner_cls(worker, configuration, observer)
        credentials = base64.b64encode(f"{cfg['user']}:{cfg['password']}".encode("ascii")).decode("ascii")
        runner.task_client.api_client.default_headers["Authorization"] = "Basic " + credentials
        runner_holder["runner"] = runner
        if stop_event.is_set():
            runner.stop()

        def _watch_stop() -> None:
            while not stop_event.is_set():
                time.sleep(0.05)
            try:
                runner.stop()
            except Exception:
                pass

        watcher = threading.Thread(target=_watch_stop, name="worker-stop-watch", daemon=True)
        watcher.start()

        previous_handlers: dict[int, Any] = {}
        if install_signals and threading.current_thread() is threading.main_thread():
            def _handler(signum, _frame):
                stop_event.set()
                try:
                    logger.emit("worker_stop_requested", instance=cfg["instance"], signal=str(signum))
                except Exception:
                    pass
                try:
                    runner.stop()
                except Exception:
                    pass

            for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    try:
                        previous_handlers[sig] = signal.signal(sig, _handler)
                    except Exception:
                        pass
        try:
            if not stop_event.is_set():
                observer.mark_ready()
            runner.run()
        finally:
            if install_signals and threading.current_thread() is threading.main_thread():
                for sig, handler in previous_handlers.items():
                    try:
                        signal.signal(sig, handler)
                    except Exception:
                        pass
        if stop_event.is_set():
            observer.finalize("stopped")
            logger.emit("worker_stopped", instance=cfg["instance"], reason="requested", in_flight=observer.current().in_flight)
            return 0
        observer.finalize("failed", failure_category="runner_exited")
        logger.emit("worker_stopped", level="error", instance=cfg["instance"], reason="runner_exited", in_flight=observer.current().in_flight)
        return EXIT_RUNTIME
    except Exception as exc:
        category = "runtime_error"
        if isinstance(exc, RuntimeConfigError):
            category = str(exc)
        try:
            observer.finalize("failed", failure_category=category)
            logger.emit("worker_start_failed", level="error", instance=cfg["instance"], category=category, exit_code=EXIT_RUNTIME)
        except Exception:
            pass
        return EXIT_RUNTIME


def main() -> int:
    try:
        return run_worker(dict(os.environ))
    except BaseException:
        return EXIT_RUNTIME
