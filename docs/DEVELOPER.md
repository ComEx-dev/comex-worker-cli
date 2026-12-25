# Developer guide

## Layout

    src/comex_worker_cli/
      cli.py, command_catalog.py      command surface + machine-readable contract
      ops_*.py                        plan/apply operations (init/auth/run/runtime/secrets/status/doctor)
      config.py, sql.py, probe.py     typed config, validated ODBC target, fixed probe contract
      network.py, sdk_policy.py       approved HTTP policy + single-attempt SDK patches
      runtime_worker.py               hardened child entry (poll/update observer, probe, shutdown)
      supervisor.py, service_host.py  Windows service child containment/log pump/failure policy
      credentials.py, runtime_releases.py  atomic generation pair + immutable releases
      logging_safe.py, health.py, diagnostics.py, docker_checks.py
      windows/                        real DPAPI/ACL/SCM/Job/System implementations
      runtime_assets/                 bundled worker.py, hashed dependencies lock
      schemas/                        probe input/output JSON schemas
    tests/                            offline suite + tests/fakes.py
    tests/test_portable_cli.py        non-Windows read-only boundary and CLI behavior
    tests/test_e2e_install.py         real wheel/venv install and installed CLI commands
    tests/test_windows_markers.py     real Windows-only tests (-m windows)
    tests/staging/                    staging-marked queue test (-m staging)
    scripts/                          release build, wheelhouse, evidence, staging acceptance
    deploy/                           gateway nginx/compose, VPS rotation, Windows install
    docs/, docs/agents/               reference docs and issue-tracker conventions

## Offline simulation without credentials, elevation or production access

Run one simulated task through the real SDK transport policy and worker runtime against an in-memory gateway and fake SQL adapter:

    PYTHONPATH=src:tests .venv/bin/python -m pytest -q tests/test_runtime_worker.py::test_offline_task_simulation_one_task_no_credentials_or_network

The fake gateway is `tests/test_runtime_worker.py` (`httpx.MockTransport`); the fake SQL adapter implements `run_probe`; `tests/fakes.py` holds `FakeSystem`/`FakeSCM`/`FakeProtector`/`FakeRuntimeBuilder`. Production builds reject these test targets. `tests/test_network.py` proves queued tasks stay untouched by init/auth/diagnostics; `tests/test_runtime_worker.py` proves v2 handoff, lost poll/update acknowledgements and terminal validation.

## Safe operations and privilege matrix

| Operation | Mutates | Apply/elevation | Network |
| --- | --- | --- | --- |
| `run status`, `status --all`, `validate`, `doctor --offline`, `docker`, `export`, `runtime list`, `commands`, `completion` | no | no | none |
| `plan <mutation>` | no | no | none |
| `doctor` | no | no | one anonymous preflight (+ SQL probe only under measured service identity) |
| `init`, `auth`, `run install/start/stop/restart/disable/enable/uninstall/rotate-account/reset-failures`, `runtime rollback/prune`, `secrets remove` | yes (with `--apply`) | elevation required for apply | init/auth: one anonymous preflight; no authenticated queue poll |
| `run logs` | no | no | none |

Non-admin agents can inspect sanitized status, validation, diagnostics, bounded logs and plans. Mutations without `--apply` return a plan; forced ownership takeover is refused. Passwords come only from hidden prompt, `--password-stdin` or a private `--password-file`/`--account-password-file` reference; `--no-input` fails closed. Prefer gMSA accounts (`$` suffix), which need no password.

On Linux/macOS the non-Windows `System` boundary supports read-only discovery, validation, diagnostics, Docker checks, exports, logs and plans. Host mutations (`init`, `auth`, `run`, `runtime rollback/prune`, `secrets remove`) require x64 Windows and fail closed with `E_NOT_WINDOWS`; DPAPI, ACLs and SCM are unchanged.

## Tests and CI

- Offline suite: `PYTHONPATH=src:tests .venv/bin/python -m pytest -q -m "not windows and not staging"`.
- Windows: `python -m pytest -q -m windows` on a real x64 Windows host (DPAPI, ACL, Job Object, SCM read, service host, `TaskHandler` spawn import/listener pickling).
- Staging: `python -m pytest -q -m staging` or `scripts/staging_queue_acceptance.py` against an isolated staging queue/approved window. No production queue.
- Install e2e: `COMEX_E2E=1 PYTHONPATH=src:tests .venv/bin/python -m pytest -q tests/test_e2e_install.py`. It builds the wheel, builds a host wheelhouse from `requirements-cli.lock` and the built CLI wheel through an approved `--index-url` (override with `COMEX_E2E_INDEX_URL`), creates a fresh venv, installs with `--no-index --require-hashes`, and runs the installed `worker`/`comex-worker` commands. It needs network to the approved index to download pinned wheels unless `COMEX_E2E_WHEELHOUSE` points to an existing wheelhouse.
- Build: `python scripts/build_release.py --out-dir dist`. Evidence: `scripts/record_release_evidence.py`.

### Native Windows verification with no package index

Use Windows x64 and CPython 3.12. Obtain `wheelhouse.zip` and `SHA256SUMS` from a pinned project release (see [Installation](INSTALLATION.md)), or use an approved site wheelhouse. For a release archive, compare `Get-FileHash .\wheelhouse.zip -Algorithm SHA256` with its entry in `SHA256SUMS` before extraction. Put only dependency wheels in `$deps`. Exclude `comex_worker_cli-*.whl`: the install test builds and hash-checks its own wheel from the checkout.

From the repository root in PowerShell, with `$deps` set to that local directory and no existing `.venv`:

```powershell
& (uv python find --offline 3.12) -m venv .venv
$python = '.\.venv\Scripts\python.exe'
$env:PIP_CONFIG_FILE = 'nul'
& $python -m pip --isolated install --disable-pip-version-check --no-index --find-links $deps `
    --only-binary=:all: --require-hashes --no-deps `
    -r requirements-cli.lock -r src/comex_worker_cli/runtime_assets/requirements-worker.lock
& $python -m pip check
```

Stop if a command fails. The release wheelhouse does not include pytest. Use pytest and its dependencies from the approved offline test-tool source; do not fall back to a public package index. No editable install or build backend is needed for these checks.

```powershell
$env:PYTHONPATH = 'src;tests'
& $python -m pytest -q -m 'not windows and not staging'
$env:COMEX_E2E_WHEELHOUSE = $deps
& $python -m pytest -q tests/test_e2e_install.py
```

Use LF lock files for the wheel build. If Bash is on `PATH`, use Git Bash rather than the WSL launcher for the completion syntax check.

## Agent discovery

`worker commands --json` returns the versioned command catalog: global options, paths, mutating/apply/elevation flags, option inputs, examples, exit codes, result schema, security defaults and fixture commands. `worker completion powershell` / `bash` / `zsh` / `fish` emit completions. PowerShell exit codes: `worker run status --json | Out-Host; $code = $LASTEXITCODE; if ($code -ne 0) { exit $code }`. A separate agent server or new-task template is unnecessary for this stable local CLI; catalog/catalog tests keep it discoverable.
