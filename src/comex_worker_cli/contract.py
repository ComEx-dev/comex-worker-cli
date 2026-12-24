"""Versioned CLI result contract and JSON/JSONL output."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .errors import ErrorCode, WorkerError
from .limits import CLI_VERSION, RESULT_SCHEMA_VERSION


class Outcome(str, Enum):
    SUCCESS = "success"
    NO_CHANGE = "no_change"
    PLAN = "plan"
    FAILED = "failed"
    DENIED = "denied"
    INVALID = "invalid"
    PARTIAL = "partial"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


@dataclass
class WarningItem:
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass
class CommandResult:
    data: Any = None
    outcome: Outcome = Outcome.SUCCESS
    warnings: list[WarningItem] = field(default_factory=list)
    extra_meta: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 0
    human: str | None = None


def _default(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if hasattr(value, "__dataclass_fields__"):
        return value.__dict__
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def dumps_line(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_default) + "\n"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_envelope(
    *,
    command: str,
    exit_code: int,
    result: CommandResult | None = None,
    error: WorkerError | None = None,
    started_utc: str | None = None,
) -> dict[str, Any]:
    outcome = Outcome.FAILED if error is not None else (result.outcome if result else Outcome.SUCCESS)
    if error is not None and result is not None and result.outcome == Outcome.PARTIAL:
        outcome = Outcome.PARTIAL
    payload: dict[str, Any] = {
        "schema_version": RESULT_SCHEMA_VERSION,
        "cli_version": CLI_VERSION,
        "command": command,
        "ok": error is None and exit_code == 0,
        "outcome": outcome.value,
        "exit_code": exit_code,
        "data": result.data if result is not None else None,
        "error": error.to_dict() if error is not None else None,
        "warnings": [w.to_dict() for w in (result.warnings if result else [])],
        "meta": {
            "utc": utc_now_iso(),
            "started_utc": started_utc or utc_now_iso(),
        },
    }
    if result is not None:
        payload["meta"].update(result.extra_meta)
    return payload


def encode_record(record: dict[str, Any]) -> str:
    return dumps_line(record)


def error_exit_code(code: ErrorCode) -> int:
    from .errors import ERROR_META

    return ERROR_META[code].exit_code
