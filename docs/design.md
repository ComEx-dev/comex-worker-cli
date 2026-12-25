# comex-worker-cli — design

**Status:** implemented baseline (2026-12-24); this design record remains the architecture source, with implementation decisions and deviations recorded in section 8. Site-dependent acceptance evidence (Windows host, Zscaler, SQL Server, staging gateway/VPS) remains open and is listed in docs/RELEASE_EVIDENCE.md.

## 1. Purpose, scope and evidence

`comex-worker-cli` is the proposed pip-installable CLI (`worker`) for managing the ComEx Conductor OSS Python worker on an approved corporate Windows machine. It covers installation, worker-gateway credential storage, Windows service lifecycle and read-only Docker diagnostics.

**In scope:** the local operator lifecycle of one or more workers on one Windows host, plus the interfaces needed to understand it.

**Out of scope:** Conductor server behavior, Nginx gateway rules, task and workflow definitions, the SQL probe logic, Dagster integration, and any server-side registration feature.

### Evidence status

- **(V)** verified in the inspected repository files (code, checked-in configuration, or recorded deployment evidence).
- **(V-d)** dependency behavior recorded as verified in the existing design source against the pinned package; not re-run here.
- **(A#)** design assumption, listed in §7.

### Sources inspected on 2026-12-24

| Source | Role |
|---|---|
| [stacks/conductor/worker.py](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/worker.py) | Actual worker process behavior (V) |
| [stacks/conductor/edge.conf](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/edge.conf) | Actual worker-gateway routes, auth and limits (V) |
| [stacks/conductor/taskdefs.json](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/taskdefs.json) | Task timeouts, retry and concurrency values (V) |
| [stacks/conductor/workflow.json](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/workflow.json) | Workflow task, outputs, failure workflow and five-minute deadline (V) |
| [conductor-deployment.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-deployment.md), [conductor-worker-connectivity.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-worker-connectivity.md), [conductor-confirm-workers.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-confirm-workers.md) | Deployment record, worker path, verification and retirement procedure (V) |
| Working-tree `docs/design/worker-cli.md` in `comex-infrastructure` | Existing design proposal: CLI surface, generated artifacts, assumptions A1–A23 (design source) |

### Implementation gap

No `comex-worker-cli` implementation repository, package source or CLI entry point was found in the inspected workspace, checked GitHub repositories or reachable hosts. Everything in this document describing the CLI (`worker`), its files, options, service wrapper or exit behavior is therefore a **design proposal (A#)**. The behavior of `worker.py`, the gateway, and the task/workflow definitions is verified from the checked-in files as marked.

## 2. Architecture

### 2.1 System context

```text
Corporate Windows host (approved, elevated operator)
  operator --> worker CLI --> config, credentials, Python venv, generated files
                  |
                  v
             Windows SCM --> worker_service.py --> worker.py (wrapped, unchanged)
                                                       |
                                      ODBC Driver 18   v
                                                    SQL Server (read-only probe)
                                                       |
                                                       | outbound HTTPS/1.1
                                                       v
                                           worker.hecvncomex.com
                                           Nginx worker-edge (Basic auth)
                                                       |
                                                       v
                                           Conductor OSS engine --> PostgreSQL

VPS operator --> worker.htpasswd (Nginx credential)        Admin listener --> Conductor metadata/UI
Dagster run --> control gateway (8083) --> Conductor workflow start/status
```

The CLI runs locally on Windows. The worker process makes only outbound connections to the approved SQL Server and to the fixed worker endpoint. The worker gateway is the only inbound path to Conductor for workers; no corporate inbound port or Zscaler policy change is part of this design (V existing deployment record).

### 2.2 Boundaries and invariants

- **Worker endpoint is fixed.** `worker.py` refuses any `CONDUCTOR_SERVER_URL` other than `https://worker.hecvncomex.com/api` and requires `CONDUCTOR_HTTP2_ENABLED=false` (V).
- **One task type.** The worker claims `comex_sql_probe`, executes a read-only `SELECT CAST(1 AS int)`, and returns `{request_id, sql_ok: true}` (V). Task definitions, workflows and task logic are not changed by the CLI.
- **No worker registration API is exposed.** The worker gateway allows only the batch poll, update-v2 and fallback update routes; every other path is 404 and wrong methods on allowed paths are 405 (V). The VPS operator adds/removes worker identities in `/etc/comex-conductor/worker.htpasswd`; the CLI cannot do this (V).
- **Worker id is the gateway identity.** It is the Basic-auth user and the SDK `worker_id` passed to Conductor; no separate registration call exists (V existing design record; no route in `edge.conf`).
- **A running service is not proof of working credentials.** It only shows the wrapper is up. Authenticated polls, completion records and gateway logs determine whether a worker is actually working (V design warning; deployment monitoring guidance).
- **Scaling is local process management.** All workers claim the same task type; adding workers or hosts adds redundancy, not per-worker task routing. `comex_sql_probe` has `concurrentExecLimit: 1` (V `taskdefs.json`).
- **CLI scope is local.** The CLI writes only local files, local SCM service registrations and local ACLs; it does not call Conductor to register, list or unregister workers (A16, A22).

## 3. Components

### 3.1 Existing runtime: `worker.py` (V)

`worker.py` is a 51-line adapter around the Conductor Python SDK:

- Reads required environment variables and fails closed: the URL must equal `https://worker.hecvncomex.com/api`; `CONDUCTOR_HTTP2_ENABLED` must be `false` (case-insensitive check); `SSL_CERT_FILE` must point to an existing file; `CONDUCTOR_AUTH_KEY` and `CONDUCTOR_AUTH_SECRET` must be absent.
- Reads `COMEX_WORKER_USER` and pops `COMEX_WORKER_PASSWORD` from the environment. User and password must be non-empty; the user must not contain `:`. It encodes `user:password` as ASCII Base64 for the Basic authorization header.
- Constructs `Worker(task_definition_name="comex_sql_probe", execute_function=probe, worker_id=user, thread_count=1, poll_interval=5000, register_task_def=False, register_schema=False)` and a `TaskRunner` with `Configuration(server_api_url=url)`, sets the SDK task client default `Authorization` header, and calls `runner.run()`. `KeyboardInterrupt` calls `runner.stop()`.
- `probe(request_id)` converts the request id to a UUID, opens a `pyodbc` connection with `timeout=10`, `autocommit=True`, sets statement timeout 30 seconds, executes `SELECT CAST(1 AS int)`, requires value `1`, converts `pyodbc.Error` to a sanitized error message, and returns `{"request_id": ..., "sql_ok": True}`.

**Environment contract used by the runtime worker:**

| Variable | Meaning |
|---|---|
| `CONDUCTOR_SERVER_URL` | Must equal the fixed worker gateway base URL |
| `CONDUCTOR_HTTP2_ENABLED` | Must be `false` (HTTP/1.1 only) |
| `SSL_CERT_FILE` | Existing approved PEM CA bundle |
| `CONDUCTOR_AUTH_KEY`, `CONDUCTOR_AUTH_SECRET` | Must be absent (token-exchange settings refused) |
| `COMEX_WORKER_USER` | Worker id / Basic-auth user; no `:` |
| `COMEX_WORKER_PASSWORD` | Gateway password; removed from this process's environment after read |
| `COMEX_SQL_CONNECTION` | ODBC connection string for the read-only SQL probe |

### 3.2 Worker gateway, task and control plane (V)

**Gateway (`edge.conf`):**

- Nginx listens on container port `8081` (`default_server`) with Basic auth realm `ComEx worker` and user file `/etc/nginx/worker.htpasswd`.
- Exact routes:
  - `GET /api/tasks/poll/batch/comex_sql_probe` → Conductor engine
  - `POST /api/tasks/update-v2` → Conductor engine
  - `POST /api/tasks` (fallback) → Conductor engine
- Any other path returns 404; another method on one of those paths returns 405.
- Incoming `Authorization` and `X-Authorization` headers are removed before proxying; HTTP/1.1 is used upstream; read timeout is 90 seconds; no upstream retry; request body limit is 128 KiB.
- Access log format: `$time_iso8601 $remote_user $request_method $uri $status $request_time` (no headers, query string or body).
- Deployment evidence records the running endpoint behind Traefik on TCP 443 with public TLS and the hostname `worker.hecvncomex.com` (V deployment record, 2026-12-23). Live state must be re-checked before acting.

**Task and workflow definitions:**

| Item | Value |
|---|---|
| Task name | `comex_sql_probe` |
| Retry | `retryCount: 1`, `FIXED` retry delay 15 s, timeout policy `RETRY` |
| Task timeout | `timeoutSeconds: 90` |
| Response timeout | `responseTimeoutSeconds: 75` |
| Poll timeout | `pollTimeoutSeconds: 60` |
| Concurrent execution limit | `concurrentExecLimit: 1` |
| Workflow | `comex_sql_check` v1, input `request_id`, one `SIMPLE` task, outputs `sql_ok` and `request_id` |
| Workflow deadline | `timeoutSeconds: 300` |
| Workflow failure | `failureWorkflow: comex_failure_mail` |

**Operational identities:**

| Identity | Where managed | Purpose |
|---|---|---|
| Worker id + password | VPS `/etc/comex-conductor/worker.htpasswd` and Windows `credentials.bin` | Worker gateway Basic auth |
| SQL connection/login | Windows service environment and SQL Server | Read-only `SELECT CAST(1 AS int)` |
| Admin identity | VPS `admin.htpasswd` | Conductor admin UI/API |
| Service account | Windows Service Control Manager | Runs the wrapper under a dedicated non-admin account (A17) |

### 3.3 Proposed CLI (`worker`) — design (A1)

A Python package (`comex-worker-cli`, console script `worker`, version `0.1.0`) that orchestrates the local pieces. It is not implemented in the inspected sources.

| CLI responsibility | Local component | Notes |
|---|---|---|
| Environment/precondition checks | `worker` entry point | Windows x64, elevation, Python 3.12, ODBC Driver 18, CA bundle, preflight |
| Configuration | `config.json` in each instance directory | Server, task type, worker id, SQL connection, service, hashes |
| Credential storage | `credentials.bin` via Windows DPAPI | Machine-scope DPAPI blob; never plaintext (A7) |
| Service lifecycle | Windows SCM + generated `worker_service.py` | Register/start/stop/restart/disable/enable/uninstall |
| Runtime isolation | Shared `.venv` + `requirements.lock` | Pinned Python dependencies; copied `worker.py` is unchanged |
| Diagnostics | `worker docker` | Read-only probes only |

### 3.4 Generated Python service wrapper — design (A5–A7, A15, A17)

`worker_service.py` is generated per instance and runs as the Windows service host. It must:

- Instantiate a pywin32 `ServiceFramework` with service-specific name, display name and description.
- On start, read the instance `config.json`, validate the fixed server URL and HTTP/1.1 setting, require `worker_id` and CA file, decrypt `credentials.bin` with DPAPI, and build the child environment.
- Strip inherited `CONDUCTOR_*` and `COMEX_*` variables, then set the runtime worker variables (`CONDUCTOR_SERVER_URL`, `CONDUCTOR_HTTP2_ENABLED=false`, `SSL_CERT_FILE`, `COMEX_WORKER_USER`, `COMEX_WORKER_PASSWORD`, `COMEX_SQL_CONNECTION`, `PYTHONUNBUFFERED=1`).
- Launch `worker.py` with the shared venv Python, capture combined stdout/stderr into `<instance dir>\logs\worker.log` with rotation (10 MB × 5, A15), and exit non-zero if the child exits so SCM recovery can restart it.
- On stop, signal the stop event, terminate the child if still running, and leave an in-flight task to Conductor's response timeout/retry (A14).

The CLI must not write the CA bundle, htpasswd, SQL logins, service-account password or Docker settings during `worker init` (V established boundary in the design source).

### 3.5 On-disk layout — design (A3, A4, A19–A21)

Default instance at the base `--root` (default `C:\ComEx\ConductorWorker`):

```text
C:\ComEx\ConductorWorker\
  .venv\                         shared Python 3.12 venv
  requirements.lock              shared pinned freeze
  worker.py                      bundled copy of stacks/conductor/worker.py
  worker_service.py              generated pywin32 service host
  config.json                    instance config (incl. hashes)
  credentials.bin                DPAPI-protected gateway password
  logs\worker.log                rotating wrapper + child output
  instances\
    <NAME>\
      worker.py                  bundled copy of stacks/conductor/worker.py
      worker_service.py          generated service host for this instance
      config.json                instance config
      credentials.bin            DPAPI-protected gateway password
      logs\worker.log            rotating wrapper + child output
```

Named instances live under `<root>\instances\<NAME>\`; they share the base `.venv` and `requirements.lock`. The default instance keeps the original base-root layout.

## 4. Interfaces

### 4.1 Worker-gateway HTTP interface (V)

| Interface | Requirement |
|---|---|
| Base URL | `https://worker.hecvncomex.com/api` |
| Transport | HTTP/1.1 over TLS; certificate verification enabled with approved CA bundle; no redirects |
| Auth | HTTP Basic; user = worker id; password = worker-gateway password |
| Allowed routes | `GET /api/tasks/poll/batch/comex_sql_probe`, `POST /api/tasks/update-v2`, `POST /api/tasks` |
| Route rejection | Other paths 404; wrong method on allowed path 405 |
| Registration/inventory | No register, list, count or unregister route exists |

**Unauthenticated preflight (V documented check):** send `GET <base>/tasks/poll/batch/comex_sql_probe?count=1&timeout=100` with `http2=False`, `follow_redirects=False`, 15 s timeout and `SSL_CERT_FILE` set. Pass only on HTTP/1.1, status 401, and `WWW-Authenticate` containing realm `ComEx worker`. No credentials are sent, so no task can be claimed.

**Authenticated verify check (A9):** `worker auth --verify` sends one poll with `count=1&timeout=0`; a 200 proves credentials were accepted, 401 proves rejection, 404/405 indicates the wrong route/method. A successful poll can claim queued work and abandon it to timeout/retry, so it is only safe with an empty queue.

### 4.2 `config.json` — design (A4, A9, A19, A21)

```json
{
  "schema": 1,
  "root": "C:\\ComEx\\ConductorWorker",
  "server_url": "https://worker.hecvncomex.com/api",
  "task_type": "comex_sql_probe",
  "worker_id": "win-sql-03",
  "http2_enabled": false,
  "ca_bundle": "C:\\ComEx\\trust\\approved-ca-bundle.pem",
  "sql_connection": "DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:<sql-host>,1433;DATABASE=<db>;Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=no;",
  "python": "C:\\ComEx\\ConductorWorker\\.venv\\Scripts\\python.exe",
  "service": {
    "name": "ComexConductorWorker",
    "account": "CORP\\svc-conductor-worker"
  },
  "installed": {
    "requirements.lock": "<sha256>",
    "worker.py": "<sha256>",
    "worker_service.py": "<sha256>"
  }
}
```

- `worker_id` is `null` until `worker auth` (A9).
- SQL connection strings containing `PWD=` or `Password=` are refused; the verified path uses integrated authentication (`Trusted_Connection=yes`) (V/A9).
- Named instance: `root` is `<root>\instances\<NAME>`, `python` still points to the shared venv, and `service.name` is `ComexConductorWorker-<NAME>` (A19–A21).

### 4.3 `requirements.lock` — design

The release-built lock uses the verified top-level pins (V deployment doc §6):

```text
conductor-python==2.1.0
pyodbc==5.5.0
httpx==0.29.0
pywin32==<release pin> ; sys_platform == "win32"   # service host; pin is A6
```

### 4.4 Windows service registration — design (A5–A7, A15, A20)

| Property | Default instance | Named instance |
|---|---|---|
| Service name | `ComexConductorWorker` | `ComexConductorWorker-<NAME>` |
| Display name | `ComEx Conductor OSS Worker` | `ComEx Conductor OSS Worker (<NAME>)` |
| Description | `Runs the ComEx Conductor OSS Python worker.` | Same |
| Image path | pywin32 `pythonservice.exe` from the CLI Python install (`sys.exec_prefix`; venv CLI: `<venv>\Scripts\pythonservice.exe`) | Same |
| Class binding | `<instance dir>\worker_service.WorkerService` | Same |
| Start type | Automatic, no dependencies | Same |
| Logon account | Dedicated non-admin Windows account from `--account` | Same |
| Recovery | Restart 5 s, 15 s, 60 s, then no action; reset after 1 day | Same |
| Logs | `<instance dir>\logs\worker.log` | Same |
| Installed by | pywin32 `InstallService` via CLI (A6) | Same |
| ACLs | Service account: read `config.json`, `credentials.bin`; modify `logs\`. Administrators/SYSTEM: full (A7) | Same |

Service-account password is prompted once and passed to SCM; it is not stored by the CLI (A17). The dedicated account must hold `SeServiceLogonRight` ("Log on as a service") and read/execute the CLI Python install plus the release site/instance tree.

### 4.5 `credentials.bin` — design (A7)

- Content: output of `win32crypt.CryptProtectData(password_bytes, "comex-worker", None, None, None, 0x4)` — DPAPI machine scope, no optional entropy.
- Written atomically (temp file in the same directory, then replace) with the final ACL applied before the file becomes visible under its final name.
- Read access: Administrators, SYSTEM and the configured service account.
- Consequence: local administrators can decrypt it on that machine; per-user DPAPI would require running `worker auth` as the service account instead (upgrade path, not in this design).

### 4.6 CLI invocation contract — design (A8–A12, A19)

- Syntax: `worker [--root DIR] [--version] <command> [options]`; every command accepts `--json` (one JSON object on stdout, `{"ok": bool, ...}`, exit code unchanged).
- Platform: Windows x64 only, Windows 10/11 and Server 2019+ (A12).
- Read-only: `run status`, `run logs`, `docker`. Mutating: `init`, `auth`, `run` and its mutating subcommands require elevation (A10).
- Exit codes: `0` success; `1` operation or readiness-check failure; `2` usage or local precondition failure.
- Network checks: one attempt per check; no automatic retry of polls or auth checks; 15 s network timeout; never `verify=False`.
- Secrets: read only through hidden prompt or `--password-stdin` (one line); never in argv, config, logs or machine-wide environment variables.
- Instance selector: `--instance NAME` on `init`, `auth`, `run`/instance subcommands and `run logs`; omitted = default instance; no mutating command accepts `--all` (A19).

## 5. CLI commands

### 5.1 Command tree

```text
worker [--root DIR] [--version] [--json] <command> [options]

worker init    [--instance NAME] [--sql-connection STR] [--ca-bundle PATH] [--force]
worker auth    [--instance NAME] [--worker-id ID] [--password-stdin] [--verify]
worker run     [--instance NAME] [--account DOMAIN\user]
worker run install   [--instance NAME] [--account DOMAIN\user]
worker run start     [--instance NAME]
worker run stop      [--instance NAME]
worker run restart   [--instance NAME]
worker run status    [--instance NAME]
worker run status    --all
worker run disable   [--instance NAME]
worker run enable    [--instance NAME]
worker run logs      [--instance NAME] [--lines N] [--follow]
worker run uninstall [--instance NAME]
worker docker  [--json]
```

### 5.2 `worker init` — design (A2–A4, A6, A9, A13, A19)

| Option | Default | Meaning |
|---|---|---|
| `--instance NAME` | default instance | Create/repair under `<root>\instances\<NAME>\` (A19, A21) |
| `--sql-connection STR` | prompt, then reuse stored | ODBC string; must contain `DRIVER={ODBC Driver 18 for SQL Server}` and no password |
| `--ca-bundle PATH` | `C:\ComEx\trust\approved-ca-bundle.pem` | Approved PEM bundle (A3) |
| `--force` | off | Replace locally modified generated file after backup (A9) |

Ordered checks/steps (A13, A9, A4):

1. Windows x64, elevated, CLI running under CPython 3.12 (A2), ODBC Driver 18 present, CA bundle readable, root writable.
2. Unauthenticated preflight before any write; requires HTTP/1.1 401 with realm `ComEx worker` (V).
3. Ensure shared `.venv` and `requirements.lock` from the approved source (`COMEX_WORKER_WHEELHOUSE` or `COMEX_WORKER_INDEX_URL`; no public pip fallback); write/repair per-instance `worker.py`, `worker_service.py`, `config.json`, `logs\` according to instance selection. Record hashes of bundled/generated files in config.
4. Print change summary and next step (`worker auth`); exit 0 when artifacts exist and preflight passed.

Failures before step 3 change nothing. A step-3 release-build failure may leave the base root and `locks\root.lock` created, but writes no instance files or config and registers no service; the existing releases remain intact. A partial step-3 artifact is repaired on rerun. Locally edited generated files abort with exit 2 unless `--force`, which first copies to `<name>.bak-<UTC timestamp>`. `init` never restarts an installed service.

### 5.3 `worker auth` — design (A8, A9, A10, A16, A19)

| Option | Meaning |
|---|---|
| `--instance NAME` | Instance whose config and credential are written; omitted = default |
| `--worker-id ID` | Required unless already stored; pattern `^[a-z0-9][a-z0-9._-]{1,31}$` (A8) |
| `--password-stdin` | Read password from one stdin line instead of prompting (A9) |
| `--verify` | Also send one authenticated poll (A9) |

Steps:

1. Require the selected instance's `config.json`; elevated (writes under instance dir and ACLs).
2. Resolve worker id from flag → config → prompt; validate it.
3. Read password by hidden prompt + confirmation or stdin; reject empty or non-ASCII passwords (runtime encodes as ASCII); max 256 chars (A8).
4. Re-run unauthenticated preflight.
5. With `--verify`: print the warning, then send one authenticated poll `GET <base>/tasks/poll/batch/comex_sql_probe?count=1&timeout=0`; interpret 200 as accepted (warn that any returned task is abandoned to timeout/retry), 401 rejected, 404/405 wrong route/method. Do not use with queued work.
6. On success only: atomically write `credentials.bin` and update `worker_id`; print that the id reaches Conductor on the first authenticated poll, htpasswd must already contain it, and a running service needs `worker run restart`.
7. On failure: exit 1 for check failure or 2 for precondition; previous credential and worker id untouched.

`worker auth` does not write htpasswd, register the worker with Conductor, or restart the service. A missing htpasswd entry surfaces as 401 and is a VPS operator action.

### 5.4 `worker run` and instance subcommands — design (A5–A7, A9, A14, A15, A17, A19–A23)

| Command | Behavior |
|---|---|
| `worker run` | Ensure the selected instance's service is installed, then start it if stopped and wait up to 30 s for `SERVICE_RUNNING`; already running = exit 0. |
| `worker run install` | Register only; requires config, worker id, `credentials.bin` and valid config. If absent, `--account` is required and its password is prompted once. Service auto-start, recovery 5/15/60 s, ACLs applied. |
| `worker run start` | Start an installed service and wait up to 30 s; on timeout exit 1 with log tail and `sc.exe query` hint. |
| `worker run stop` | Stop and wait up to 30 s for `SERVICE_STOPPED`; start type remains automatic, so it returns at reboot unless `disable` is used, and an already queued SCM recovery restart is not cancelled. |
| `worker run restart` | Stop, then start; requires installed service. |
| `worker run status` | Print instance, installed, state, start type, account, worker id, credential presence and log path; exit 0 only when `SERVICE_RUNNING`. |
| `worker run status --all` | Read-only SCM inventory by reserved service-name prefix; see §5.5. |
| `worker run disable` | Stop selected service (30 s), then set only its start type to disabled. Stop timeout = exit 1, start type unchanged and actual final state reported. Uninstalled service = exit 2; already stopped+disabled = no-op, exit 0. |
| `worker run enable` | Restore only the selected service's automatic start type; do not start it. Uninstalled service = exit 2; already automatic = no-op, exit 0. |
| `worker run logs` | Tail `<instance dir>\logs\worker.log` (default 50 lines); `--follow` until Ctrl+C; missing log = exit 1. |
| `worker run uninstall` | Stop if running, then remove only that SCM registration; keep files, config and credentials. Absent service = no-op, exit 0. |

Every subcommand except `status --all` targets exactly one instance. The selected instance must be initialized; there is no fallback to another instance or to the default when the default is absent (exit 2).

**Service mismatch:** an existing owned service with a different image path, class string or account causes exit 1 with the mismatch named and no change for `run`/`install`/`start`/`stop`/`restart`/`disable`/`enable`; the operator must `worker run uninstall` then reinstall (`rotate-account` reconciles account drift). A service with a missing or mismatched ownership `install_id` is `E_SERVICE_OWNERSHIP_UNKNOWN` for every mutation; `--force` never takes ownership. **Canonical lifecycle contract:** the state transition table, ownership/disabled/repair rules, timeout final-state reporting and failure policy live in `docs/LIFECYCLE.md`; this section is the original design summary and defers to it.

### 5.5 Inventory: `worker run status --all` — design (A19–A23)

- Enumerates local SCM services whose name starts with `ComexConductorWorker` — the default service and `ComexConductorWorker-<instance>` (A20) — without requiring an instance config.
- Output includes each service name, instance, state, start type and worker id when its instance config resolves under `--root` (else `unknown`), plus totals: workers, running, stopped, disabled.
- Read-only; no elevation required.
- Default `--policy strict` exits 0 only when at least one matching service exists, SCM visibility is complete and every observed service is `SERVICE_RUNNING`; `--policy desired` also accepts intentionally disabled stopped services (`docs/LIFECYCLE.md` §Inventory policies). Inventory never certifies health.
- This counts service processes, not authenticated poll health. A manually created or renamed service outside the reserved prefix is not counted (A23).

### 5.6 `worker docker` — design (A11)

Read-only; no installs, no daemon start, no Docker settings changed. Each probe is a subprocess with a 10 s timeout.

| Check | Probe | Non-pass status |
|---|---|---|
| `docker-cli` | `docker version --format "{{.Client.Version}}"` | FAIL if missing/nonzero |
| `docker-daemon` | `docker info --format "{{.ServerVersion}}"` | FAIL if unreachable |
| `docker-compose` | `docker compose version --short` | FAIL if Compose v2 absent |
| `docker-run` | `docker ps -q` | FAIL if permission/daemon error |
| `linux-containers` | `docker info --format "{{.OSType}}"` must be `linux` | WARN otherwise |
| `wsl2-backend` | `wsl -l -v` parses without error (Windows Docker Desktop backend only) | WARN otherwise |
| `context` | `docker context show` | INFO |

Exit 0 when no check is FAIL; exit 1 if any FAIL, with one-line remedies. Docker is not required for `worker init` or `worker run`; a failed Docker scan never blocks the worker (V: documented worker install uses no Docker).

## 6. Flows

### 6.1 Onboarding and first authenticated poll

| # | Where | Action | Effect / proof |
|---|---|---|---|
| 0 | VPS | Add the worker id to `/etc/comex-conductor/worker.htpasswd` (no `-c`) with `htpasswd -B -C 10` | Gateway accepts that credential; `nginx -t` passes |
| 1 | Windows | `install.ps1` from the approved release (or `deploy/windows/install-worker.ps1` from an approved wheelhouse) (A1) | `pip check` passes; `worker --version` and `comex-worker --version` print `worker 0.1.0` in a fresh shell |
| 2 | Windows | `worker init` | Preconditions + unauthenticated preflight (HTTP/1.1 401 realm `ComEx worker`); venv, lock, files, config, logs dir written |
| 3 | Windows | `worker auth --worker-id <id>` | Worker id in config; password in DPAPI `credentials.bin`; optional authenticated poll; no Conductor registration call |
| 4 | Windows | `worker run --account DOMAIN\user` | Windows service registered (auto start, recovery) and started; state `SERVICE_RUNNING` |
| 5 | Conductor | First poll from the service | Worker id becomes visible to Conductor on the authenticated poll; the SDK sends the worker id as poll identity (V-d; V deployment record shows worker attribution) |
| 6 | Verify | Run/wait for one `comex_sql_check`; inspect admin UI and gateway log | Task completes on that worker id with `sql_ok: true`; gateway log shows authenticated poll and update (V format; deployment record shows worker attribution) |
| 7 | Windows | `worker docker` (optional) | Read-only readiness table; does not affect the worker |
| 8 | Windows | `worker run status` / `logs` / `restart` / `stop` / `uninstall` | Local lifecycle management |

### 6.2 Auth / registration boundary

There is no worker registration, listing or unregistration route on the worker gateway (V `edge.conf`). The runtime worker starts with `register_task_def=False` and `register_schema=False` (V `worker.py`); task definitions and workflows are installed on the VPS through the admin listener (V deployment record). Therefore `worker auth` only verifies and stores credentials, and identity becomes visible when an authenticated poll succeeds. Removing a worker's gateway credential remains a VPS task: remove only that user's line from worker.htpasswd, keep at least one valid worker user, and confirm Nginx still serves the remaining workers (V procedure).

### 6.3 Idempotent reruns and upgrades — design (A9)

| Command | Rerun result |
|---|---|
| `worker init` | No-op when venv/packages/generated files/config are current; exit 0. Reuses Python 3.12 venv; installs only missing/mismatched pins; rewrites generated file only when its on-disk hash matches the recorded hash and bundled content differs; updates config only for explicitly passed flags; preserves `worker_id` and credentials. |
| `worker init` after CLI upgrade | Replaces generated files whose on-disk hash matches the recorded hash; exits 2 if a file was edited locally (unless `--force`, which backs up first). |
| `worker auth` | Revalidates and atomically replaces `credentials.bin`; identical id/password rewrites nothing; changed id marks the running service as needing `worker run restart`. |
| `worker run` | Installed matching service → no re-registration; running → exit 0; stopped → starts; mismatched account/path → exit 1 with no change. |
| `worker run install` | Matching service → unchanged, exit 0. |
| `worker run start/stop/restart/disable/enable/uninstall` | Already in target state → no-op, exit 0; starting a disabled service requires `enable` first (`E_SERVICE_DISABLED`, exit 2); rules in `docs/LIFECYCLE.md`. |
| `worker run status --all` | Read-only, repeatable. |
| `worker docker` | Always read-only. |

Neither `init` nor `auth` restarts an installed service; changes take effect on `worker run restart` because the wrapper reads config and credentials at process start (A).

### 6.4 Many workers on one machine — design (A19–A23)

- Default instance keeps the base-root layout. A named instance is selected by `--instance NAME`, stores its own files under `<root>\instances\<NAME>\`, shares `.venv` and `requirements.lock`, and uses service name `ComexConductorWorker-<NAME>`.
- Add another local worker:

```powershell
worker init --instance win-sql-02
worker auth --instance win-sql-02 --worker-id win-sql-02
worker run --instance win-sql-02 --account "CORP\svc-conductor-worker"
worker run status --all
```

- `status --all` shows observed reserved-prefix services, totals, counts and policies; default strict exits 0 only when every observed service is running, desired accepts intentionally disabled stopped services (`docs/LIFECYCLE.md`).
- Disable one durable without touching the others:

```powershell
worker run disable --instance win-sql-02
worker run status --all
```

`disable` stops only that service and sets its start type to disabled. Other workers keep polling; a task already claimed by the disabled worker is left to Conductor's response timeout/retry (75 s / one retry), and waiters rely on remaining pollers and the 60 s poll timeout (V task definition + A14). With `concurrentExecLimit: 1`, additional workers add redundancy, not parallel execution of this task (V).

- Re-enable manually:

```powershell
worker run enable --instance win-sql-02
worker run start --instance win-sql-02
```

- Permanent retirement: `worker run uninstall --instance <NAME>` removes only local registration; files remain for rollback/manual cleanup. Separately remove the worker id from VPS worker.htpasswd and clean up any SQL login per the approved procedure (A22).
- No mutating command accepts `--all`; every mutation targets one instance (A19).

### 6.5 Stop, failure and health semantics

- **Stop is temporary.** `worker run stop` waits up to 30 s and leaves start type automatic, so a reboot brings the service back; it does not cancel an already queued SCM recovery restart, so stop alone may leave a restart pending. Use `disable` for a durable local off switch.
- **Stop/disconnect loses in-flight work.** A task interrupted by `stop`, `disable` or a service crash is not completed by the CLI; it is left to Conductor's 75 s response timeout and `retryCount: 1` (V task definition; A14).
- **Timeout behavior.** Start/stop/restart/disable waits are 30 s; on timeout exit 1 with recent log lines/state, no retry loop. `disable` leaves start type unchanged if its stop times out and reports the actual final state. `status --all` prints the table, totals and policy results and exits 1 unless the selected policy passes (`docs/LIFECYCLE.md`).
- **Health is more than SCM state.** `SERVICE_RUNNING` does not prove gateway auth. A bad credential yields 401 responses and SDK backoff. Check authenticated poll/update entries on the gateway, task completion on the worker id in the admin UI, and the documented monitoring signals (last successful poll, oldest waiting task, repeated 401/403/5xx, missing completions, retry counts) (V deployment/monitoring guidance).
- **Failure summary:**

| Failure | Exit / action |
|---|---|
| Not elevated for a mutating command | 2; no change |
| Wrong OS / not Python 3.12 | 2; clear precondition error |
| ODBC Driver 18 or CA bundle missing | 2; names missing item, no change |
| TLS verification failure | 1; fix approved CA bundle; never disable verification |
| Preflight 404/405/wrong status/realm/HTTP version | 1; do not start worker |
| `auth --verify` returns 401 | 1; credential not saved; check htpasswd/password |
| Locally edited generated file | 2 unless `--force` (backs up first) |
| Existing service mismatch | 1; names mismatch; no change; uninstall then reinstall |
| Uninitialized selected instance | 2; no cross-instance fallback |
| `disable`/`enable` on uninstalled service | 2; no change |
| `disable` stop timeout | 1; start type unchanged; actual final state reported |
| Service start/stop timeout | 1; recent logs/state; no loop |
| Worker child exits | wrapper logs and exits non-zero; SCM recovery 5/15/60 s |
| Docker check FAIL | `worker docker` exits 1; worker unaffected |

### 6.6 Docker readiness flow — design (A11)

`worker docker` runs each probe with a 10 s timeout, then prints a PASS/WARN/FAIL/INFO table. Exit 0 if no FAIL (WARN/INFO allowed), exit 1 if any FAIL with per-failure remedies. It never installs Docker, starts the daemon or changes Docker settings. The verified worker runtime uses only Python, `conductor-python`, `pyodbc`, `httpx`, ODBC Driver 18 and the CA bundle; Docker is not part of the worker path (V).

## 7. Assumptions, limits and verification

### Assumptions (from the existing design proposal; A1–A23)

| # | Assumption | Impact if wrong |
|---|---|---|
| A1 | Distribution `comex-worker-cli` v0.1.0, console script `worker`, installed from the approved release installer/wheelhouse or approved internal index with no public fallback; wheel bundles `worker.py` and a release-built lock; CLI deps `httpx==0.29.0`, `pywin32` (release pin), stdlib | Install command, packaging and dependencies change |
| A2 | CLI and worker venv run on 64-bit CPython 3.12 (deployment pins `py -3.12`; SDK supports a wider range) | Support matrix and interpreter check change |
| A3 | Default root `C:\ComEx\ConductorWorker`; default CA bundle `C:\ComEx\trust\approved-ca-bundle.pem` | Config/service paths change |
| A4 | Generated files `worker_service.py`, `config.json`, `credentials.bin`, `logs\worker.log` under root | File layout changes |
| A5 | Service name/display/description; auto start; no dependencies; recovery 5/15/60 s, reset 1 day | Registration and recovery policy change |
| A6 | pywin32 hosting (`pythonservice.exe`, `PythonClass`, `InstallService`) and a release-pinned `pywin32` | Service host mechanism and lock file change |
| A7 | Machine-scope DPAPI (`0x4`) plus ACLs (service account read config/credentials, modify logs; Administrators/SYSTEM full); no optional entropy; local admins can decrypt | Credential storage/access model changes |
| A8 | Worker id `^[a-z0-9][a-z0-9._-]{1,31}$`; password non-empty ASCII max 256 chars | Input validation changes |
| A9 | Flags `--force`, `--password-stdin`, `--verify`; SQL string refusal for `PWD=`/`Password=`; exit codes; JSON shape; 15 s network / 30 s service timeouts; verify response parsing | CLI surface and failure contract change |
| A10 | Mutating commands require elevation; status/logs/docker do not | Permission model changes |
| A11 | Docker probe commands/flags, 10 s timeouts, PASS/WARN/FAIL mapping; `linux-containers`/`wsl2-backend` WARN | Diagnostics coverage/behavior changes |
| A12 | Supported Windows: x64 Windows 10/11 and Server 2019+ | Platform support statement changes |
| A13 | ODBC Driver 18 detected from the ODBC driver registry key | Driver detection implementation changes |
| A14 | Stopping the service leaves an in-flight task to Conductor response timeout/retry; not explicitly requeued | Verify in staging before relying on timing |
| A15 | Log rotation 10 MB × 5; wrapper and child share `worker.log`; `PYTHONUNBUFFERED=1`; wrapper non-zero exit enables SCM recovery | Logging/restart behavior changes |
| A16 | `auth` performs one fresh preflight; no htpasswd creation or Conductor registration API call | Auth implementation changes if a registration API appears |
| A17 | Service account is `DOMAIN\user` or `.\user` with SCM-stored password; gMSA/passwordless unsupported | Service-account setup procedure changes |
| A18 | `win-sql-03`, `<sql-host>`, `<db>` are placeholders | None; examples only |
| A19 | Multi-instance `--instance NAME` on init/auth/run/logs; named dirs under `<root>\instances\<NAME>\`; `run status --all`, `run disable/enable`; no mutating `--all`; status --all exit rule; disable/enable semantics; A8 pattern for instance names | Command surface and exit contract change |
| A20 | Default service name unchanged; named services `ComexConductorWorker-<instance>`; prefix reserved for CLI services and SCM enumeration; SCM limit assumed sufficient | Inventory and service selection change |
| A21 | Shared base `.venv`/`requirements.lock`; default instance at base root; named instances keep own files under `instances\<NAME>`; shared `pythonservice.exe`; per-instance ACLs | Disk layout and registration change |
| A22 | Local disable/enable changes only the Windows service; Conductor/gateway unchanged; permanent retirement remains VPS htpasswd removal and SQL cleanup; CLI has no unregister/list endpoint | Remote deactivation/inventory expectations change |
| A23 | Inventory trusts the service-name prefix; manually renamed/created services are missed or counted; worker id shows only when config resolves under `--root`; `SERVICE_RUNNING` is not health | Inventory can drift; it is not a health monitor |

### Verified basis used here

- Worker behavior (`V`): fixed URL, HTTP/1.1 check, CA file requirement, rejection of `CONDUCTOR_AUTH_KEY`/`CONDUCTOR_AUTH_SECRET`, Basic-auth header construction, `comex_sql_probe`, `thread_count=1`, `poll_interval=5000`, `register_task_def=False`, `register_schema=False`, SQL probe details.
- Gateway behavior (`V`): routes, methods, auth realm `ComEx worker`, htpasswd path, header stripping, HTTP/1.1 upstream, body limit, read timeout, 404/405 behavior, access-log format.
- Definitions (`V`): `comex_sql_probe` values (`retryCount: 1`, retry delay 15 s, `timeoutSeconds: 90`, `responseTimeoutSeconds: 75`, `pollTimeoutSeconds: 60`, `concurrentExecLimit: 1`), `comex_sql_check` v1 (`request_id` input, `sql_ok`/`request_id` outputs, 300 s deadline, `failureWorkflow: comex_failure_mail`).
- Deployment record (`V`, 2026-12-23): worker endpoint published as `worker.hecvncomex.com` behind TLS with the documented gateway behavior; admin and Dagster listeners separate; no worker registration API.
- Existing design source: remaining CLI design choices and A1–A23; SDK/package details marked `(V-d)` where carried over.

### Not verified in this pass

- The `comex-worker-cli` package and its commands do not exist in the inspected sources, so no CLI behavior was executed.
- No live Windows service install, DPAPI call, ACL change, `status --all` SCM enumeration, disable/enable, uninstall, Docker probe or multi-instance run was performed.
- The live Conductor/gateway state was not queried on 2026-12-24; deployment status above is the 2026-12-23 record.
- The inline `worker_service.py` sample and config values from the design source were not implemented or tested.
- Validate the walkthrough on a staging Windows host before adopting it; do not put real credentials in Git, docs or tests.

## 8. Implementation record (2026-12-24)

This repository is now the implementation home; see AGENTS.md, README.md and docs/ for guides. The implementation preserves the verified facts above and supersedes the design where required by the hardening requirements W01–W30:

- **CLI mutations are plan/apply (W12):** every mutating command requires --apply; without it (or with worker plan <mutation>) it returns a side-effect-free plan and makes no writes/network/service calls. auth no longer has --verify; credentials are stored unverified and verified only by fresh normal-worker evidence (W01). --no-input, --password-stdin, private secret-file references and gMSA accounts are supported (W10). JSON result schema v1, stable error codes/owner/retryability/next_step, single-object JSON, JSONL streaming and exit codes 0/1/2 are documented in docs/command-contract.md (W11).
- **Networking (W02/W03/W19):** one NetworkPolicy builds CLI and service clients (fixed URL, approved CA via SSLContext, HTTP/1.1, no redirects, trust_env off, shared system/explicit/none forwarding modes). The SDK REST client and update-v2 retry loop are patched to single attempt/no replay; poll loop backs off but never replays an ambiguous poll/update. Doctor/validate report sanitized individual checks, durations, deadline, cause/owner/evidence labels; validate is offline and no diagnostic sends an authenticated queue poll.
- **Runtime and process containment (W04/W06/W09/W24/W28):** the service supervisor uses a threading.Event stop request, synchronizes launch/stop, runs the child with -I -u and an allowlisted environment, contains the tree in a Windows Job Object with graceful stop then termination, and treats child stdout strictly as an allowlisted event protocol (everything else is suppressed to byte counts). The runtime wraps the SDK with a health observer writing state/runtime/health.json (boot ID, config/pair/credential generations, poll outcome/counters, v2 handoffs, in-flight, last accepted update, failure category, SQL/end-to-end evidence), validates request_id before SQL, enforces the fixed read-only probe SQL with terminal vs retryable categories, and suppresses/scrubs all raw SDK/HTTP/SQL output. V2 handoffs are counted without another GET; shutdown stops new claims and abandons handoffs safely.
- **SQL/config (W07/W25):** init accepts validated --sql-connection only as parsed fields and builds the ODBC 18 integrated-auth connection with Encrypt=yes/TrustServerCertificate=no; secrets/duplicates/unsupported options are refused. Config is schema-1 typed with strict validation, explicit setup phases and defaults (docs/UPGRADES.md).
- **Credentials/pairs and credentials lifecycle (W15/W25):** complete config+credential generations live under state/generations/<n>/ activated by an atomic state/active.json pointer with hashes; previous complete generations are retained for rollback; interrupted writes leave the old pair active; pending restart is detected against runtime snapshot revisions. SCM account password/account rotation is separate (worker run rotate-account). worker secrets remove cleans only one instance's credential files and activates a credential-free generation.
- **Releases (W14):** immutable releases/<id>/ directories with manifest/hashed site/locked venv are staged, verified and switched per instance; release builds fail before switching on error; rollback restores previous complete generation/release; unreferenced releases pruned without touching instance data/root (docs/UPGRADES.md).
- **Service lifecycle/security/inventory (W05/W08/W16/W17/W18):** ownership (install_id marker + image/class/account) is validated before mutations; foreign prefix services are refused/listed separately; disabled services require enable before start; stop/disable timeout behavior, failure classes (clean_stop/crash/reported_error), repeated-failure block/reset and recovery 5/15/60 s with ActionsOnNonCrashFailures are implemented. ACLs restrict before writes, grant only SYSTEM/Admins first, then service read/execute on code/inputs and modify only logs/state; drift backups are protected; account rotation regrants/removes grants. status --all reports visibility, expected/observed, missing/unmanaged/foreign/unknown, separate state/start-type counts and strict vs desired policy, with health explicitly unevaluated.
- **Discovery/logs/diagnostics/deployment (W13/W20/W21/W22/W23/W26/W27/W29/W30):** console scripts worker and alias comex-worker, python -m entry, completion scripts and versioned worker commands --json catalog; bounded rotating sanitized logs with --since/--lines/--follow/JSONL, sanitized export; offline fixtures/fake gateway/SQL adapter and Windows-marked real-API tests; hashed CLI/worker locks, production wheel builder rejecting test targets, wheelhouse builder, Windows offline install script, hardened gateway config/VPS rotation script, CI + Windows/staging workflows, guided staging queue acceptance harness and redacted evidence script. Docker checks resolve context/host first, skip remote contexts, use docker --version, and report independent PASS/WARN/FAIL/INFO/SKIPPED results.
- **Assumption updates:** A1–A23 remain the design basis except where superseded here: --verify is removed (W01); ACLs include Users read on sanitized logs/public health and service account code read/execute; credentials/config use generation directories + pointer rather than single root-only files; runtime layout uses immutable releases/<id>/site package and shared release manifest; auth/init/plan semantics, JSON schema, logs/export and lifecycle commands are documented in docs/. Real Windows/SQL/Zscaler/staging verification still outstanding (docs/RELEASE_EVIDENCE.md).
