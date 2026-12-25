# Windows deployment

Public releases: run `install.ps1` from the latest GitHub release on x64 CPython 3.12 in an elevated PowerShell; see `docs/INSTALLATION.md`. The installer preserves the approved wheelhouse at `%ProgramFiles%\ComEx\wheelhouse`, sets machine `COMEX_WORKER_WHEELHOUSE`, adds the selected Python `Scripts` directory to machine `PATH`, and verifies `worker` and `comex-worker` in a fresh PowerShell process.

1. Build an approved wheelhouse with `scripts/build_wheelhouse.py --index-url <approved-index-url> --wheel dist/comex_worker_cli-0.1.0-py3-none-any.whl --out C:\ComEx\wheelhouse`. The directory carries `manifest.json` with expected SHA-256 values for every wheel including the CLI wheel, and no public index is contacted during install.
2. Restrict write access to Administrators and SYSTEM on the wheelhouse (see `docs/INSTALLATION.md`). Run `deploy/windows/install-worker.ps1` from an elevated PowerShell on x64 CPython 3.12; it verifies the manifest and wheel hashes before installing and sets machine `COMEX_WORKER_WHEELHOUSE`.
3. Configure the approved corporate route/CA first: `worker init ... --apply`, then `worker auth ... --apply` without any authenticated poll, then `worker run ... --apply`.
4. The service host is the pywin32 `pythonservice.exe` from the CLI environment (a venv CLI stages it and the runtime DLLs into `<venv>\Scripts`); generated `worker_service.py` is per-instance and hash-checked.
5. Service account is a dedicated non-admin account granted `SeServiceLogonRight` ("Log on as a service") before start; gMSA names ending in `$` require no password. Gateway credentials and SQL integrated authentication stay separate.
