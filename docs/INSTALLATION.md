# Installation and restricted network (W13)

## Public release install (Windows x64, CPython 3.12)

Run in an elevated PowerShell:

    powershell -c "irm https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | iex"

The same in-memory installer via curl:

    curl.exe -fsSL https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | powershell.exe -NoProfile -ExecutionPolicy Bypass -File -

The installer runs in memory with no script path or arguments and resolves `SHA256SUMS`, `wheelhouse.zip` and `requirements-cli.lock` from `https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download`. It verifies hashes, extracts the pinned wheelhouse, and installs with `--no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps` (no package index is contacted). It runs `pip check`, imports `comex_worker_cli` and `httpx`, and checks `worker --version`.

Prerequisites: Windows x64; 64-bit CPython 3.12 (`py -3.12`); elevated PowerShell; HTTPS access to GitHub release assets. `.github/workflows/release.yml` publishes the wheel, `wheelhouse.zip`, `install.ps1`, `requirements-cli.lock` and `SHA256SUMS` on `v*` tag push or release publish. Public installation covers the CLI only; continue with the approved route/CA configuration.

## Portable CLI install (Linux/macOS, CPython 3.12)

The production wheel is `py3-none-any`; `requirements-cli.lock` marks `pywin32==312` with `sys_platform == "win32"`, so the same hashed lock installs on POSIX without pywin32. Build the wheel and a host wheelhouse with pinned hashes (or reuse the release wheelhouse, which contains the pure wheels and CLI wheel):

    python3.12 scripts/build_release.py --out-dir dist
    python3.12 scripts/build_wheelhouse.py --lock requirements-cli.lock --platform host --out dist/wheelhouse
    cp dist/comex_worker_cli-0.1.0-py3-none-any.whl dist/wheelhouse/
    python3.12 -m venv .venv
    .venv/bin/python -m pip install --disable-pip-version-check --no-index --find-links dist/wheelhouse --only-binary=:all: --require-hashes --no-deps -r requirements-cli.lock
    hash=$(.venv/bin/python -c "import hashlib; print(hashlib.sha256(open('dist/comex_worker_cli-0.1.0-py3-none-any.whl', 'rb').read()).hexdigest())")
    printf 'comex-worker-cli==0.1.0 --hash=sha256:%s\n' "$hash" > cli-requirement.txt
    .venv/bin/python -m pip install --disable-pip-version-check --no-index --find-links dist/wheelhouse --only-binary=:all: --require-hashes --no-deps -r cli-requirement.txt
    .venv/bin/python -m pip check
    .venv/bin/worker --version

`build_wheelhouse.py` accepts `--platform win_amd64|linux|macosx|host` (default `win_amd64` for the Windows release asset). On POSIX, read-only discovery/validation/diagnostics/plans work; `init`, `auth`, `run` and other host mutations fail closed with `E_NOT_WINDOWS` because they use Windows DPAPI, ACLs and SCM. `COMEX_E2E=1` runs the real installation and command tests in `tests/test_e2e_install.py`.

## Pinned CLI install from one approved source

Worker and CLI dependencies have hashed locks: requirements-cli.lock (httpx==0.29.0, transitive pure wheels, pywin32==312 win_amd64 cp312) and src/comex_worker_cli/runtime_assets/requirements-worker.lock (conductor-python==2.1.0, pyodbc==5.5.0, httpx==0.29.0, pywin32==312 and full transitive closure with hashes). CPython is pinned to x64 3.12 (deployments use py -3.12); wheel coverage is checked in tests.

Build a production wheel with .venv/bin/python scripts/build_release.py --out-dir dist --source-revision <sha>. It rejects tests/fakes/devtools/secret files and proves worker asset, worker lock and CLI lock hashes in the wheel manifest. Prepare an offline wheelhouse with scripts/build_wheelhouse.py --out dist/wheelhouse (verifies lock hashes, includes exact win_amd64 cp312 wheels). Deploy with deploy/windows/install-worker.ps1: pip install runs only with --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps (no public fallback), followed by pip check, import check and worker --version from the selected Python scripts directory.

## pip trust/proxy and endpoint control

- pip must use the approved internal index or wheelhouse only; configure PIP_INDEX_URL/PIP_TRUSTED_HOST/PIP_PROXY/PIP_CERT (or pip.ini) for the approved corporate proxy/CA. Never disable TLS verification or use --trusted-host for a public host.
- Pinned pip behavior: --require-hashes requires every pin/hash; --only-binary=:all: rejects source builds; missing/mismatched wheels fail before any service mutation.
- The fixed worker endpoint/CA policy is separate from pip: configure approved CA bundle and network mode in worker init; endpoint allowlist cannot be overridden.

## Fresh shell checks

    py -3.12 -m pip install --no-index --find-links C:\ComEx\wheelhouse --only-binary=:all: --require-hashes --no-deps -r requirements-cli.lock
    $wheel = Get-Item C:\ComEx\wheelhouse\comex_worker_cli-0.1.0-py3-none-any.whl
    $hash = (Get-FileHash -LiteralPath $wheel.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    Set-Content -LiteralPath cli-requirement.txt -Encoding ASCII -Value "comex-worker-cli==0.1.0 --hash=sha256:$hash"
    py -3.12 -m pip install --no-index --find-links C:\ComEx\wheelhouse --only-binary=:all: --require-hashes --no-deps -r cli-requirement.txt
    Remove-Item cli-requirement.txt
    py -3.12 -m pip check
    where.exe worker
    worker --version

A fresh shell must resolve the intended worker (and alias comex-worker) and version 0.1.0. The wheelhouse build and install scripts are tests-covered where possible; site network/proxy validation is staging evidence.
