"""Stable machine-readable error contract."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    USAGE = "E_USAGE"
    INVALID_INPUT = "E_INVALID_INPUT"
    NOT_WINDOWS = "E_NOT_WINDOWS"
    UNSUPPORTED_PYTHON = "E_UNSUPPORTED_PYTHON"
    NOT_ELEVATED = "E_NOT_ELEVATED"
    NO_INPUT = "E_NO_INPUT"
    MISSING_ODBC_DRIVER = "E_MISSING_ODBC_DRIVER"
    CA_BUNDLE_MISSING = "E_CA_BUNDLE_MISSING"
    NOT_INITIALIZED = "E_NOT_INITIALIZED"
    CONFIG_INVALID = "E_CONFIG_INVALID"
    CONFIG_SCHEMA_UNSUPPORTED = "E_CONFIG_SCHEMA_UNSUPPORTED"
    DRIFT_DETECTED = "E_DRIFT_DETECTED"
    INVALID_INSTANCE_NAME = "E_INVALID_INSTANCE_NAME"
    DUPLICATE_WORKER_ID = "E_DUPLICATE_WORKER_ID"
    PREFLIGHT_FAILED = "E_PREFLIGHT_FAILED"
    NETWORK_DNS = "E_NETWORK_DNS"
    NETWORK_CONNECT = "E_NETWORK_CONNECT"
    NETWORK_PROXY = "E_NETWORK_PROXY"
    NETWORK_REDIRECT = "E_NETWORK_REDIRECT"
    NETWORK_HTML_BLOCK = "E_NETWORK_HTML_BLOCK"
    NETWORK_REALM = "E_NETWORK_REALM"
    NETWORK_TLS = "E_NETWORK_TLS"
    NETWORK_TIMEOUT = "E_NETWORK_TIMEOUT"
    NETWORK_RATE_LIMITED = "E_NETWORK_RATE_LIMITED"
    NETWORK_SERVER_ERROR = "E_NETWORK_SERVER_ERROR"
    NETWORK_BAD_ROUTE = "E_NETWORK_BAD_ROUTE"
    NETWORK_BAD_VERSION = "E_NETWORK_BAD_VERSION"
    NETWORK_UNEXPECTED = "E_NETWORK_UNEXPECTED"
    SERVICE_NOT_INSTALLED = "E_SERVICE_NOT_INSTALLED"
    SERVICE_DISABLED = "E_SERVICE_DISABLED"
    SERVICE_MISMATCH = "E_SERVICE_MISMATCH"
    SERVICE_OWNERSHIP_UNKNOWN = "E_SERVICE_OWNERSHIP_UNKNOWN"
    SERVICE_OPERATION_FAILED = "E_SERVICE_OPERATION_FAILED"
    SERVICE_TIMEOUT = "E_SERVICE_TIMEOUT"
    SERVICE_INACCESSIBLE = "E_SERVICE_INACCESSIBLE"
    SERVICE_BLOCKED = "E_SERVICE_BLOCKED"
    CREDENTIAL_ERROR = "E_CREDENTIAL_ERROR"
    SECRET_INPUT_DENIED = "E_SECRET_INPUT_DENIED"
    RUNTIME_BUILD_FAILED = "E_RUNTIME_BUILD_FAILED"
    RUNTIME_NOT_FOUND = "E_RUNTIME_NOT_FOUND"
    RUNTIME_BUSY = "E_RUNTIME_BUSY"
    READY_TIMEOUT = "E_READY_TIMEOUT"
    NOT_READY = "E_NOT_READY"
    DOCKER_CHECK_FAILED = "E_DOCKER_CHECK_FAILED"
    LOG_UNAVAILABLE = "E_LOG_UNAVAILABLE"
    DENIED = "E_DENIED"
    INTERRUPTED = "E_INTERRUPTED"
    INTERNAL = "E_INTERNAL"


@dataclass(frozen=True)
class ErrorMeta:
    exit_code: int
    owner: str
    retryable: bool
    next_step: str


_PRECONDITION = 2
_OPERATION = 1

ERROR_META: dict[ErrorCode, ErrorMeta] = {
    ErrorCode.USAGE: ErrorMeta(_PRECONDITION, "operator", False, "Fix the command syntax and retry."),
    ErrorCode.INVALID_INPUT: ErrorMeta(_PRECONDITION, "operator", False, "Supply a valid value for the named input."),
    ErrorCode.NOT_WINDOWS: ErrorMeta(_PRECONDITION, "operator", False, "Run on an approved x64 Windows host."),
    ErrorCode.UNSUPPORTED_PYTHON: ErrorMeta(_PRECONDITION, "platform", False, "Run the CLI with 64-bit CPython 3.12."),
    ErrorCode.NOT_ELEVATED: ErrorMeta(_PRECONDITION, "operator", False, "Re-run from an elevated PowerShell."),
    ErrorCode.NO_INPUT: ErrorMeta(_PRECONDITION, "operator", False, "Provide input through the approved flag or an interactive terminal."),
    ErrorCode.MISSING_ODBC_DRIVER: ErrorMeta(_PRECONDITION, "platform", False, "Install ODBC Driver 18 for SQL Server."),
    ErrorCode.CA_BUNDLE_MISSING: ErrorMeta(_PRECONDITION, "security", False, "Place the approved CA bundle at the configured path."),
    ErrorCode.NOT_INITIALIZED: ErrorMeta(_PRECONDITION, "operator", False, "Run worker init --apply for the selected instance."),
    ErrorCode.CONFIG_INVALID: ErrorMeta(_PRECONDITION, "operator", False, "Repair or reinitialize the selected instance configuration."),
    ErrorCode.CONFIG_SCHEMA_UNSUPPORTED: ErrorMeta(_PRECONDITION, "release", False, "Upgrade or downgrade the CLI to match the config schema."),
    ErrorCode.DRIFT_DETECTED: ErrorMeta(_PRECONDITION, "operator", False, "Restore the generated file or rerun init with --force --apply."),
    ErrorCode.INVALID_INSTANCE_NAME: ErrorMeta(_PRECONDITION, "operator", False, "Choose a lowercase instance name allowed by the Windows slot rules."),
    ErrorCode.DUPLICATE_WORKER_ID: ErrorMeta(_PRECONDITION, "operator", False, "Use a unique worker id for each local instance."),
    ErrorCode.PREFLIGHT_FAILED: ErrorMeta(_OPERATION, "network", True, "Check the approved network route and gateway before retrying."),
    ErrorCode.NETWORK_DNS: ErrorMeta(_OPERATION, "network", True, "Check DNS and the approved corporate route."),
    ErrorCode.NETWORK_CONNECT: ErrorMeta(_OPERATION, "network", True, "Check the approved route/proxy and retry."),
    ErrorCode.NETWORK_PROXY: ErrorMeta(_OPERATION, "network", False, "Authenticate to the approved forwarding proxy."),
    ErrorCode.NETWORK_REDIRECT: ErrorMeta(_OPERATION, "network", False, "Blocked redirect; confirm the approved endpoint and proxy policy."),
    ErrorCode.NETWORK_HTML_BLOCK: ErrorMeta(_OPERATION, "network", False, "A browser/HTML interception page was returned; use the approved gateway route."),
    ErrorCode.NETWORK_REALM: ErrorMeta(_OPERATION, "network", False, "The gateway realm does not match the approved worker gateway."),
    ErrorCode.NETWORK_TLS: ErrorMeta(_OPERATION, "security", False, "Fix the approved CA bundle; never disable verification."),
    ErrorCode.NETWORK_TIMEOUT: ErrorMeta(_OPERATION, "network", True, "Check connectivity and retry; each check uses one bounded attempt."),
    ErrorCode.NETWORK_RATE_LIMITED: ErrorMeta(_OPERATION, "network", True, "Wait for the gateway rate limit window before retrying."),
    ErrorCode.NETWORK_SERVER_ERROR: ErrorMeta(_OPERATION, "gateway", True, "Retry after the gateway/server error clears; no replay is performed automatically."),
    ErrorCode.NETWORK_BAD_ROUTE: ErrorMeta(_OPERATION, "gateway", False, "Check the fixed gateway route and method."),
    ErrorCode.NETWORK_BAD_VERSION: ErrorMeta(_OPERATION, "network", False, "The gateway must speak HTTP/1.1; check proxy/endpoint policy."),
    ErrorCode.NETWORK_UNEXPECTED: ErrorMeta(_OPERATION, "network", True, "Inspect the classified gateway/network condition before retrying."),
    ErrorCode.SERVICE_NOT_INSTALLED: ErrorMeta(_PRECONDITION, "operator", False, "Run worker run install --apply for the selected instance."),
    ErrorCode.SERVICE_DISABLED: ErrorMeta(_PRECONDITION, "operator", False, "Run worker run enable --apply before starting."),
    ErrorCode.SERVICE_MISMATCH: ErrorMeta(_OPERATION, "operator", False, "Uninstall and reinstall the mismatched service."),
    ErrorCode.SERVICE_OWNERSHIP_UNKNOWN: ErrorMeta(_OPERATION, "operator", False, "Repair ownership with the documented procedure before mutating."),
    ErrorCode.SERVICE_OPERATION_FAILED: ErrorMeta(_OPERATION, "windows", True, "Inspect service state and logs, then retry once."),
    ErrorCode.SERVICE_TIMEOUT: ErrorMeta(_OPERATION, "windows", True, "Inspect service state/logs; no retry loop is performed."),
    ErrorCode.SERVICE_INACCESSIBLE: ErrorMeta(_OPERATION, "operator", False, "Run from an authorized operator context or repair SCM access."),
    ErrorCode.SERVICE_BLOCKED: ErrorMeta(_OPERATION, "operator", False, "Fix the repeated failure and reset the failure block."),
    ErrorCode.CREDENTIAL_ERROR: ErrorMeta(_OPERATION, "security", False, "Re-run worker auth --apply on the approved host."),
    ErrorCode.SECRET_INPUT_DENIED: ErrorMeta(_PRECONDITION, "security", False, "Use an approved secret source; never pass plaintext in argv."),
    ErrorCode.RUNTIME_BUILD_FAILED: ErrorMeta(_OPERATION, "release", True, "Check the approved wheelhouse and locked hashes, then retry."),
    ErrorCode.RUNTIME_NOT_FOUND: ErrorMeta(_PRECONDITION, "operator", False, "Install or select an available runtime release."),
    ErrorCode.RUNTIME_BUSY: ErrorMeta(_OPERATION, "operator", True, "Wait for the other mutation to finish, then retry."),
    ErrorCode.READY_TIMEOUT: ErrorMeta(_OPERATION, "operations", True, "Inspect readiness evidence and logs; do not assume SQL success."),
    ErrorCode.NOT_READY: ErrorMeta(_OPERATION, "operations", True, "Inspect the failing readiness checks and logs."),
    ErrorCode.DOCKER_CHECK_FAILED: ErrorMeta(_OPERATION, "operator", False, "Fix or ignore Docker; the worker does not require Docker."),
    ErrorCode.LOG_UNAVAILABLE: ErrorMeta(_OPERATION, "operator", True, "Confirm the selected instance has produced logs under its logs directory."),
    ErrorCode.DENIED: ErrorMeta(_OPERATION, "security", False, "Use an authorized operator context."),
    ErrorCode.INTERRUPTED: ErrorMeta(_OPERATION, "operator", True, "The operation was cancelled; inspect actual state before retrying."),
    ErrorCode.INTERNAL: ErrorMeta(_OPERATION, "operator", False, "Inspect sanitized diagnostics and report the event id."),
}


class WorkerError(Exception):
    """A sanitized failure carrying a stable code and retry guidance."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        exit_code: int | None = None,
        owner: str | None = None,
        retryable: bool | None = None,
        next_step: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        meta = ERROR_META[code]
        self.code = code
        self.message = message
        self.exit_code = meta.exit_code if exit_code is None else exit_code
        self.owner = meta.owner if owner is None else owner
        self.retryable = meta.retryable if retryable is None else retryable
        self.next_step = meta.next_step if next_step is None else next_step
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "owner": self.owner,
            "retryable": self.retryable,
            "next_step": self.next_step,
            "details": self.details,
        }
