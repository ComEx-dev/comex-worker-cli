"""Validated SQL Server target and ODBC connection string."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

from .errors import ErrorCode, WorkerError
from .limits import FIXED_SQL_DRIVER

_KEYS = ("DRIVER", "SERVER", "DATABASE", "TRUSTED_CONNECTION", "ENCRYPT", "TRUSTSERVERCERTIFICATE")
_SECRET_HINTS = ("pwd", "password", "uid", "user id", "secret", "token", "key")
_HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_DB_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.$-]{0,127}$")


@dataclass(frozen=True)
class SqlTarget:
    host: str
    port: int = 1433
    database: str = ""

    def connection_string(self) -> str:
        return build_sql_connection(self)


def _invalid(message: str) -> WorkerError:
    return WorkerError(ErrorCode.INVALID_INPUT, message)


def validate_host(host: str) -> str:
    if not isinstance(host, str):
        raise _invalid("SQL host must be a string.")
    host = host.strip()
    if not host or len(host) > 253 or any(c in host for c in " ;,={}\"'\t\r\n"):
        raise _invalid("SQL host contains unsupported characters.")
    try:
        ipaddress.IPv4Address(host)
        return host
    except ValueError:
        pass
    if "." not in host:
        raise _invalid("SQL host must be a fully qualified domain name or IPv4 address.")
    labels = host.split(".")
    if any(not _HOST_LABEL.fullmatch(label) for label in labels):
        raise _invalid("SQL host is not a valid FQDN.")
    return host


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise _invalid("SQL port must be an integer in 1..65535.")
    return port


def validate_database(database: str) -> str:
    if not isinstance(database, str) or not _DB_RE.fullmatch(database):
        raise _invalid("SQL database name contains unsupported characters.")
    return database


def validate_sql_target(target: SqlTarget) -> SqlTarget:
    return SqlTarget(validate_host(target.host), validate_port(target.port), validate_database(target.database))


def build_sql_connection(target: SqlTarget) -> str:
    target = validate_sql_target(target)
    return (
        f"DRIVER={{{FIXED_SQL_DRIVER}}};"
        f"SERVER=tcp:{target.host},{target.port};"
        f"DATABASE={target.database};"
        "Trusted_Connection=yes;"
        "Encrypt=yes;"
        "TrustServerCertificate=no;"
    )


def parse_sql_connection(value: str) -> SqlTarget:
    if not isinstance(value, str) or not value.strip():
        raise _invalid("SQL connection string is empty.")
    raw = value.strip()
    if any(hint in raw.lower() for hint in _SECRET_HINTS):
        raise _invalid("SQL connection strings with credentials or secrets are refused; use integrated authentication.")
    parts = [p for p in raw.split(";") if p.strip() != ""]
    if not parts:
        raise _invalid("SQL connection string is empty.")
    parsed: dict[str, str] = {}
    for part in parts:
        if "=" not in part:
            raise _invalid("SQL connection option is malformed.")
        key, val = part.split("=", 1)
        key_u = key.strip().upper()
        if key_u not in _KEYS:
            raise _invalid("SQL connection contains an unsupported option.")
        if key_u in parsed:
            raise _invalid("SQL connection contains a duplicate option.")
        val = val.strip()
        if val.startswith("{") and val.endswith("}"):
            val = val[1:-1]
        parsed[key_u] = val
    if set(parsed) != set(_KEYS):
        raise _invalid("SQL connection must define exactly the approved ODBC 18 options.")
    if parsed["DRIVER"] != FIXED_SQL_DRIVER:
        raise _invalid("SQL connection must use ODBC Driver 18 for SQL Server.")
    if parsed["TRUSTED_CONNECTION"].lower() != "yes":
        raise _invalid("SQL connection must use Trusted_Connection=yes.")
    if parsed["ENCRYPT"].lower() != "yes":
        raise _invalid("SQL connection must use Encrypt=yes.")
    if parsed["TRUSTSERVERCERTIFICATE"].lower() != "no":
        raise _invalid("SQL connection must use TrustServerCertificate=no.")
    server = parsed["SERVER"]
    if not server.lower().startswith("tcp:"):
        raise _invalid("SQL server must use the tcp: prefix.")
    endpoint = server[4:]
    if "," in endpoint:
        host, port_text = endpoint.rsplit(",", 1)
        if not port_text.isdigit():
            raise _invalid("SQL port is not numeric.")
        port = int(port_text)
    else:
        host, port = endpoint, 1433
    return SqlTarget(validate_host(host), validate_port(port), validate_database(parsed["DATABASE"]))


def parse_sql_target_json(value: object) -> SqlTarget:
    if not isinstance(value, dict) or set(value) != {"host", "port", "database"}:
        raise WorkerError(ErrorCode.CONFIG_INVALID, "SQL configuration must contain host, port and database only.")
    if not isinstance(value["port"], int) or isinstance(value["port"], bool):
        raise WorkerError(ErrorCode.CONFIG_INVALID, "SQL port must be an integer.")
    return validate_sql_target(SqlTarget(value["host"], value["port"], value["database"]))


def sql_target_to_json(target: SqlTarget) -> dict[str, object]:
    target = validate_sql_target(target)
    return {"host": target.host, "port": target.port, "database": target.database}
