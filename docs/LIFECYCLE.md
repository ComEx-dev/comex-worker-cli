# Lifecycle, health and inventory

## Service state model and ownership

This file is the canonical lifecycle contract; docs/design.md §§5.4–6.5 and the original worker-cli.md wording defer to it.

The install_id marker in the service description is the ownership anchor. Missing/mismatched install_id or a foreign reserved-prefix service is E_SERVICE_OWNERSHIP_UNKNOWN for every mutation (refused even with --force); --force only backs up and replaces locally drifted generated files and never takes ownership. An owned registration (matching install_id) with a different image path, PythonClass, account or SID is E_SERVICE_MISMATCH naming the mismatch for run/install/start/stop/restart/disable/enable; uninstall still removes an owned registration as the repair first step, and rotate-account reconciles account drift. Foreign reserved-prefix services are listed separately in inventory and never mutated. Unknown-ownership repair: inspect with worker run status --all / sc, verify the registration manually, record evidence, then use the manual sc delete/reinstall procedure. The CLI never adopts an unowned service or claims a service from another root.

State transitions (commands are idempotent; already-in-target is no_change):

| Observed state / command | install | start | stop | restart | disable | enable | uninstall | rotate-account |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| absent | create auto/recovery 5-15-60s (requires account+password) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | no-op 0 | E_SERVICE_NOT_INSTALLED (2) |
| installed stopped auto | no-op | start, wait <=30 s | no-op (auto remains) | start | set disabled | no-op | remove registration, keep files | change/rotate account |
| installed running auto | no-op | no-op | stop, wait <=30 s | stop then start | stop then set disabled | no-op | stop then remove | SCM change (restart required) |
| installed stopped disabled | no-op | E_SERVICE_DISABLED (2) | no-op | refused disabled | no-op | set auto (not started) | remove registration | rotate account |
| installed running disabled | no-op | refused disabled | stop (disabled remains) | refused disabled | stop then no-op start type | set auto (still running) | stop then remove | rotate account |
| partial/owned interrupted | repair recovery hash-checked install, ACLs | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | E_SERVICE_NOT_INSTALLED (2) | remove if registration exists | E_SERVICE_NOT_INSTALLED (2) |
| pending start/stop | wait/read-back; timeout exits 1, no loop/duplicate start | wait/read-back | wait/read-back | wait/read-back | stop timeout leaves start type unchanged | wait/read-back | stop timeout aborts | wait/read-back |
| foreign prefix / unknown ownership | refused E_SERVICE_OWNERSHIP_UNKNOWN | refused | refused | refused | refused | refused | refused | refused |
| SCM inaccessible | E_SERVICE_INACCESSIBLE | same | same | same | same | same | same | same |

Ordinary stop leaves start type automatic (returns at reboot) and does not cancel an already queued SCM recovery restart, so stop alone may leave a restart pending; use disable for a durable off switch. disable stops then sets only that service's start type to disabled; if stop times out it exits 1 and leaves start type unchanged, reporting actual final state. enable restores automatic only and never starts. uninstall removes only SCM registration; files/config/credentials remain. A partial/interrupted install is reconciled forward by rerunning worker run/run install: SCM read-back repairs the recovery policy and rewrites the config generation and ACLs, not rolled back; other lifecycle commands on the incomplete install fail E_SERVICE_NOT_INSTALLED (2) until that repair runs. Queued SCM recovery is handled by SCM failure actions with ActionsOnNonCrashFailures and wrapper failure classes (clean_stop, crash, reported_error); repeated reported failures (3 in 10 min) set a durable block and stop restart loops until run reset-failures --apply or operator repair. No orphan process survives stop/timeout thanks to the Windows Job Object (KILL_ON_JOB_CLOSE); graceful stop signals the child first, waits up to the grace deadline, then terminates the job tree. New polls stop when shutdown is requested; an in-flight v2 handoff during shutdown is abandoned (logged) and left to server response timeout/retry without duplicate effects.

## Service account and host prerequisites

- The dedicated account needs `SeServiceLogonRight` ("Log on as a service") before `worker run start --apply`. Install registers the account but SCM returns 1069 at start when the right is missing; the CLI reports E_SERVICE_OPERATION_FAILED naming 1069 and the right to grant. 1057 means the account name or password is invalid; 1058 means the service is disabled.
- The service host is pywin32 `pythonservice.exe` from the CLI Python install (`sys.exec_prefix`; a venv CLI stages `pythonservice.exe`, its pywintypes DLL and the Python runtime DLLs into `<venv>\Scripts`). The service account needs read/execute on that CLI Python install and the release site/instance tree.
- Recovery is restart 5 s, 15 s, 60 s, then no action, reset after 1 day, with failure actions on non-crash errors (`failureflag 1`). SCM failure actions apply to crashes and nonzero STOPPED reports (reported_error); a clean stop reports STOPPED with exit code 0 and triggers no recovery.

## Readiness and health evidence (W06/W28)

The child runtime atomically writes state/runtime/health.json: boot ID, PID, worker ID, config revision, pair generation, credential generation, started/heartbeat UTC, state, poll outcome/counters, poll GETs, v2 handoffs, in-flight count, last accepted update, SQL evidence, end-to-end evidence and failure category. V2 handoffs reuse the update response and are counted without another GET.

Readiness (worker run status --wait-ready --timeout N) requires: service state RUNNING, snapshot fresh (age <=60 s), child healthy (running, no failure category/block), polling outcome ok (empty poll is valid), and active inputs matching the snapshot (worker ID/config revision/pair generation; otherwise pending_restart). A fresh valid empty poll passes polling readiness with sql_ok: unknown and end_to_end: unknown; only an accepted update whose output has sql_ok: true yields true for SQL/end-to-end. A 401/auth loop, crashed child, stale snapshot, failure block or timeout fails readiness. Status exit is 0 only when running; waits return E_READY_TIMEOUT with the failing checks/details.

Thresholds (against pinned task definitions: poll interval 5 s, poll timeout 60 s, task timeout 90 s, response timeout 75 s, retry 15 s, workflow 300 s): heartbeat warning 60 s, critical 120 s; readiness max snapshot age 60 s. Supervisor emits heartbeat warning/critical/recovered events once per crossing. Queue-age metrics stay server-side; see docs/LOGS_METRICS.md.

## Inventory policies (W18)

worker run status --all [--policy strict|desired] enumerates only ComexConductorWorker* services and root/instances configs; it never requires elevation and makes no network calls. Output separates observed managed services, foreign (invalid suffix/foreign install ID), unmanaged (valid suffix without expected config), unknown (inaccessible), missing expected slots, expected vs observed counts, state counts, start-type counts and visibility (SCM availability/complete flag). Health is reported separately as unevaluated/unknown: inventory never certifies credentials/polling/SQL health.

- strict (default, compatibility): at least one observed service, SCM available/access complete, and every observed service RUNNING.
- desired: complete visibility, no foreign/unmanaged/unknown/foreign-install/missing slots, expected instance metadata matches (image/class/account), enabled (auto) services RUNNING and intentionally disabled (disabled) services STOPPED; unsupported start types/mismatches fail.
- Empty/incomplete/inaccessible visibility always fails both policies. Both policies are returned in JSON; policy_ok reflects the selected one; exit 0 only when it passes.

## Logs (W27)

worker run logs [--lines N] [--since ISO|5m] [--follow] [--jsonl] reads logs/worker.log plus rotated backups (max 10 MB x 5 = 60 MB), filters UTC timestamps, re-sanitizes content, bounds lines, and reopens on rotation for follow. Missing log is E_LOG_UNAVAILABLE exit 1. Human output is UTC LEVEL event key=value; JSON envelope returns records; --follow --jsonl streams one parseable record per line and ends with stream_end on cancellation (exit 0). worker export produces the sanitized diagnostic export. Retention/disk-pressure behavior: writes are dropped and counted, never raising or blocking the service.
