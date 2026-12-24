# comex-worker-cli

Implementation of the `worker` CLI and Windows service runtime that manages ComEx Conductor OSS workers for `comex_sql_probe` on approved corporate Windows x64 hosts. The original design record is kept in `docs/design.md` with implementation decisions appended.

## Status

Implemented in this repository: CLI, hardened SDK runtime, Windows service host/supervisor, DPAPI credential generations, ACL policy, versioned runtime releases, health/readiness evidence, structured sanitized logging, diagnostics/doctor, Docker checks, packaging/locks, Windows and staging test harnesses, deployment configuration and CI. Site-dependent behavior (real Zscaler/SQL Server/SCM/gateway staging) remains evidence-gated as listed in `docs/RELEASE_EVIDENCE.md`.

## Quick start

### Install (Windows x64, CPython 3.12, elevated PowerShell)

    curl.exe -fsSL https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | powershell.exe -NoProfile -ExecutionPolicy Bypass -File -

Public release installer and hash-checked wheelhouse. See [Installation](docs/INSTALLATION.md).

### Develop

    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python -e ".[dev,worker]"
    PYTHONPATH=src:tests .venv/bin/python -m pytest -q
    .venv/bin/python scripts/build_release.py --out-dir dist

Inspect the agent contract: `worker commands --json` (or `python -m comex_worker_cli`). Build tooling and tests never require elevation or production access.

## Read

- [Developer guide](docs/DEVELOPER.md) — layout, offline simulation, safe operations and privilege matrix.
- [Command contract](docs/command-contract.md) — JSON envelope, exit codes, error codes, JSONL and streaming.
- [Installation](docs/INSTALLATION.md) — pinned offline wheelhouse, hashes, pip trust/proxy and PATH checks.
- [Security](docs/SECURITY.md) — ACL/DPAPI model, secret input, log allowlist and suppression.
- [Lifecycle](docs/LIFECYCLE.md) — state machine, ownership repair, failure classes, readiness and inventory policies.
- [Network policy](docs/NETWORK.md) — approved forwarding/CA/HTTP1.1/no-redirect/no-replay rules and diagnostics.
- [Task contract](docs/TASK_CONTRACT.md) — probe schema, SQL connection rules, request IDs, terminal/retryable failures.
- [Upgrades and cleanup](docs/UPGRADES.md) — immutable releases, generation rollback, drift backups and safe pruning.
- [Logs and metrics](docs/LOGS_METRICS.md) — log format, retention, bounded follow, alerts and thresholds.
- [Gateway and release evidence](docs/GATEWAY.md), [Release evidence](docs/RELEASE_EVIDENCE.md) — gateway/VPS procedures, CI, Windows/staging evidence and gaps.
- [Glossary](GLOSSARY.md) and [Design record](docs/design.md).
