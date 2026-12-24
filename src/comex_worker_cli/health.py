"""Per-instance health snapshot and readiness evaluation."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .errors import ErrorCode, WorkerError
from .fs import atomic_write_json
from .limits import (
    HEARTBEAT_CRITICAL_SECONDS,
    HEARTBEAT_WARNING_SECONDS,
    HEALTH_SCHEMA_VERSION,
    READINESS_MAX_SNAPSHOT_AGE_SECONDS,
)
from .platform_types import ServiceRecord

SNAPSHOT_FIELDS = {
    "schema", "instance", "boot_id", "pid", "worker_id", "config_revision",
    "pair_generation", "credential_generation", "started_utc", "heartbeat_utc",
    "state", "poll_outcome", "last_poll_utc", "polls_ok", "polls_failed",
    "poll_gets", "v2_handoffs", "in_flight", "last_accepted_update",
    "sql_evidence", "end_to_end_evidence", "failure_category", "version",
    "source_revision",
}
SNAPSHOT_STATES = ("starting", "running", "stopping", "stopped", "failed")
POLL_OUTCOMES = ("unknown", "ok", "auth_failed", "http_error", "network_error", "timeout", "error", "shutting_down")
EVIDENCE_VALUES = ("unknown", "true", "false")


@dataclass(frozen=True)
class HealthThresholds:
    warning_seconds: float = HEARTBEAT_WARNING_SECONDS
    critical_seconds: float = HEARTBEAT_CRITICAL_SECONDS
    readiness_max_age_seconds: float = READINESS_MAX_SNAPSHOT_AGE_SECONDS


def parse_utc(value: str) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class HealthSnapshot:
    schema: int
    instance: str
    boot_id: str
    pid: int
    worker_id: str | None
    config_revision: int
    pair_generation: int
    credential_generation: int | None
    started_utc: str
    heartbeat_utc: str
    state: str
    poll_outcome: str
    last_poll_utc: str | None
    polls_ok: int
    polls_failed: int
    poll_gets: int
    v2_handoffs: int
    in_flight: int
    last_accepted_update: dict[str, Any] | None
    sql_evidence: str
    end_to_end_evidence: str
    failure_category: str | None
    version: str
    source_revision: str

    def to_dict(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in SNAPSHOT_FIELDS}

    def heartbeat_datetime(self) -> datetime | None:
        return parse_utc(self.heartbeat_utc)


def _bad(message: str) -> WorkerError:
    return WorkerError(ErrorCode.CONFIG_INVALID, message)


def health_from_dict(raw: object) -> HealthSnapshot:
    if not isinstance(raw, dict) or set(raw) != SNAPSHOT_FIELDS:
        raise _bad("Health snapshot shape is invalid.")
    if raw["schema"] != HEALTH_SCHEMA_VERSION:
        raise _bad("Unsupported health snapshot schema.")
    for key in ("instance", "boot_id", "started_utc", "heartbeat_utc", "state", "poll_outcome", "sql_evidence", "end_to_end_evidence", "version", "source_revision"):
        if not isinstance(raw[key], str):
            raise _bad(f"Health snapshot {key} is invalid.")
    if raw["state"] not in SNAPSHOT_STATES:
        raise _bad("Health snapshot state is invalid.")
    if raw["poll_outcome"] not in POLL_OUTCOMES:
        raise _bad("Health snapshot poll_outcome is invalid.")
    if raw["sql_evidence"] not in EVIDENCE_VALUES or raw["end_to_end_evidence"] not in EVIDENCE_VALUES:
        raise _bad("Health snapshot evidence value is invalid.")
    for key in ("pid", "config_revision", "pair_generation", "polls_ok", "polls_failed", "poll_gets", "v2_handoffs", "in_flight"):
        if not isinstance(raw[key], int) or isinstance(raw[key], bool) or raw[key] < 0:
            raise _bad(f"Health snapshot {key} is invalid.")
    for key in ("worker_id", "last_poll_utc", "failure_category"):
        if raw[key] is not None and not isinstance(raw[key], str):
            raise _bad(f"Health snapshot {key} is invalid.")
    if raw["credential_generation"] is not None and (not isinstance(raw["credential_generation"], int) or isinstance(raw["credential_generation"], bool)):
        raise _bad("Health snapshot credential_generation is invalid.")
    if raw["last_accepted_update"] is not None:
        lau = raw["last_accepted_update"]
        if not isinstance(lau, dict) or set(lau) != {"utc", "status", "sql_ok", "task_id"}:
            raise _bad("Health snapshot last_accepted_update is invalid.")
        if not isinstance(lau["utc"], str) or not isinstance(lau["status"], str):
            raise _bad("Health snapshot last_accepted_update is invalid.")
        if lau["sql_ok"] not in (True, False, None):
            raise _bad("Health snapshot last_accepted_update sql_ok is invalid.")
        if lau["task_id"] is not None and not isinstance(lau["task_id"], str):
            raise _bad("Health snapshot last_accepted_update task_id is invalid.")
    return HealthSnapshot(**{field: raw[field] for field in SNAPSHOT_FIELDS})


def health_path(instance_dir: Path) -> Path:
    return Path(instance_dir) / "state" / "runtime" / "health.json"


def write_snapshot(instance_dir: Path, snapshot: HealthSnapshot) -> Path:
    path = health_path(instance_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, snapshot.to_dict(), mode=0o644)
    return path


def read_snapshot(instance_dir: Path) -> HealthSnapshot | None:
    path = health_path(instance_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        return health_from_dict(raw)
    except WorkerError:
        return None


@dataclass
class ServiceEvaluator:
    """Read-only readiness/health evaluation for one instance."""

    now: datetime
    thresholds: HealthThresholds = HealthThresholds()

    def evaluate(
        self,
        snapshot: HealthSnapshot | None,
        service: ServiceRecord | None,
        *,
        expected_worker_id: str | None = None,
        expected_config_revision: int | None = None,
        expected_pair_generation: int | None = None,
        service_failure_class: str | None = None,
        failure_blocked: bool = False,
    ) -> dict[str, Any]:
        checks: list[dict[str, str]] = []
        now = self.now.astimezone(timezone.utc)
        age: float | None = None
        fresh = False
        hb = snapshot.heartbeat_datetime() if snapshot else None
        if hb is not None:
            age = max(0.0, (now - hb).total_seconds())
        if service is None:
            checks.append({"name": "service_running", "status": "fail", "evidence": "measured", "detail": "service_not_installed"})
        elif service.state == "running":
            checks.append({"name": "service_running", "status": "pass", "evidence": "measured", "detail": "service_running"})
        else:
            checks.append({"name": "service_running", "status": "fail", "evidence": "measured", "detail": f"service_{service.state}"})
        if snapshot is None or hb is None:
            checks.append({"name": "snapshot_fresh", "status": "fail", "evidence": "unavailable", "detail": "snapshot_missing_or_malformed"})
            checks.append({"name": "child_healthy", "status": "unknown", "evidence": "unavailable", "detail": "snapshot_unavailable"})
            checks.append({"name": "polling", "status": "unknown", "evidence": "unavailable", "detail": "snapshot_unavailable"})
        else:
            if age is not None and age <= self.thresholds.readiness_max_age_seconds:
                fresh = True
                checks.append({"name": "snapshot_fresh", "status": "pass", "evidence": "measured", "detail": f"age_seconds={int(age)}"})
            else:
                checks.append({"name": "snapshot_fresh", "status": "fail", "evidence": "stale", "detail": f"age_seconds={int(age or 0)}"})
            if not fresh:
                checks.append({"name": "child_healthy", "status": "fail", "evidence": "stale", "detail": "snapshot_stale"})
                checks.append({"name": "polling", "status": "fail", "evidence": "stale", "detail": "snapshot_stale"})
            else:
                if snapshot.state == "running" and snapshot.failure_category is None and not failure_blocked and service_failure_class is None:
                    checks.append({"name": "child_healthy", "status": "pass", "evidence": "measured", "detail": "child_running"})
                else:
                    detail = snapshot.failure_category or service_failure_class or ("failure_blocked" if failure_blocked else f"child_{snapshot.state}")
                    checks.append({"name": "child_healthy", "status": "fail", "evidence": "measured", "detail": detail})
                if snapshot.poll_outcome == "ok":
                    checks.append({"name": "polling", "status": "pass", "evidence": "measured", "detail": "poll_ok"})
                else:
                    checks.append({"name": "polling", "status": "fail", "evidence": "measured", "detail": f"poll_{snapshot.poll_outcome}"})
                if expected_worker_id is not None or expected_config_revision is not None or expected_pair_generation is not None:
                    mismatches: list[str] = []
                    if expected_worker_id is not None and snapshot.worker_id != expected_worker_id:
                        mismatches.append("worker_id")
                    if expected_config_revision is not None and snapshot.config_revision != expected_config_revision:
                        mismatches.append("config_revision")
                    if expected_pair_generation is not None and snapshot.pair_generation != expected_pair_generation:
                        mismatches.append("pair_generation")
                    if mismatches:
                        checks.append({"name": "active_inputs", "status": "fail", "evidence": "measured", "detail": "pending_restart:" + ",".join(mismatches)})
                    else:
                        checks.append({"name": "active_inputs", "status": "pass", "evidence": "measured", "detail": "active"})
                else:
                    checks.append({"name": "active_inputs", "status": "pass", "evidence": "measured", "detail": "not_checked"})
        if failure_blocked:
            checks.append({"name": "failure_block", "status": "fail", "evidence": "measured", "detail": "repeated_failures_blocked"})
        if service_failure_class is not None:
            checks.append({"name": "failure_class", "status": "fail", "evidence": "measured", "detail": service_failure_class})

        alerts: list[dict[str, Any]] = []
        if age is not None:
            if age > self.thresholds.critical_seconds:
                alerts.append({"code": "heartbeat_critical", "age_seconds": int(age), "threshold_seconds": int(self.thresholds.critical_seconds)})
            elif age > self.thresholds.warning_seconds:
                alerts.append({"code": "heartbeat_warning", "age_seconds": int(age), "threshold_seconds": int(self.thresholds.warning_seconds)})

        required_fail = any(c["status"] != "pass" for c in checks if c["name"] in {
            "service_running", "snapshot_fresh", "child_healthy", "polling", "active_inputs", "failure_block", "failure_class",
        })
        ready = not required_fail and fresh
        if fresh and snapshot is not None:
            if snapshot.last_accepted_update is not None and snapshot.last_accepted_update.get("sql_ok") is True:
                sql_ok = "true"
                end_to_end = "true"
            elif snapshot.last_accepted_update is not None and snapshot.last_accepted_update.get("sql_ok") is False:
                sql_ok = "false"
                end_to_end = "false"
            else:
                sql_ok = snapshot.sql_evidence if snapshot.sql_evidence in EVIDENCE_VALUES else "unknown"
                end_to_end = snapshot.end_to_end_evidence if snapshot.end_to_end_evidence in EVIDENCE_VALUES else "unknown"
        else:
            sql_ok = "unknown"
            end_to_end = "unknown"
        return {
            "ready": ready,
            "polling_ready": ready,
            "checks": checks,
            "alerts": alerts,
            "heartbeat_age_seconds": None if age is None else int(age),
            "sql_ok": sql_ok,
            "end_to_end": end_to_end,
            "failure_category": (snapshot.failure_category if snapshot else None) or service_failure_class,
            "snapshot": snapshot.to_dict() if snapshot else None,
            "evidence": {"snapshot": "measured" if fresh else ("stale" if snapshot else "unavailable")},
        }


def wait_ready(
    evaluate: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float,
    poll_interval: float = 0.5,
    clock=time.monotonic,
    sleep=time.sleep,
) -> tuple[dict[str, Any], bool]:
    deadline = clock() + max(0.0, timeout_seconds)
    while True:
        report = evaluate()
        if report.get("ready"):
            return report, False
        if clock() >= deadline:
            return report, True
        sleep(min(poll_interval, max(0.0, deadline - clock())))
