"""comex_sql_probe input/result contract and SQL adapter."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from .sql import parse_sql_connection

PROBE_INPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "comex_sql_probe input",
    "type": "object",
    "additionalProperties": False,
    "required": ["request_id"],
    "properties": {
        "request_id": {
            "type": "string",
            "pattern": "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
            "maxLength": 36,
        }
    },
}
PROBE_OUTPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "comex_sql_probe result",
    "type": "object",
    "additionalProperties": False,
    "required": ["request_id", "sql_ok"],
    "properties": {
        "request_id": {"type": "string", "format": "uuid"},
        "sql_ok": {"type": "boolean", "const": True},
    },
}
PROBE_SQL = "SELECT CAST(1 AS int)"

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# Stable categories (never raw driver text).
SQL_CATEGORIES = (
    "driver_unavailable",
    "route_unavailable",
    "tls_failure",
    "login_denied",
    "database_unavailable",
    "timeout",
    "unexpected_result",
    "sql_error",
)
_TERMINAL_CATEGORIES = {
    "driver_unavailable",
    "tls_failure",
    "login_denied",
    "database_unavailable",
    "unexpected_result",
}


class ProbeInputError(ValueError):
    """Malformed task input; no SQL call may be attempted."""


class SqlProbeError(RuntimeError):
    def __init__(self, category: str, *, terminal: bool) -> None:
        if category not in SQL_CATEGORIES:
            category = "sql_error"
        super().__init__(category)
        self.category = category
        self.terminal = bool(terminal)


class ProbeFailure(RuntimeError):
    def __init__(self, category: str, *, terminal: bool) -> None:
        super().__init__(category)
        self.category = category
        self.terminal = bool(terminal)


def canonical_request_id(value: object) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ProbeInputError("invalid_request_id")
    return str(UUID(value))


def validate_probe_input(data: object) -> str:
    if not isinstance(data, dict) or set(data) != {"request_id"}:
        raise ProbeInputError("invalid_request_input")
    return canonical_request_id(data["request_id"])


def validate_probe_result(result: object, request_id: str) -> dict[str, Any]:
    if not isinstance(result, dict) or set(result) != {"request_id", "sql_ok"}:
        raise ProbeFailure("unexpected_result", terminal=True)
    if result.get("request_id") != request_id or result.get("sql_ok") is not True:
        raise ProbeFailure("unexpected_result", terminal=True)
    return {"request_id": request_id, "sql_ok": True}


class SqlAdapter(Protocol):
    def run_probe(self, connection_string: str) -> None: ...


def classify_pyodbc_error(error: BaseException) -> SqlProbeError:
    args = getattr(error, "args", ()) or ()
    first = str(args[0]).upper() if args else ""
    text = " ".join(str(a) for a in args).lower()
    if first.startswith("28") or first.startswith("42S"):
        return SqlProbeError("login_denied", terminal=True)
    if first in {"IM002", "IM003", "IM004"} or "data source name not found" in text:
        return SqlProbeError("driver_unavailable", terminal=True)
    if any(word in text for word in ("certificate", "ssl", "tls", "hostname")):
        return SqlProbeError("tls_failure", terminal=True)
    if first.startswith("080") or "server was not found" in text or "network-related" in text:
        return SqlProbeError("route_unavailable", terminal=False)
    if first.startswith("HYT"):
        return SqlProbeError("timeout", terminal=False)
    if "database" in text and ("not found" in text or "does not exist" in text or "cannot open" in text):
        return SqlProbeError("database_unavailable", terminal=True)
    return SqlProbeError("sql_error", terminal=False)


class PyodbcSqlAdapter:
    """Real ODBC 18 probe adapter; pyodbc is imported only when called."""

    def run_probe(self, connection_string: str) -> None:
        try:
            import pyodbc  # type: ignore
        except Exception:
            raise SqlProbeError("driver_unavailable", terminal=True) from None
        conn = None
        cursor = None
        try:
            try:
                conn = pyodbc.connect(connection_string, timeout=10, autocommit=True)
            except Exception as exc:  # pyodbc.Error without importing pyodbc at module import
                raise classify_pyodbc_error(exc) from None
            try:
                conn.timeout = 30
                cursor = conn.cursor()
                row = cursor.execute(PROBE_SQL).fetchone()
                value = row[0] if row is not None else None
            except Exception as exc:
                raise classify_pyodbc_error(exc) from None
            if value != 1:
                raise SqlProbeError("unexpected_result", terminal=True)
        finally:
            for obj in (cursor, conn):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass


def execute_probe(request_id: object, adapter: SqlAdapter, connection_string: str) -> dict[str, Any]:
    canonical = validate_probe_input({"request_id": request_id} if isinstance(request_id, str) else request_id)
    # Validate the connection string before any SQL call.
    parse_sql_connection(connection_string)
    try:
        adapter.run_probe(connection_string)
    except SqlProbeError as exc:
        raise ProbeFailure(exc.category, terminal=exc.terminal) from None
    result = {"request_id": canonical, "sql_ok": True}
    return validate_probe_result(result, canonical)


def make_probe_callable(adapter: SqlAdapter, connection_string: str, on_result=None):
    """Return a callable accepting request_id for the SDK Worker."""

    def probe(request_id: str) -> dict[str, Any]:
        try:
            result = execute_probe(request_id, adapter, connection_string)
        except ProbeInputError as exc:
            category = str(exc) if str(exc) in {"invalid_request_id", "invalid_request_input"} else "invalid_input"
            if on_result is not None:
                on_result(category, False)
            raise ProbeFailure(category, terminal=True) from None
        except ProbeFailure as exc:
            if on_result is not None:
                on_result(exc.category, False)
            raise
        if on_result is not None:
            on_result("ok", True)
        return result

    return probe
