# Task contract (W24)

Fixed task: comex_sql_probe (Conductor task definition pinned in docs/design.md; single read-only probe). Only input is request_id; output is exactly {request_id, sql_ok: true}. Schemas are shipped as src/comex_worker_cli/schemas/probe-input.schema.json and probe-output.schema.json and encoded in probe.py.

## request_id rules

- Must be a string UUID in canonical hyphenated 8-4-4-4-12 hexadecimal form (case-insensitive on input, normalized to lowercase canonical form).
- Braced, urn:, compact or non-string forms are rejected before any SQL call with terminal failure invalid_request_id; no raw input is logged.
- The result echoes the canonical request_id and sql_ok true; any extra keys or false/missing values are rejected as unexpected_result before update.

## SQL target/connection

- init accepts --sql-connection only as a validated input format, parsed into structured fields (host, port, database) stored in config. Structured flags --sql-host/--sql-port/--sql-database are preferred.
- Built connection enforces exactly: DRIVER={ODBC Driver 18 for SQL Server}; Trusted_Connection=yes; Encrypt=yes; TrustServerCertificate=no; tcp: prefix; validated FQDN/IPv4 and port 1..65535 and database identifier. Duplicate/conflicting options, unknown keys, unsupported drivers and any embedded passwords/secrets/UIDs are refused.
- Runtime validates the connection string again before probing; SQL is fixed to SELECT CAST(1 AS int) with connect timeout 10 s and statement timeout 30 s. Rows/credentials/DSN text never enter output or sanitized logs.

## Failure classes

- Terminal (SDK NonRetryableException, no retry): invalid_request_id / invalid_request_input, driver_unavailable, tls_failure, login_denied, database_unavailable, unexpected_result.
- Retryable (SDK RuntimeError FAILED, Conductor retryCount 1/15 s): timeout, sql_error, route_unavailable; unexpected generic exceptions are sanitized to sql_error and never forward raw exception text.
- Auth/config and certificate diagnostics are reported by doctor categories (route_unavailable, tls_failure, login_denied, database_unavailable) under the real service identity.

## Idempotency and routing

The probe is read-only (no row writes); replaying an identical request_id is safe and validates the minimal result. No write task may be added without an idempotency strategy keyed by request_id. Workers for different logical SQL targets must not share a queue; the current deployment has one logical target and one task type. Duplicate local worker IDs are rejected; gateway identity/queue scope verification is staging evidence (W22).
