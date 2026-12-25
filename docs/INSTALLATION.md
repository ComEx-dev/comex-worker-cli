# Installation and restricted network (W13)

## Public release install (Windows x64, CPython 3.12)

Run in an elevated PowerShell:

    powershell -c "irm https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | iex"

The same in-memory installer via curl:

    curl.exe -fsSL https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download/install.ps1 | powershell.exe -NoProfile -ExecutionPolicy Bypass -File -

The installer requires elevated AMD64 (x64) Windows and 64-bit CPython 3.12 for x64 (`py -3.12`), and records the exact interpreter and pip versions. It clears ambient `PIP_*` variables and sets `PIP_CONFIG_FILE=nul` so user/global/site pip config cannot add a source, then runs pip with `--isolated --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps` (no package index is contacted). It resolves `SHA256SUMS`, `wheelhouse.zip`, and `requirements-cli.lock` from `https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download`, verifies `wheelhouse.zip` and `requirements-cli.lock` against `SHA256SUMS`, and verifies the extracted `comex_worker_cli` wheel against its `SHA256SUMS` entry before installing. It then runs `pip check` and imports `comex_worker_cli` and `httpx`.

It preserves the approved wheelhouse at `%ProgramFiles%\ComEx\wheelhouse` with ACLs limited to Administrators/SYSTEM full control and Users read/execute, sets machine `COMEX_WORKER_WHEELHOUSE` to that path, adds the selected Python `Scripts` directory to the machine `PATH` when absent, and verifies in a fresh PowerShell process that `worker` and `comex-worker` resolve from that `Scripts` directory and print exactly `worker 0.1.0`. `worker init --apply` in a fresh elevated shell then builds the worker runtime from that wheelhouse offline.

Prerequisites: Windows x64 (AMD64); 64-bit CPython 3.12 for x64 (`py -3.12`); elevated PowerShell; HTTPS access to GitHub release assets through the OS/.NET proxy and Windows-verified TLS (see "pip trust/proxy and endpoint control"). `.github/workflows/release.yml` builds and attests the wheel, `wheelhouse.zip`, `install.ps1`, `requirements-cli.lock`, and `SHA256SUMS` on `v*` tag push or release publish, and only publishes after a Windows CI job installs the built wheelhouse and passes `pip check` and imports.

Independent release verification: when GitHub CLI is available on the approving host, verify the wheel, `wheelhouse.zip`, or `requirements-cli.lock` with `gh attestation verify <asset> --repo ComEx-dev/comex-worker-cli`; otherwise compare `SHA256SUMS` with the checksum obtained from an independent approved channel. A checksum downloaded from the same asset host is not independent.

## Portable CLI install (Linux/macOS, CPython 3.12)

The production wheel is `py3-none-any`; both `requirements-cli.lock` and `requirements-worker.lock` mark `pywin32==312` with `sys_platform == "win32"`, so the same hashed locks install on POSIX without pywin32. Build the wheel and a host wheelhouse from an approved PEP 503 index (the release workflow explicitly approves public PyPI as the build source; use an approved internal mirror on restricted networks):

    python3.12 scripts/build_release.py --out-dir dist
    python3.12 scripts/build_wheelhouse.py --index-url <approved-index-url> --wheel dist/comex_worker_cli-0.1.0-py3-none-any.whl --lock requirements-cli.lock --platform host --out dist/wheelhouse
    python3.12 -m venv .venv
    PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip --isolated install --disable-pip-version-check --no-index --find-links dist/wheelhouse --only-binary=:all: --require-hashes --no-deps -r requirements-cli.lock
    hash=$(.venv/bin/python -c "import hashlib; print(hashlib.sha256(open('dist/comex_worker_cli-0.1.0-py3-none-any.whl', 'rb').read()).hexdigest())")
    printf 'comex-worker-cli==0.1.0 --hash=sha256:%s\n' "$hash" > cli-requirement.txt
    PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip --isolated install --disable-pip-version-check --no-index --find-links dist/wheelhouse --only-binary=:all: --require-hashes --no-deps -r cli-requirement.txt
    .venv/bin/python -m pip check --isolated
    .venv/bin/worker --version

`build_wheelhouse.py` requires `--index-url` (an approved PEP 503 simple index; there is no default source), verifies every downloaded wheel's bytes against the lock SHA-256 and fails on mismatch, writes `manifest.json` with each file's verified SHA-256, and copies and pins any `--wheel` (the locally built CLI wheel) in that manifest. It accepts `--platform win_amd64|linux|macosx|host` (default `win_amd64` for the Windows release asset). On POSIX, read-only discovery/validation/diagnostics/plans work; `init`, `auth`, `run` and other host mutations fail closed with `E_NOT_WINDOWS` because they use Windows DPAPI, ACLs and SCM. `COMEX_E2E=1` runs the real installation and command tests in `tests/test_e2e_install.py`; set `COMEX_E2E_INDEX_URL` to an approved index (default in the test is public PyPI).

## Pinned CLI install from one approved source

Worker and CLI dependencies have hashed locks: requirements-cli.lock (httpx==0.29.0, transitive pure wheels, pywin32==312 win_amd64 cp312) and src/comex_worker_cli/runtime_assets/requirements-worker.lock (conductor-python==2.1.0, pyodbc==5.5.0, httpx==0.29.0, pywin32==312 with the Windows marker, and the full transitive closure with hashes). CPython is pinned to x64 3.12 (deployments use py -3.12); wheel coverage is checked in tests.

Build a production wheel with `.venv/bin/python scripts/build_release.py --out-dir dist --source-revision <sha>`. It rejects tests/fakes/devtools/secret files and proves worker asset, worker lock and CLI lock hashes in the wheel manifest. Prepare an offline wheelhouse with `scripts/build_wheelhouse.py --index-url <approved-index-url> --wheel dist/comex_worker_cli-0.1.0-py3-none-any.whl --out dist/wheelhouse` (verifies downloaded bytes against lock hashes, includes exact win_amd64 cp312 wheels, and writes `manifest.json` with the CLI wheel's expected SHA-256).

Deploy with `deploy/windows/install-worker.ps1` from elevated AMD64 PowerShell. The installer parses `-Python` safely (an existing executable path with spaces stays intact; `py -3.12` is split into executable and argument), rejects non-AMD64 or non-3.12 Python, and requires the wheelhouse `manifest.json`. It verifies every listed wheel's SHA-256 and that no unlisted wheel is present before installing; the CLI wheel is installed at the manifest-pinned hash. It clears ambient `PIP_*`/pip config and runs pip with `--isolated --no-index --find-links <wheelhouse> --only-binary=:all: --require-hashes --no-deps`, followed by `pip check`, import check, and a fresh-shell check that `worker` and `comex-worker` resolve from the selected Python `Scripts` directory and print exactly `worker 0.1.0`. It adds `Scripts` to the machine `PATH` if absent and sets machine `COMEX_WORKER_WHEELHOUSE` to the approved wheelhouse path.

Protect the local wheelhouse because it is trusted input to both install and worker runtime; restrict writes to Administrators and SYSTEM, for example:

    icacls C:\ComEx\wheelhouse /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-545:(OI)(CI)RX"

## Worker runtime handoff (offline init)

`worker init --apply` builds the shared runtime venv from one approved source selected by `COMEX_WORKER_WHEELHOUSE` (a local directory; it takes precedence when both are set) or `COMEX_WORKER_INDEX_URL` (an approved HTTPS internal index; public package hosts and embedded credentials are rejected). Both installers set machine `COMEX_WORKER_WHEELHOUSE` to the wheelhouse they installed from. The runtime builder clears `PIP_*`, sets `PIP_CONFIG_FILE` to the OS null device, and invokes pip with `--isolated --require-hashes --only-binary=:all:` plus either `--no-index --find-links <wheelhouse>` or `--index-url <approved index>`, so ambient pip config or environment cannot add a source and there is no public fallback.

`worker init --apply` checks platform, ODBC, CA bundle and network policy, sends the anonymous preflight, and may create the base root and `locks/root.lock` with its ACL before building the release. A missing, mismatched, or tampered wheel, a missing wheelhouse, or an unapproved source fails with `E_RUNTIME_BUILD_FAILED` before instance files or configuration are written and before any service is registered, leaving existing releases and instance configuration intact. Open a fresh elevated shell to pick up a newly written machine `COMEX_WORKER_WHEELHOUSE` or `PATH`; confirm with `$env:COMEX_WORKER_WHEELHOUSE`.

## pip trust/proxy and endpoint control

- pip verifies HTTPS certificates by default. pip 24.2+ (CPython 3.12.5 and newer bundle pip 24.2 or newer) uses the Windows system trust store in addition to certifi for Python 3.10+; pre-24.2 pip trusts only its bundled certifi store unless `PIP_CERT` or pip.ini supplies an approved CA bundle. Record `py -3.12 -VV` and `py -3.12 -m pip --version` on the host. `PIP_TRUSTED_HOST`/`--trusted-host` disables certificate verification for that host and must not be used; use the system trust store on pip 24.2+, or `PIP_CERT`/pip.ini for direct pip use outside these installers.
- The CLI installers and `VenvRuntimeBuilder` deliberately ignore ambient pip configuration and `PIP_*` variables (including `PIP_CERT`, `PIP_PROXY`, `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `PIP_FIND_LINKS`): pip runs with `--isolated`, with `PIP_CONFIG_FILE` at the OS null device, and with only the approved wheelhouse or `COMEX_WORKER_INDEX_URL` as a source. On a restricted network, install the CLI from the approved wheelhouse (offline, no pip TLS) and prefer a wheelhouse for the worker runtime. If the worker runtime uses `COMEX_WORKER_INDEX_URL`, trust the internal index through the system store on pip 24.2+; on older pip use an offline wheelhouse because ambient `PIP_CERT`/pip.ini are not honored by the builder. `PIP_INDEX_URL`/`PIP_TRUSTED_HOST` never select the CLI or worker source.
- The public installer's GitHub download uses PowerShell `Invoke-WebRequest` with TLS 1.2 configured, so it uses the OS/.NET proxy and Windows certificate trust, not `PIP_*` settings. PowerShell 7 ignores the script's TLS 1.2 setting; verify the effective protocol, proxy, and trust for GitHub release assets on the host.
- pip option facts: `--require-hashes` requires every pin and hash; `--only-binary=:all:` rejects source builds; `--no-index` ignores package indexes, but config `find-links`/`PIP_FIND_LINKS` are not indexes and are still consulted under `--no-index` (`--isolated` alone still loads `PIP_CONFIG_FILE`). That is why the installers neutralize ambient values; missing or mismatched wheels fail before any package is installed.
- The fixed worker endpoint/CA policy is separate from pip: configure the approved CA bundle and network mode in `worker init`; the endpoint allowlist cannot be overridden.

## Fresh shell checks

Run on the host in a new PowerShell process after installation:

    py -3.12 -VV
    py -3.12 -m pip --version
    py -3.12 -m pip config debug
    Get-ChildItem Env:PIP*
    where.exe worker
    where.exe comex-worker
    worker --version
    comex-worker --version
    py -3.12 -m comex_worker_cli --version

Both console scripts must resolve from the selected Python `Scripts` directory (no earlier shadow) and print exactly `worker 0.1.0`; the module invocation must also print `worker 0.1.0`. The `pip config debug` output and `PIP*` listing are diagnostic records; the installers neutralize ambient values for their own pip runs. The wheelhouse build and install scripts are tests-covered where possible; site network/proxy validation remains staging evidence.
