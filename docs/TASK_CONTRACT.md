# Task contract (W24)

Fixed task: comex_sql_probe (Conductor task definition pinned in docs/design.md; single read-only probe). Input is exactly {"request_id": "<canonical hyphenated UUID>"}; output is exactly {request_id, sql_ok: true}. Schemas are shipped as src/comex_worker_cli/schemas/probe-input.schema.json and probe-output.schema.json and encoded in probe.py. The gateway request body limit is 128 KiB; no other task input is read.

## request_id rules

- Must be a string UUID in canonical hyphenated 8-4-4-4-12 hexadecimal form (case-insensitive on input, normalized to lowercase canonical form).
- Braced, urn:, compact or non-string forms are rejected before any SQL call with terminal failure invalid_request_id; missing or unknown input keys are rejected before any SQL call with terminal failure invalid_request_input; no raw input is logged.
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

The probe is read-only (no row writes); replaying an identical request_id is safe and validates the minimal result. A write task may not be added until its contract defines request_id-keyed idempotency, including duplicate-result semantics, retention and failure atomicity.

Queue scope (W24): one logical target is one worker gateway deployment, task type comex_sql_probe and one SQL Server host/database; one queue serves exactly one logical target, and every worker approved for that queue must target it. A second SQL target requires its own approved Conductor task type/route/queue; incompatible targets must never share a queue. The CLI pins one SQL target and the fixed task type and does not multiplex or route; queue membership and routing are gateway/Conductor-owned. The current deployment has one logical target and one task type. Duplicate local worker IDs are rejected; queue-scope peer-isolation verification is staging evidence tracked under W22/W23.

## Deadline and duplicate handling (W03)

- Task attempt timeout 90 s, response timeout 75 s, retryCount 1 with 15 s fixed delay (worst-case task activity 195 s), workflow hard stop 300 s; worker SQL connect 10 s and statement 30 s.
- A lost poll response or lost update acknowledgement is not replayed. A server retry may execute the read-only probe again with the same request_id; late/duplicate update-v2 for the same task cannot corrupt the result (agreed 2026-12-25, issue #13). Staging fault-injection timing is tracked under W21/W23.
