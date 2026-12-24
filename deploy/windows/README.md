# Windows deployment

Public releases: run `install.ps1` from the latest GitHub release on x64 CPython 3.12 in an elevated PowerShell; see `docs/INSTALLATION.md`.

1. Place the pinned wheels from `scripts/build_wheelhouse.py` and `comex-worker-cli-0.1.0-py3-none-any.whl` in one approved wheelhouse. No public index is contacted.
2. Run `deploy/windows/install-worker.ps1` from an elevated PowerShell on x64 CPython 3.12.
3. Configure the approved corporate route/CA first: `worker init ... --apply`, then `worker auth ... --apply` without any authenticated poll, then `worker run ... --apply`.
4. The service host is the pywin32 `pythonservice.exe` from the CLI environment (a venv CLI stages it and the runtime DLLs into `<venv>\Scripts`); generated `worker_service.py` is per-instance and hash-checked.
5. Service account is a dedicated non-admin account granted `SeServiceLogonRight` ("Log on as a service") before start; gMSA names ending in `$` require no password. Gateway credentials and SQL integrated authentication stay separate.
