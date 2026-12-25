# comex-worker-cli

Implementation of the `worker` CLI and Windows service runtime that manages ComEx Conductor OSS workers for `comex_sql_probe` on approved corporate Windows x64 hosts. The CLI itself installs and runs its read-only, planning and discovery commands on Windows, Linux and macOS; host-mutating commands remain Windows x64 only. The original design record is kept in `docs/design.md` with implementation decisions appended.

## Status

Implemented in this repository: CLI, hardened SDK runtime, Windows service host/supervisor, DPAPI credential generations, ACL policy, versioned runtime releases, health/readiness evidence, structured sanitized logging, diagnostics/doctor, Docker checks, packaging/locks, Windows and staging test harnesses, deployment configuration and CI. Site-dependent behavior (real Zscaler/SQL Server/SCM/gateway staging) remains evidence-gated as listed in `docs/RELEASE_EVIDENCE.md`.

## Quick start

### Install (Windows x64, CPython 3.12, elevated PowerShell)

    powershell -c "irm https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | iex"

Or via the same release asset with curl:

    curl.exe -fsSL https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | powershell.exe -NoProfile -ExecutionPolicy Bypass -File -

Public release installer and hash-checked wheelhouse. See [Installation](docs/INSTALLATION.md).

### Install (Linux/macOS, CPython 3.12)

The wheel is pure Python and `requirements-cli.lock` marks `pywin32` as Windows-only. Install from a local hashed wheelhouse:

    python3.12 -m venv .venv
    PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip --isolated install --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps -r requirements-cli.lock
    PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip --isolated install --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps <hash-pinned-cli-requirement>

See [Installation](docs/INSTALLATION.md) for the wheel hash requirement and supported commands. `worker init/auth/run` mutations return `E_NOT_WINDOWS` on non-Windows hosts.

### Develop

    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python -e ".[dev,worker]"
    PYTHONPATH=src:tests .venv/bin/python -m pytest -q
    .venv/bin/python scripts/build_release.py --out-dir dist
    COMEX_E2E=1 PYTHONPATH=src:tests .venv/bin/python -m pytest -q tests/test_e2e_install.py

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
