# Security model

## Secrets at rest and in memory

- Gateway password is encrypted by Windows DPAPI machine scope (CryptProtectData, flag 0x4 = CRYPTPROTECT_LOCAL_MACHINE, no optional entropy, description comex-worker) in windows/dpapi.py. Local administrators on that host can decrypt machine-scope DPAPI by design; per-user DPAPI would require running auth as the service account (not implemented).
- Credentials and config are versioned together: state/generations/<n>/{config.json,credentials.bin} plus an atomic state/active.json pointer. The pair is validated by hashes and worker-id match on every load; interrupted activations leave the old complete pair active. Previous complete generations are retained for rollback; worker secrets remove deletes only that instance's credential files and activates a credential-free generation.
- Passwords are read only through hidden prompt, --password-stdin (one line) or an approved private secret file reference (--password-file / --account-password-file). They never appear in argv, config, environment dumps, logs, JSON output, exports or docs. --no-input fails closed with E_NO_INPUT. --password-file on POSIX rejects group/world-readable files. Prefer gMSA accounts (ending with $), which need no password.
- Service-account password is passed to SCM only during install/rotate and never stored by the CLI; password rotation for SCM and gateway credentials are separate operations.

## Filesystem ACLs (W08)

Before contents are written, temporary/final files and directories receive restrictive ACLs. Initially only SYSTEM and Administrators have full control. Once the instance service account is known (install/rotate), the policy in ops_common.apply_acls grants:

- root/releases: service account read/execute only; Users traverse/list;
- instance inputs/code (worker.py, worker_service.py, config/credential generations/pointer, release site): service account read (code read/execute), no write;
- logs/state/runtime: service account modify only; logs and health/public status are read-only for authenticated Users for bounded diagnostics;
- other ordinary users never receive read on config or credentials.

The service account also needs read/execute on the CLI Python installation (`pythonservice.exe`, `python3XX.dll`, `pywintypes3XX.dll`, pywin32 `win32`/site-packages) and `SeServiceLogonRight` ("Log on as a service"); the CLI neither grants that right nor changes ACLs on the CLI Python installation.

All generated launch files are hashed in config; local modification is drift (E_DRIFT_DETECTED); --force backs up the modified file before replacement. Account rotation re-applies ACLs and removes old-account grants from the instance/release/root unless another instance still uses that account (shared-account trust is explicit and documented here). The supervisor launches the child with -I -u and a strict allowlisted environment (no inherited CONDUCTOR_*/COMEX_*; PATH limited to system directories; no user site/PYTHONPATH). Child output is treated as untrusted bytes.

## Logging and diagnostics (W09/W27)

- Every event goes through logging_safe.EventLogger with an explicit event allowlist and field allowlist. Unknown events/fields raise; raw SDK exception text, HTTP headers/bodies, SQL strings, task payloads and child output are never passed to the logger.
- SecretScrubber replaces known secrets (password, base64 Basic value, SQL connection) and sensitive-shaped fragments (Authorization/Basic, password/PWD/secret/token, DRIVER/SERVER strings). Text is control-escaped, UTF-8 bounded and rotation-bounded (10 MB x 5 = 60 MB max). Disk write failures drop and count events; they never raise or block the service.
- Child stdout is a protocol channel (lines prefixed @@CWC_EVENT@@ ) parsed into allowlisted records. Any non-protocol line or invalid protocol line is suppressed and only its byte count is logged as child_output_suppressed / child_protocol_invalid. The supervisor pump runs independently of stop and never blocks on disk errors.
- Windows Event Log receives only fixed sanitized messages, never raw exceptions. worker export builds a sanitized diagnostic export (config summary, health/service/failure state, validation, bounded sanitized records); credentials and raw payloads are excluded. Logs read from disk are treated as untrusted and re-sanitized; malformed lines become byte-count unparsed_line records.

## Gateway identity / VPS boundary (W22)

- Worker gateway credentials and htpasswd stay on the VPS; the CLI never edits htpasswd or registers workers. Use deploy/vps/rotate-worker.sh (htpasswd -B -C 10 -i, stdin password, chmod 0640, nginx -t and reload). Keep admin, Dagster and worker credentials separate.
- Password max is 72 ASCII bytes (bcrypt truncation boundary); non-ASCII is rejected because the runtime encodes ASCII Basic auth. Rotating/revoking one htpasswd user affects only that user on the next request; keep at least one valid worker and verify peer health in staging.
- Scope confirmation (one credential cannot claim another worker's tasks; hash-file permissions; rotation propagation to the running container) is staging evidence, tracked as a gap in docs/RELEASE_EVIDENCE.md.
