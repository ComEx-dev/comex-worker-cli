"""Service failure history, service state and public status views."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .errors import ErrorCode, WorkerError
from .fs import atomic_write_json
from .health import parse_utc
from .limits import FAILURE_BLOCK_AFTER, FAILURE_HEALTHY_RESET_SECONDS, FAILURE_WINDOW_SECONDS

FAILURE_SCHEMA = 1
SERVICE_STATE_SCHEMA = 1
PUBLIC_SCHEMA = 1

SERVICE_STATE_FIELDS = {
    "schema", "instance", "boot_id", "child_pid", "started_utc", "updated_utc",
    "state", "failure_class", "failure_category", "exit_code", "blocked",
}
SERVICE_STATES = ("starting", "running", "stopping", "stopped", "failed")
FAILURE_CLASSES = (None, "clean_stop", "crash", "reported_error")


def runtime_dir(instance_dir: Path) -> Path:
    return Path(instance_dir) / "state" / "runtime"


def failure_state_path(instance_dir: Path) -> Path:
    return runtime_dir(instance_dir) / "failure.json"


def service_state_path(instance_dir: Path) -> Path:
    return runtime_dir(instance_dir) / "service.json"


def public_status_path(instance_dir: Path) -> Path:
    return Path(instance_dir) / "state" / "public.json"


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class FailureStore:
    def __init__(self, instance_dir: Path) -> None:
        self.path = failure_state_path(instance_dir)

    def _default(self) -> dict[str, Any]:
        return {"schema": FAILURE_SCHEMA, "events": [], "blocked": False, "blocked_utc": None}

    def load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._default()
        if not isinstance(raw, dict) or raw.get("schema") != FAILURE_SCHEMA:
            return self._default()
        events = raw.get("events")
        if not isinstance(events, list):
            events = []
        clean_events: list[dict[str, Any]] = []
        for item in events:
            if isinstance(item, dict) and isinstance(item.get("timestamp"), str) and isinstance(item.get("category"), str):
                clean_events.append({
                    "timestamp": item["timestamp"],
                    "category": item["category"],
                    "exit_code": item.get("exit_code") if isinstance(item.get("exit_code"), int) else 0,
                })
        return {
            "schema": FAILURE_SCHEMA,
            "events": clean_events,
            "blocked": bool(raw.get("blocked", False)),
            "blocked_utc": raw.get("blocked_utc") if isinstance(raw.get("blocked_utc"), str) else None,
        }

    def save(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, state, mode=0o600)

    def record_failure(
        self,
        category: str,
        exit_code: int,
        *,
        now: datetime,
        block_after: int = FAILURE_BLOCK_AFTER,
        window_seconds: float = FAILURE_WINDOW_SECONDS,
    ) -> dict[str, Any]:
        state = self.load()
        now = now.astimezone(timezone.utc)
        cutoff = now - timedelta(seconds=window_seconds)
        recent = []
        for event in state["events"]:
            ts = parse_utc(event["timestamp"])
            if ts is not None and ts >= cutoff:
                recent.append(event)
        recent.append({"timestamp": _utc(now), "category": category, "exit_code": int(exit_code)})
        state["events"] = recent
        if len(recent) >= block_after:
            state["blocked"] = True
            state["blocked_utc"] = state.get("blocked_utc") or _utc(now)
        self.save(state)
        return state

    def record_healthy(self, *, now: datetime, reset_after_seconds: float = FAILURE_HEALTHY_RESET_SECONDS) -> bool:
        state = self.load()
        if state["blocked"] or not state["events"]:
            return False
        last = None
        for event in state["events"]:
            ts = parse_utc(event["timestamp"])
            if ts is not None and (last is None or ts > last):
                last = ts
        if last is not None and (now.astimezone(timezone.utc) - last).total_seconds() >= reset_after_seconds:
            self.save(self._default())
            return True
        return False

    def reset(self) -> dict[str, Any]:
        state = self._default()
        self.save(state)
        return state

    def is_blocked(self) -> bool:
        return bool(self.load()["blocked"])


def write_service_state(instance_dir: Path, payload: dict[str, Any]) -> Path:
    data = {key: payload.get(key) for key in SERVICE_STATE_FIELDS}
    data["schema"] = SERVICE_STATE_SCHEMA
    atomic_write_json(service_state_path(instance_dir), data, mode=0o644)
    return service_state_path(instance_dir)


def read_service_state(instance_dir: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(service_state_path(instance_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != SERVICE_STATE_SCHEMA:
        return None
    if raw.get("state") not in SERVICE_STATES:
        return None
    if raw.get("failure_class") not in FAILURE_CLASSES:
        return None
    out = {key: raw.get(key) for key in SERVICE_STATE_FIELDS}
    out["schema"] = SERVICE_STATE_SCHEMA
    return out


def read_public_status(instance_dir: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(public_status_path(instance_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != PUBLIC_SCHEMA:
        return None
    allowed = {
        "schema", "instance", "worker_id", "config_revision", "pair_generation", "runtime_release",
        "setup_phase", "credential_present", "service_name", "install_id",
        "image_path", "python_class", "service_account", "updated_utc",
    }
    if not isinstance(raw.get("instance"), str):
        return None
    return {k: raw.get(k) for k in allowed if k in raw}
