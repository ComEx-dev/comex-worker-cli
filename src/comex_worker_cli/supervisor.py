"""Service supervisor: credential load, child containment, logging and failure policy."""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import InstanceConfig
from .contract import utc_now_iso
from .credentials import CredentialStore
from .errors import ErrorCode, WorkerError
from .fs import sha256_file
from .health import HealthThresholds, parse_utc, read_snapshot
from .limits import (
    FIXED_SERVER_URL,
    LOG_READ_MAX_LINE_BYTES,
    STOP_GRACE_SECONDS,
)
from .runtime_releases import verify_release_dir
from .logging_safe import (
    PROTOCOL_PREFIX,
    BoundedLogWriter,
    EventLogger,
    SecretScrubber,
    sanitize_record,
)
from .runtime_state import FailureStore, write_service_state
from .runtime_worker import EXIT_CONFIG, EXIT_NETWORK_POLICY, EXIT_RUNTIME, REPORTED_EXIT_CODES, build_worker_environment
from .system import CredentialProtector, System

EXIT_OK = 0
EXIT_FAILURE = 1


class NullJob:
    def assign(self, pid: int) -> None:
        pass

    def terminate(self, exit_code: int = 1) -> None:
        pass

    def close(self) -> None:
        pass


def pump_child_output(
    stream,
    *,
    instance: str,
    writer: BoundedLogWriter,
    logger: EventLogger,
    scrubber: SecretScrubber,
) -> None:
    """Read child output without trusting it; emit only allowlisted events/counts."""
    if stream is None:
        return
    buffer = b""
    discarding = False

    def process_line(raw: bytes) -> None:
        nonlocal discarding
        raw = raw.rstrip(b"\r")
        if not raw:
            return
        if len(raw) > LOG_READ_MAX_LINE_BYTES:
            logger.emit("child_output_suppressed", level="warning", instance=instance, bytes=len(raw))
            return
        if raw.startswith(PROTOCOL_PREFIX.encode("utf-8")):
            try:
                payload = raw[len(PROTOCOL_PREFIX):].decode("utf-8")
                import json

                record = json.loads(payload)
            except Exception:
                logger.emit("child_protocol_invalid", level="warning", instance=instance)
                return
            if not isinstance(record, dict) or record.get("instance") not in (instance, None):
                logger.emit("child_protocol_invalid", level="warning", instance=instance)
                return
            sanitized = sanitize_record(record, scrubber=scrubber)
            if sanitized is None:
                logger.emit("child_protocol_invalid", level="warning", instance=instance)
                return
            writer.write_record(sanitized)
            return
        logger.emit("child_output_suppressed", level="warning", instance=instance, bytes=len(raw))

    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            buffer += chunk
            while True:
                idx = buffer.find(b"\n")
                if idx < 0:
                    break
                line, buffer = buffer[:idx], buffer[idx + 1:]
                if discarding:
                    discarding = False
                    continue
                process_line(line)
            if len(buffer) > LOG_READ_MAX_LINE_BYTES:
                logger.emit("child_output_suppressed", level="warning", instance=instance, bytes=len(buffer))
                buffer = b""
                discarding = True
        if buffer and not discarding:
            process_line(buffer)
    except Exception:
        # The log path must never hang or crash the service.
        pass


class Supervisor:
    """One supervisor run for one service start."""

    def __init__(
        self,
        *,
        system: System,
        instance_dir: Path,
        instance_name: str,
        protector: CredentialProtector | None = None,
        job_factory: Callable[[], Any] | None = None,
        base_env: dict[str, str] | None = None,
        stop_grace_seconds: float = STOP_GRACE_SECONDS,
        poll_interval: float = 0.1,
        now_iso: Callable[[], str] = utc_now_iso,
        now_datetime: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        heartbeat_thresholds: HealthThresholds | None = None,
        heartbeat_alerts: bool = True,
    ) -> None:
        self.system = system
        self.instance_dir = Path(instance_dir)
        self.instance_name = instance_name
        self.protector = protector
        self.job_factory = job_factory
        self.base_env = base_env
        self.stop_grace_seconds = stop_grace_seconds
        self.poll_interval = poll_interval
        self.now_iso = now_iso
        self.now_datetime = now_datetime or (lambda: datetime.now(timezone.utc))
        self.monotonic = monotonic
        self.sleep = sleep
        self.heartbeat_thresholds = heartbeat_thresholds or HealthThresholds()
        self.heartbeat_alerts = heartbeat_alerts
        self.logger: EventLogger | None = None
        self._writer: BoundedLogWriter | None = None
        self._alert_state = "ok"

    # -- helpers ---------------------------------------------------------
    def _state(self, **fields: Any) -> None:
        payload = {
            "schema": 1,
            "instance": self.instance_name,
            "boot_id": self.system.boot_id(),
            "child_pid": fields.pop("child_pid", None),
            "started_utc": fields.pop("started_utc", self.now_iso()),
            "updated_utc": self.now_iso(),
            "state": fields.pop("state", "stopped"),
            "failure_class": fields.pop("failure_class", None),
            "failure_category": fields.pop("failure_category", None),
            "exit_code": fields.pop("exit_code", 0),
            "blocked": fields.pop("blocked", False),
        }
        try:
            write_service_state(self.instance_dir, payload)
        except Exception:
            pass

    def _record_failure(self, failure_class: str, category: str, exit_code: int, *, started_utc: str | None = None) -> int:
        failure_store = FailureStore(self.instance_dir)
        state = failure_store.record_failure(category, exit_code, now=self.now_datetime())
        blocked = bool(state.get("blocked"))
        self._state(
            state="failed",
            failure_class=failure_class,
            failure_category=category,
            exit_code=exit_code,
            blocked=blocked,
            started_utc=started_utc or self.now_iso(),
        )
        if self.logger is not None:
            try:
                self.logger.emit(
                    "service_failure",
                    level="error",
                    instance=self.instance_name,
                    failure_class=failure_class,
                    category=category,
                    exit_code=int(exit_code),
                )
                if blocked:
                    self.logger.emit("failure_blocked", level="error", instance=self.instance_name, count=len(state.get("events", [])))
            except Exception:
                pass
        return EXIT_FAILURE

    def _finish_clean_stop(self, started_utc: str) -> int:
        self._state(state="stopped", failure_class="clean_stop", failure_category=None, exit_code=0, started_utc=started_utc, child_pid=None)
        if self.logger is not None:
            try:
                self.logger.emit("service_stopped", instance=self.instance_name, clean=True)
            except Exception:
                pass
        return EXIT_OK

    def _validate_config(self, config: InstanceConfig) -> str | None:
        if config.server_url != FIXED_SERVER_URL:
            return "bad_config"
        if config.http2_enabled is not False:
            return "bad_config"
        if config.worker_id is None or config.sql is None:
            return "bad_config"
        if config.runtime_release is None:
            return "bad_config"
        if not Path(config.ca_bundle).is_file():
            return "bad_config"
        worker_script = self.instance_dir / "worker.py"
        if not worker_script.is_file():
            return "bad_config"
        expected = config.installed_hashes.get("worker.py")
        if expected is not None:
            try:
                if sha256_file(worker_script) != expected:
                    return "drift_detected"
            except OSError:
                return "bad_config"
        return None

    def _resolve_python(self, config: InstanceConfig) -> Path:
        root = Path(config.root)
        release_dir = root / "releases" / str(config.runtime_release)
        python = self.system.locate_python_for_release(release_dir)
        if not python.is_file():
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Runtime release interpreter is missing.")
        return python

    # -- main ------------------------------------------------------------
    def run(self, stop_event: threading.Event) -> int:
        logs_dir = self.instance_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        scrubber = SecretScrubber()
        writer = BoundedLogWriter(logs_dir / "worker.log", scrubber=scrubber)
        self._writer = writer
        logger = EventLogger(instance=self.instance_name, writer=writer, scrubber=scrubber, now_fn=self.now_iso)
        self.logger = logger
        started_utc = self.now_iso()
        if stop_event.is_set():
            return self._finish_clean_stop(started_utc)
        process = None
        job = None
        reader: threading.Thread | None = None
        try:
            failure_store = FailureStore(self.instance_dir)
            try:
                protector = self.protector or self.system.credential_protector()
                store = CredentialStore(self.instance_dir, protector, system=self.system, clock=self.now_iso)
                pair = store.read_active_pair(require_credential=True)
                config = pair.config
                credential = pair.credential
                assert credential is not None
            except WorkerError as exc:
                category = "credential_error" if exc.code is ErrorCode.CREDENTIAL_ERROR else "bad_config"
                if failure_store.is_blocked():
                    logger.emit("failure_blocked", level="error", instance=self.instance_name, count=len(failure_store.load().get("events", [])))
                    self._state(state="stopped", failure_class="reported_error", failure_category="failure_blocked", blocked=True, started_utc=started_utc)
                    return EXIT_OK
                return self._record_failure("reported_error", category, EXIT_CONFIG, started_utc=started_utc)
            if failure_store.is_blocked():
                logger.emit("failure_blocked", level="error", instance=self.instance_name, count=len(failure_store.load().get("events", [])))
                self._state(state="stopped", failure_class="reported_error", failure_category="failure_blocked", blocked=True, started_utc=started_utc)
                return EXIT_OK
            scrubber.add_secret(credential.password)
            scrubber.add_auth(credential.worker_id, credential.password)
            try:
                connection = config.sql.connection_string() if config.sql is not None else ""
            except WorkerError:
                connection = ""
            scrubber.add_secret(connection)
            problem = self._validate_config(config)
            if problem is not None:
                return self._record_failure("reported_error", problem, EXIT_CONFIG, started_utc=started_utc)
            try:
                release_dir = Path(config.root) / "releases" / str(config.runtime_release)
                release_ok, _release_reason = verify_release_dir(release_dir, expected_worker_sha=config.installed_hashes.get("worker.py"))
                if not release_ok:
                    return self._record_failure("reported_error", "runtime_corrupt", EXIT_CONFIG, started_utc=started_utc)
                try:
                    release_manifest = json.loads((release_dir / "manifest.json").read_text(encoding="utf-8"))
                except Exception:
                    release_manifest = {}
                worker_source_revision = release_manifest.get("source_revision", "comex-worker-cli-0.1.0")
                python = self._resolve_python(config)
            except WorkerError:
                return self._record_failure("reported_error", "runtime_missing", EXIT_CONFIG, started_utc=started_utc)
            env = build_worker_environment(
                instance=self.instance_name,
                instance_dir=self.instance_dir,
                boot_id=self.system.boot_id(),
                config_revision=config.config_revision,
                pair_generation=pair.generation,
                credential_generation=credential.credential_generation,
                worker_id=credential.worker_id,
                password=credential.password,
                connection_string=connection,
                ca_bundle=config.ca_bundle,
                network_mode=config.network.mode,
                network_proxy=config.network.proxy_url,
                base_env=self.base_env,
            )
            env["COMEX_WORKER_SITE_DIR"] = str(Path(config.root) / "releases" / str(config.runtime_release) / "site")
            try:
                manifest = json.loads((Path(config.root) / "releases" / str(config.runtime_release) / "manifest.json").read_text(encoding="utf-8"))
                env["COMEX_WORKER_SOURCE_REVISION"] = str(manifest.get("source_revision", env.get("COMEX_WORKER_SOURCE_REVISION", "comex-worker-cli-0.1.0")))
            except Exception:
                pass
            if stop_event.is_set():
                return self._finish_clean_stop(started_utc)
            args = [str(python), "-I", "-u", str(self.instance_dir / "worker.py")]
            self._state(state="starting", started_utc=started_utc, child_pid=None)
            try:
                process = self.system.spawn_worker(args, env=env, cwd=str(self.instance_dir))
            except Exception:
                return self._record_failure("reported_error", "child_spawn_failed", EXIT_RUNTIME, started_utc=started_utc)
            if self.job_factory is not None:
                job = self.job_factory()
            elif os.name == "nt":
                from .windows.job import WindowsJobObject

                job = WindowsJobObject()
            else:
                job = NullJob()
            try:
                job.assign(int(process.pid))
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    job.close()
                except Exception:
                    pass
                return self._record_failure("reported_error", "job_object_failed", EXIT_RUNTIME, started_utc=started_utc)
            reader = threading.Thread(
                target=pump_child_output,
                args=(process.stdout,),
                kwargs={
                    "instance": self.instance_name,
                    "writer": writer,
                    "logger": logger,
                    "scrubber": scrubber,
                },
                name="worker-log-pump",
                daemon=True,
            )
            reader.start()
            self._state(state="running", started_utc=started_utc, child_pid=int(process.pid))
            logger.emit("service_started", instance=self.instance_name, pid=int(process.pid), boot_id=self.system.boot_id())

            while True:
                try:
                    exit_code_now = process.poll()
                except Exception:
                    exit_code_now = 1
                if exit_code_now is not None:
                    # A planned stop wins over a simultaneous child exit.
                    if stop_event.is_set():
                        return self._stop_child(process, job, reader, started_utc)
                    break
                if stop_event.is_set():
                    return self._stop_child(process, job, reader, started_utc)
                self._monitor_heartbeat(config)
                self.sleep(self.poll_interval)

            exit_code = int(exit_code_now if isinstance(exit_code_now, int) else 1)
            if reader is not None:
                reader.join(timeout=1.5)
            try:
                job.close()
            except Exception:
                pass
            if exit_code in REPORTED_EXIT_CODES:
                failure_class = "reported_error"
                category = REPORTED_EXIT_CODES[exit_code]
            else:
                failure_class = "crash"
                category = "unexpected_exit" if exit_code == 0 else "child_exit"
            return self._record_failure(failure_class, category, exit_code, started_utc=started_utc)
        except Exception:
            return self._record_failure("crash", "supervisor_error", EXIT_FAILURE, started_utc=started_utc)
        finally:
            try:
                if job is not None:
                    job.close()
            except Exception:
                pass
            try:
                if writer is not None:
                    writer.close()
            except Exception:
                pass

    def _monitor_heartbeat(self, config: InstanceConfig) -> None:
        if not self.heartbeat_alerts:
            return
        snapshot = read_snapshot(self.instance_dir)
        if snapshot is None:
            return
        hb = snapshot.heartbeat_datetime()
        if hb is None:
            return
        now = self.now_datetime().astimezone(timezone.utc)
        age = max(0.0, (now - hb).total_seconds())
        if age > self.heartbeat_thresholds.critical_seconds:
            state = "critical"
        elif age > self.heartbeat_thresholds.warning_seconds:
            state = "warning"
        else:
            state = "ok"
        if state != self._alert_state and self.logger is not None:
            try:
                if state == "warning":
                    self.logger.emit("heartbeat_warning", level="warning", instance=self.instance_name, age_seconds=int(age), threshold_seconds=int(self.heartbeat_thresholds.warning_seconds))
                elif state == "critical":
                    self.logger.emit("heartbeat_critical", level="error", instance=self.instance_name, age_seconds=int(age), threshold_seconds=int(self.heartbeat_thresholds.critical_seconds))
                elif self._alert_state in ("warning", "critical"):
                    self.logger.emit("heartbeat_recovered", instance=self.instance_name)
            except Exception:
                pass
        self._alert_state = state
        if state == "ok" and snapshot.poll_outcome == "ok":
            try:
                if FailureStore(self.instance_dir).record_healthy(now=now):
                    if self.logger is not None:
                        self.logger.emit("failure_reset", instance=self.instance_name)
            except Exception:
                pass

    def _stop_child(self, process, job, reader: threading.Thread | None, started_utc: str) -> int:
        if self.logger is not None:
            try:
                self.logger.emit("service_stop_requested", instance=self.instance_name)
            except Exception:
                pass
        self._state(state="stopping", started_utc=started_utc, child_pid=int(process.pid))
        try:
            self.system.graceful_stop(process)
        except Exception:
            pass
        deadline = self.monotonic() + self.stop_grace_seconds
        while True:
            try:
                if process.poll() is not None:
                    break
            except Exception:
                break
            if self.monotonic() >= deadline:
                break
            self.sleep(min(0.05, max(0.0, deadline - self.monotonic())))
        if process.poll() is None:
            try:
                job.terminate(1)
            except Exception:
                pass
            kill_deadline = self.monotonic() + 3.0
            while process.poll() is None and self.monotonic() < kill_deadline:
                self.sleep(0.05)
            if process.poll() is None:
                try:
                    process.kill()
                except Exception:
                    pass
        if reader is not None:
            reader.join(timeout=1.5)
        try:
            job.close()
        except Exception:
            pass
        exit_code = process.poll()
        self._state(state="stopped", failure_class="clean_stop", failure_category=None, exit_code=int(exit_code or 0), started_utc=started_utc, child_pid=None)
        if self.logger is not None:
            try:
                self.logger.emit("service_stopped", instance=self.instance_name, clean=True)
            except Exception:
                pass
        return EXIT_OK
