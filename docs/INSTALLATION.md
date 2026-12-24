# Installation and restricted network (W13)

## Public release install (Windows x64, CPython 3.12)

    curl.exe -fsSL https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | powershell.exe -NoProfile -ExecutionPolicy Bypass -File -

Run from an elevated PowerShell. The installer fetches the latest GitHub release assets (`SHA256SUMS`, `wheelhouse.zip`, `requirements-cli.lock`), verifies hashes, extracts the pinned wheelhouse, and installs with `--no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps` (no package index is contacted). It runs `pip check`, imports `comex_worker_cli` and `httpx`, and checks `worker --version`.

Prerequisites: Windows x64; 64-bit CPython 3.12 (`py -3.12`); elevated PowerShell; HTTPS access to GitHub release assets. `.github/workflows/release.yml` publishes the wheel, `wheelhouse.zip`, `install.ps1`, `requirements-cli.lock` and `SHA256SUMS` on `v*` tag push or release publish. Public installation covers the CLI only; continue with the approved route/CA configuration.

## Pinned CLI install from one approved source

Worker and CLI dependencies have hashed locks: requirements-cli.lock (httpx==0.29.0, transitive pure wheels, pywin32==312 win_amd64 cp312) and src/comex_worker_cli/runtime_assets/requirements-worker.lock (conductor-python==2.1.0, pyodbc==5.5.0, httpx==0.29.0, pywin32==312 and full transitive closure with hashes). CPython is pinned to x64 3.12 (deployments use py -3.12); wheel coverage is checked in tests.

Build a production wheel with .venv/bin/python scripts/build_release.py --out-dir dist --source-revision <sha>. It rejects tests/fakes/devtools/secret files and proves worker asset, worker lock and CLI lock hashes in the wheel manifest. Prepare an offline wheelhouse with scripts/build_wheelhouse.py --out dist/wheelhouse (verifies lock hashes, includes exact win_amd64 cp312 wheels). Deploy with deploy/windows/install-worker.ps1: pip install runs only with --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps (no public fallback), followed by pip check, import check, PATH resolution and worker --version.

## pip trust/proxy and endpoint control

- pip must use the approved internal index or wheelhouse only; configure PIP_INDEX_URL/PIP_TRUSTED_HOST/PIP_PROXY/PIP_CERT (or pip.ini) for the approved corporate proxy/CA. Never disable TLS verification or use --trusted-host for a public host.
- Pinned pip behavior: --require-hashes requires every pin/hash; --only-binary=:all: rejects source builds; missing/mismatched wheels fail before any service mutation.
- The fixed worker endpoint/CA policy is separate from pip: configure approved CA bundle and network mode in worker init; endpoint allowlist cannot be overridden.

## Fresh shell checks

    py -3.12 -m pip install --no-index --find-links C:\ComEx\wheelhouse --only-binary=:all: --require-hashes --no-deps -r requirements-cli.lock
    py -3.12 -m pip install --no-index --find-links C:\ComEx\wheelhouse --only-binary=:all: --require-hashes --no-deps comex-worker-cli==0.1.0
    py -3.12 -m pip check
    where.exe worker
    worker --version

A fresh shell must resolve the intended worker (and alias comex-worker) and version 0.1.0. The wheelhouse build and install scripts are tests-covered where possible; site network/proxy validation is staging evidence.
