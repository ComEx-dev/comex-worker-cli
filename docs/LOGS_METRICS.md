# Logs, export and metrics (W27/W28)

## Log file and reading

logs/worker.log is UTF-8 JSON Lines of allowlisted structured events (schema_version 1, event_id, timestamp UTC, level, event, fields). Rotation is 10 MB x 5 backups (60 MB cap); writes drop and count on disk pressure and never raise or block the service. Wrapper and child share the file: the wrapper pump parses child protocol events and suppresses all other child bytes to byte counts.

worker run logs defaults to 50 records; --lines caps 0..10000; --since accepts ISO UTC or s/m/h/d relative durations; --follow reopens rotated files and exits cleanly on cancellation; --jsonl streams one parseable record per line and finishes with stream_end. Log content is treated as untrusted on read (control escaping, bounds, unparsed lines as byte counts). worker export produces a sanitized JSON diagnostic export (config summary, validation, health, service/failure state, bounded logs); no credentials, raw HTTP/SQL/SDK/task payloads. Support exports never include secrets.

## Metrics and thresholds

Per-instance local evidence lives in state/runtime/health.json (heartbeat age, poll outcome/counters, v2 handoffs, in-flight, last accepted update, failure category, SQL/end-to-end evidence). Thresholds: heartbeat warning 60 s (poll timeout), critical 120 s (2-minute queue/heartbeat warning); readiness stale after 60 s. Supervisor emits heartbeat_warning/heartbeat_critical/heartbeat_recovered transitions once per crossing; status emits alerts and clears them when a fresh snapshot returns. Queue-wide metrics (oldest waiting task age, queue depth, gateway CPU, errors) stay server-side and are not collected by the worker CLI; define them from gateway access logs/compose service comex-conductor-worker-edge and Conductor metrics.

Staging measurement gap: record idle and busy costs with one and multiple workers, set warning/escalation thresholds against actual deadlines, and verify alert recovery. Local thresholds and alert logic are covered by tests; measured staging numbers remain evidence to collect (docs/RELEASE_EVIDENCE.md).
