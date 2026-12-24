"""Allowlisted structured events, secret scrubbing and bounded log files."""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .errors import ErrorCode, WorkerError
from .limits import LOG_BACKUP_COUNT, LOG_LINE_MAX_BYTES, LOG_MAX_BYTES, LOG_READ_MAX_LINE_BYTES

PROTOCOL_PREFIX = "@@CWC_EVENT@@ "
_EVENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_LEVELS = {"debug", "info", "warning", "error", "critical"}
_BASE_FIELDS = {"schema_version", "event_id", "timestamp", "level", "event"}

# Allowlist: every emitted event and its permitted fields. Strings are bounded
# and control-escaped; secrets are scrubbed before serialization.
_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "worker_starting": ("instance", "boot_id", "pid", "config_revision", "credential_generation", "version", "source_revision"),
    "worker_ready": ("instance", "boot_id", "pid"),
    "poll_completed": ("instance", "ok", "duration_ms", "tasks_received"),
    "poll_failed": ("instance", "category", "duration_ms"),
    "task_started": ("instance", "task_id", "in_flight"),
    "task_completed": ("instance", "task_id", "sql_ok", "outcome", "duration_ms"),
    "task_failed": ("instance", "task_id", "category", "terminal"),
    "task_update_accepted": ("instance", "task_id", "next_task", "v2_handoff", "status"),
    "task_update_failed": ("instance", "task_id", "category", "ambiguous", "attempts"),
    "v2_handoff_abandoned": ("instance", "task_id"),
    "worker_stop_requested": ("instance", "signal"),
    "worker_stopped": ("instance", "reason", "in_flight"),
    "worker_start_failed": ("instance", "category", "exit_code"),
    "heartbeat_warning": ("instance", "age_seconds", "threshold_seconds"),
    "heartbeat_critical": ("instance", "age_seconds", "threshold_seconds"),
    "heartbeat_recovered": ("instance",),
    "service_started": ("instance", "pid", "boot_id"),
    "service_stop_requested": ("instance",),
    "service_stopped": ("instance", "clean"),
    "service_failure": ("instance", "failure_class", "category", "exit_code"),
    "failure_blocked": ("instance", "count"),
    "failure_reset": ("instance",),
    "child_output_suppressed": ("instance", "bytes"),
    "child_protocol_invalid": ("instance",),
    "config_drift": ("instance", "path"),
}
_FIELD_MAX_STR = 512
_FIELD_MAX_INT = 2**63 - 1

_PATTERNS = [
    re.compile(r"(?i)authorization\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)(?:proxy-)?authorization\s*[:=]\s*.*"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{4,}"),
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*[^\s;,\"']+"),
    re.compile(r"(?i)DRIVER=\{[^}]+\};[^\r\n]*"),
    re.compile(r"(?i)SERVER=tcp:[^;\s]+"),
]


class SecretScrubber:
    """Replace known secrets and sensitive-shaped fragments with [redacted]."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add_secret(self, value: str | bytes | None) -> None:
        if value is None:
            return
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except Exception:
                return
        if len(value) >= 3:
            self._secrets.add(value)
            encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
            if len(encoded) >= 4:
                self._secrets.add(encoded)

    def add_auth(self, user: str, password: str) -> None:
        self.add_secret(password)
        try:
            token = base64.b64encode(f"{user}:{password}".encode("ascii")).decode("ascii")
            self.add_secret(token)
            self.add_secret(f"Basic {token}")
        except Exception:
            pass

    def scrub(self, text: str) -> str:
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret and secret in text:
                text = text.replace(secret, "[redacted]")
        for pattern in _PATTERNS:
            text = pattern.sub("[redacted]", text)
        return text


def sanitize_text(value: str, *, max_bytes: int = _FIELD_MAX_STR, scrubber: SecretScrubber | None = None) -> str:
    if not isinstance(value, str):
        value = str(value)
    if scrubber is not None:
        value = scrubber.scrub(value)
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029):
            out.append(f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}")
        else:
            out.append(ch)
    text = "".join(out)
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        cut = encoded[:max_bytes].decode("utf-8", errors="ignore")
        text = cut + "...[truncated]"
    return text


def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iter_safe_value(value: Any, scrubber: SecretScrubber | None) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return max(-_FIELD_MAX_INT, min(_FIELD_MAX_INT, value))
    if isinstance(value, str):
        return sanitize_text(value, max_bytes=_FIELD_MAX_STR, scrubber=scrubber)
    raise ValueError("event fields must be str/int/bool/None")


class EventLogger:
    """Emit allowlisted structured events to a log writer and/or protocol stream."""

    def __init__(
        self,
        *,
        instance: str,
        writer: "BoundedLogWriter | None" = None,
        stream=None,
        scrubber: SecretScrubber | None = None,
        now_fn=_now_utc,
    ) -> None:
        self.instance = instance
        self.writer = writer
        self.stream = stream
        self.scrubber = scrubber or SecretScrubber()
        self.now_fn = now_fn

    def build(self, event: str, level: str = "info", **fields: Any) -> dict[str, Any]:
        if event not in _EVENT_FIELDS:
            raise ValueError(f"event not allowlisted: {event}")
        allowed = set(_EVENT_FIELDS[event])
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"event fields not allowlisted for {event}: {sorted(unknown)}")
        if level not in _LEVELS:
            raise ValueError("invalid event level")
        record: dict[str, Any] = {
            "schema_version": 1,
            "event_id": uuid.uuid4().hex,
            "timestamp": self.now_fn(),
            "level": level,
            "event": event,
        }
        for key in _EVENT_FIELDS[event]:
            if key in fields:
                record[key] = _iter_safe_value(fields[key], self.scrubber)
        return record

    def emit(self, event: str, level: str = "info", **fields: Any) -> dict[str, Any]:
        record = self.build(event, level=level, **fields)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if self.writer is not None:
            self.writer.write_record(record)
        if self.stream is not None:
            try:
                self.stream.write(PROTOCOL_PREFIX + line + "\n")
                self.stream.flush()
            except Exception:
                pass
        return record


def ingest_protocol_line(line: str, *, logger: EventLogger, scrubber: SecretScrubber | None = None) -> bool:
    """Validate one child protocol line; never logs raw non-protocol output."""
    if not line.startswith(PROTOCOL_PREFIX):
        return False
    raw = line[len(PROTOCOL_PREFIX):].strip()
    try:
        record = json.loads(raw)
    except Exception:
        logger.emit("child_protocol_invalid", level="warning")
        return False
    sanitized = sanitize_record(record, scrubber=scrubber or logger.scrubber)
    if sanitized is None:
        logger.emit("child_protocol_invalid", level="warning")
        return False
    logger.writer and logger.writer.write_record(sanitized)  # type: ignore[func-returns-value]
    return True


def sanitize_record(record: object, *, scrubber: SecretScrubber | None = None) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    if record.get("schema_version") != 1:
        return None
    event = record.get("event")
    if not isinstance(event, str) or event not in _EVENT_FIELDS:
        return None
    event_id = record.get("event_id")
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        return None
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str) or not _TS_RE.fullmatch(timestamp):
        return None
    level = record.get("level", "info")
    if level not in _LEVELS:
        return None
    out: dict[str, Any] = {
        "schema_version": 1,
        "event_id": event_id,
        "timestamp": timestamp,
        "level": level,
        "event": event,
    }
    allowed = set(_EVENT_FIELDS[event]) | {"instance"}
    for key, value in record.items():
        if key in _BASE_FIELDS:
            continue
        if key not in allowed:
            continue
        if value is None or isinstance(value, (bool, int)):
            out[key] = value
        elif isinstance(value, str):
            out[key] = sanitize_text(value, max_bytes=_FIELD_MAX_STR, scrubber=scrubber)
        else:
            return None
    return out


class BoundedLogWriter:
    """Thread-safe rotating JSONL writer that never raises under disk pressure."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = LOG_MAX_BYTES,
        backup_count: int = LOG_BACKUP_COUNT,
        scrubber: SecretScrubber | None = None,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.scrubber = scrubber or SecretScrubber()
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._size = 0
        self.dropped_events = 0
        self.rotations = 0
        self._ensure_open()

    def _ensure_open(self) -> bool:
        if self._fd is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            try:
                self._size = os.fstat(self._fd).st_size
            except OSError:
                self._size = 0
            return True
        except OSError:
            self._fd = None
            return False

    def _close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _rotate(self) -> None:
        self._close()
        try:
            oldest = f"{self.path}.{self.backup_count}"
            if self.backup_count == 0:
                os.unlink(self.path)
            else:
                if os.path.exists(oldest):
                    os.unlink(oldest)
                for index in range(self.backup_count - 1, 0, -1):
                    src = f"{self.path}.{index}"
                    dst = f"{self.path}.{index + 1}"
                    if os.path.exists(src):
                        os.replace(src, dst)
                if os.path.exists(self.path):
                    os.replace(self.path, f"{self.path}.1")
            self.rotations += 1
        except OSError:
            pass
        self._size = 0
        self._ensure_open()

    def write_record(self, record: dict[str, Any]) -> bool:
        """Sanitize and append one record. Returns False if dropped."""
        clean = sanitize_record(record, scrubber=self.scrubber)
        if clean is None:
            return False
        line = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        encoded = (line + "\n").encode("utf-8", errors="replace")
        if len(encoded) > LOG_LINE_MAX_BYTES:
            # Never write a truncated JSON object; drop whole oversized records.
            with self._lock:
                self.dropped_events += 1
            return False
        with self._lock:
            if not self._ensure_open():
                self.dropped_events += 1
                return False
            try:
                if self._size + len(encoded) > self.max_bytes:
                    self._rotate()
                if self._fd is None:
                    self.dropped_events += 1
                    return False
                written = os.write(self._fd, encoded)
                if written != len(encoded):
                    self.dropped_events += 1
                    return False
                self._size += written
                return True
            except OSError:
                self.dropped_events += 1
                self._close()
                return False

    def close(self) -> None:
        with self._lock:
            self._close()


def parse_since(value: str | None, *, now: datetime | None = None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise WorkerError(ErrorCode.INVALID_INPUT, "--since must be an ISO UTC timestamp or a relative duration like 5m.")
    text = value.strip()
    current = now or datetime.now(timezone.utc)
    match = re.fullmatch(r"(\d{1,6})([smhd])", text)
    if match:
        qty = int(match.group(1))
        unit = match.group(2)
        delta = {"s": timedelta(seconds=qty), "m": timedelta(minutes=qty), "h": timedelta(hours=qty), "d": timedelta(days=qty)}[unit]
        return current - delta
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise WorkerError(ErrorCode.INVALID_INPUT, "--since must be an ISO UTC timestamp or a relative duration like 5m.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_file_lines(path: Path, *, max_line_bytes: int = LOG_READ_MAX_LINE_BYTES) -> Iterator[tuple[bytes, bool]]:
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                truncated = len(raw) > max_line_bytes
                yield raw[:max_line_bytes], truncated
    except OSError:
        return


def _sanitize_log_bytes(raw: bytes, *, scrubber: SecretScrubber, truncated: bool) -> dict[str, Any] | None:
    data = raw.rstrip(b"\r\n")
    if not data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except Exception:
        return {"event": "unparsed_line", "bytes": len(data), "truncated": truncated}
    record = sanitize_record(parsed, scrubber=scrubber)
    if record is None:
        return {"event": "unparsed_line", "bytes": len(data), "truncated": truncated}
    if truncated:
        record["truncated"] = True
    return record


def _record_time(record: dict[str, Any]) -> datetime | None:
    ts = record.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def read_log_records(
    path: Path,
    *,
    max_lines: int = 50,
    since: datetime | None = None,
    backup_count: int = LOG_BACKUP_COUNT,
    scrubber: SecretScrubber | None = None,
) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        raise WorkerError(ErrorCode.LOG_UNAVAILABLE, "The selected instance log file is missing.", exit_code=1)
    scrubber = scrubber or SecretScrubber()
    files: list[Path] = []
    for index in range(backup_count, 0, -1):
        candidate = Path(f"{path}.{index}")
        if candidate.is_file():
            files.append(candidate)
    files.append(path)
    records: list[dict[str, Any]] = []
    for file_path in files:
        for raw, truncated in _read_file_lines(file_path):
            record = _sanitize_log_bytes(raw, scrubber=scrubber, truncated=truncated)
            if record is None:
                continue
            if since is not None:
                rtime = _record_time(record)
                if rtime is None or rtime < since:
                    continue
            records.append(record)
    limit = max(0, int(max_lines))
    if limit == 0:
        return []
    return records[-limit:]


def follow_log_records(
    path: Path,
    *,
    since: datetime | None = None,
    scrubber: SecretScrubber | None = None,
    sleep=time.sleep,
    poll_interval: float = 0.25,
    should_stop=None,
) -> Iterator[dict[str, Any]]:
    """Follow a rotating log, reopening on inode change/truncation.

    Long lines are bounded: an oversized line is reported once as an unparsed
    byte count and discarded through its newline, so following never sticks on
    pending bytes.
    """
    path = Path(path)
    if not path.is_file():
        raise WorkerError(ErrorCode.LOG_UNAVAILABLE, "The selected instance log file is missing.", exit_code=1)
    scrubber = scrubber or SecretScrubber()
    handle = open(path, "rb")
    try:
        inode = os.fstat(handle.fileno()).st_ino
        size = os.fstat(handle.fileno()).st_size
        handle.seek(0, os.SEEK_END)
        buffer = b""
        discarding = False

        def _acceptable(record: dict[str, Any]) -> bool:
            if since is None:
                return True
            rtime = _record_time(record)
            return rtime is not None and rtime >= since

        while True:
            if should_stop is not None and should_stop():
                return
            chunk = handle.read(65536)
            if chunk:
                buffer += chunk
                while True:
                    idx = buffer.find(b"\n")
                    if idx < 0:
                        break
                    raw, buffer = buffer[:idx], buffer[idx + 1:]
                    if discarding:
                        discarding = False
                        continue
                    if len(raw) > LOG_READ_MAX_LINE_BYTES:
                        record = {"event": "unparsed_line", "bytes": min(len(raw), LOG_READ_MAX_LINE_BYTES), "truncated": True}
                        if _acceptable(record):
                            yield record
                        continue
                    record = _sanitize_log_bytes(raw, scrubber=scrubber, truncated=False)
                    if record is None:
                        continue
                    if _acceptable(record):
                        yield record
                if len(buffer) > LOG_READ_MAX_LINE_BYTES:
                    if not discarding:
                        record = {"event": "unparsed_line", "bytes": len(buffer), "truncated": True}
                        if _acceptable(record):
                            yield record
                        discarding = True
                    buffer = b""
                continue
            if should_stop is not None and should_stop():
                return
            try:
                current_stat = os.stat(path)
            except OSError:
                sleep(poll_interval)
                continue
            if current_stat.st_ino != inode or current_stat.st_size < size:
                handle.close()
                try:
                    handle = open(path, "rb")
                except OSError:
                    break
                inode = os.fstat(handle.fileno()).st_ino
                size = os.fstat(handle.fileno()).st_size
                buffer = b""
                discarding = False
                continue
            size = current_stat.st_size
            sleep(poll_interval)
    finally:
        try:
            if handle is not None:
                handle.close()
        except Exception:
            pass


def format_log_human(record: dict[str, Any]) -> str:
    level = str(record.get("level", "info")).upper()
    ts = str(record.get("timestamp") or record.get("timestamp") or "-")
    event = str(record.get("event", "line"))
    extras = []
    for key, value in record.items():
        if key in _BASE_FIELDS:
            continue
        extras.append(f"{key}={value}")
    suffix = (" " + " ".join(extras)) if extras else ""
    return f"{ts} {level} {event}{suffix}"
