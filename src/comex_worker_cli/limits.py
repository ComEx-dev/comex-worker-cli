"""Pinned limits and defaults from the accepted design record."""

from __future__ import annotations

import sys
from pathlib import Path

CLI_VERSION = "0.1.0"
RESULT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSION = 1
PAIR_SCHEMA_VERSION = 1
HEALTH_SCHEMA_VERSION = 1
COMMAND_SCHEMA_VERSION = 1

FIXED_SERVER_URL = "https://worker.hecvncomex.com/api"
FIXED_HOST = "worker.hecvncomex.com"
FIXED_TASK_TYPE = "comex_sql_probe"
FIXED_GATEWAY_REALM = "ComEx worker"
FIXED_SQL_DRIVER = "ODBC Driver 18 for SQL Server"

def default_root() -> str:
    if sys.platform == "win32":
        return r"C:\ComEx\ConductorWorker"
    return str(Path.home() / ".comex" / "ConductorWorker")

def default_ca_bundle() -> str:
    if sys.platform == "win32":
        return r"C:\ComEx\trust\approved-ca-bundle.pem"
    return str(Path.home() / ".comex" / "trust" / "approved-ca-bundle.pem")

DEFAULT_ROOT = default_root()
DEFAULT_CA_BUNDLE = default_ca_bundle()
DEFAULT_INSTANCE = "default"
SERVICE_PREFIX = "ComexConductorWorker"
DEFAULT_SERVICE_NAME = "ComexConductorWorker"
DEFAULT_DISPLAY_NAME = "ComEx Conductor OSS Worker"
DEFAULT_DESCRIPTION = "Runs the ComEx Conductor OSS Python worker."

WORKER_ID_RE = r"^[a-z0-9][a-z0-9._-]{1,31}$"
INSTANCE_NAME_RE = WORKER_ID_RE

PASSWORD_MAX_BYTES = 72  # gateway htpasswd uses bcrypt; bcrypt truncates at 72 bytes
WORKER_ID_MAX_LEN = 32

NETWORK_TIMEOUT_SECONDS = 15.0
SERVICE_WAIT_SECONDS = 30.0
STOP_GRACE_SECONDS = 25.0
DOCKER_PROBE_TIMEOUT_SECONDS = 10.0
CLI_LOCK_TIMEOUT_SECONDS = 30.0

LOG_MAX_BYTES = 10_000_000
LOG_BACKUP_COUNT = 5
LOG_LINE_MAX_BYTES = 4096
LOG_READ_MAX_LINE_BYTES = 16_384

# Health thresholds are compared with the pinned Conductor task definition:
# poll timeout 60 s, task timeout 90 s, response timeout 75 s, retry delay 15 s,
# workflow deadline 300 s.
HEARTBEAT_WARNING_SECONDS = 60.0
HEARTBEAT_CRITICAL_SECONDS = 120.0
READINESS_MAX_SNAPSHOT_AGE_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 5.0
POLL_TIMEOUT_SECONDS = 60.0
RESPONSE_TIMEOUT_SECONDS = 75.0
TASK_TIMEOUT_SECONDS = 90.0
RETRY_DELAY_SECONDS = 15.0
WORKFLOW_DEADLINE_SECONDS = 300.0
RECOVERY_ACTIONS = (("restart", 5), ("restart", 15), ("restart", 60), ("none", 0))
RECOVERY_RESET_SECONDS = 86400
FAILURE_BLOCK_AFTER = 3
FAILURE_WINDOW_SECONDS = 600.0
FAILURE_HEALTHY_RESET_SECONDS = 60.0

PRODUCTION_ALLOWLIST = (
    FIXED_SERVER_URL,
    FIXED_TASK_TYPE,
    FIXED_SQL_DRIVER,
    FIXED_GATEWAY_REALM,
)

EXIT_OK = 0
EXIT_OPERATION = 1
EXIT_PRECONDITION = 2
