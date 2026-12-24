# AGENTS.md

Implementation and design record for `comex-worker-cli`: the `worker` CLI that manages ComEx Conductor OSS workers on approved Windows x64 hosts. This repository is the implementation home; the design record remains in `docs/design.md`.

## Start here

- Run from this checkout with `uv venv --python 3.12 .venv` and `uv pip install --python .venv/bin/python -e ".[dev,worker]"`.
- Offline suite: `PYTHONPATH=src:tests .venv/bin/python -m pytest -q`. Single file: add the path. Windows-only tests: `-m windows` on a real Windows host. Staging tests stay skipped without staging credentials.
- Build production wheel: `.venv/bin/python scripts/build_release.py --out-dir dist`. It rejects test targets/fakes/devtools and proves worker source, locks and allowlist shipped.
- Ready to ship? Run `scripts/record_release_evidence.py` and follow `docs/RELEASE_EVIDENCE.md`.

## Branches

- **Changing the CLI contract or adding a command**: read `docs/command-contract.md` and `docs/DEVELOPER.md`. Keep `cli.py`, `command_catalog.py`, the parser/catalog test, and `docs/command-contract.md` in sync. Every mutating command needs a side-effect-free plan branch and an explicit `--apply` apply branch.
- **Touching auth, credentials, ACLs, logging or DPAPI**: read `docs/SECURITY.md` and `docs/UPGRADES.md` first. Credentials are versioned DPAPI records behind an atomic pointer; secrets never enter argv, logs, exports, task payloads or docs. All events go through the allowlist in `logging_safe.py`; raw HTTP/SDK/SQL/child output is suppressed.
- **Touching network, runtime worker, retries or SQL**: read `docs/NETWORK.md` and `docs/TASK_CONTRACT.md`. The fixed allowlist in `limits.py` (gateway URL, task type, ODBC 18 driver, realm) is not configurable. Only the fixed read-only probe SQL exists; no replay on ambiguous poll/update requests.
- **Touching service lifecycle, health, inventory, Docker or logs**: read `docs/LIFECYCLE.md` and `docs/LOGS_METRICS.md`. Validate ownership before every mutation; disabled services require explicit enable; uninstall keeps files; removing the default instance must never remove the shared root.
- **Packaging, install scripts, gateway/VPS/CI**: read `docs/INSTALLATION.md` and `docs/GATEWAY.md`. Hashed locks are mandatory; no public package fallback; `requirements-cli.lock` and `runtime_assets/requirements-worker.lock` change only with the release process.
- **Issue tracker and triage**: GitHub Issues via `gh`; conventions in `docs/agents/issue-tracker.md` and labels in `docs/agents/triage-labels.md`. Domain vocabulary is in `GLOSSARY.md`.

## Hard rules

- Never commit real credentials, passwords, tokens, htpasswd files or production task payloads. Tests use synthetic markers only.
- Windows-only code lives under `windows/` behind the `System` boundary. Linux tests use `tests/fakes.py`; do not weaken production checks to make a fake pass. Real Windows behavior is covered by `pytest -m windows`.
- Production artifacts must not include `tests/`, `fakes`, `devtools`, `scripts/staging_acceptance` or test targets. `scripts/build_release.py` verifies this.
- Do not add network calls to `validate`, `plan`, `--all` inventory or `docker`. Authenticated queue polls are never sent by CLI diagnostics or auth.
- Pre-commit: `git diff --check`; run the offline suite; run `scripts/build_release.py` when packaging/assets change; `gitleaks git -v` when available (zero findings; never paste raw findings). Do not install hooks/CI/tools without approval.
- Public docs must not link to files that do not exist in this repository; use the pinned commit links in `docs/design.md` for external sources.
