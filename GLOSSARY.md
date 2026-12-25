# Glossary

- **Instance / slot**: one local worker installation under a canonical root. Omitted `--instance` selects the default slot at the root; named slots live at `instances/<name>` and use service name `ComexConductorWorker-<name>`.
- **Worker id**: gateway Basic-auth username and Conductor `worker_id`. It is not a Windows slot name; both use `^[a-z0-9][a-z0-9._-]{1,31}$`.
- **Logical target**: one worker queue's SQL Server boundary: a gateway deployment, one task type and one SQL Server host/database; one queue serves one logical target, and a second target needs its own approved task type/route/queue.
- **Generation**: one complete protected config+credential pair or runtime release. Active pairs activate by an atomic pointer; previous complete generations are retained for rollback.
- **Runtime release**: immutable directory under `releases/<id>` containing a verified venv, hashed package site and manifest shared by matching installations.
- **Plan**: side-effect-free description of a mutation, produced by `worker plan <mutation>` or by omitting `--apply`. Apply executes with privileges.
- **Readiness**: service running AND fresh child snapshot AND polling evidence. SQL and end-to-end evidence remain `unknown` unless a correlated task update proves them.
- **Evidence label**: `measured`, `stale` or `unavailable`; every doctor/validation check carries one plus owner, cause and retryability.
- **Strict vs desired inventory policy**: strict requires all observed reserved-prefix services running; desired requires enabled services running and intentionally disabled services stopped, with no missing/unmanaged/foreign/unknown slots.
- **Reported error vs crash vs clean stop**: wrapper-reported failures carry a known exit code (recovery actions enabled for non-crash failures); crashes are unexpected child exits; clean stops follow an operator stop request.
- **Sanitized event**: allowlisted structured record; raw SDK exceptions, HTTP headers/bodies, SQL strings, task payloads, child output and secrets are suppressed or scrubbed.
