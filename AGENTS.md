# AGENTS

Implementation home `comex-worker-cli`. Design: `docs/design.md`.

## Run
- Setup: `uv venv --python 3.12 .venv`; `uv pip install --python .venv/bin/python -e ".[dev,worker]"`
- Tests: `PYTHONPATH=src:tests .venv/bin/python -m pytest -q` (path = single; Windows = `-m windows`; staging = `-m staging`)
- Build: `.venv/bin/python scripts/build_release.py --out-dir dist`
- Ship: `scripts/record_release_evidence.py`; see `docs/RELEASE_EVIDENCE.md`

## Read if touching
- CLI/contract/catalog → `docs/command-contract.md`; `docs/DEVELOPER.md`. Sync `cli.py`, `command_catalog.py`, parser test, contract. Mutations: plan branch + `--apply` branch.
- Auth/credentials/ACL/logs/DPAPI → `docs/SECURITY.md`; `docs/UPGRADES.md`. Versioned DPAPI pair + pointer. No secrets in argv/logs/exports/task payload/docs. Allowlist events; suppress raw HTTP/SDK/SQL/child output.
- Network/runtime/retries/SQL → `docs/NETWORK.md`; `docs/TASK_CONTRACT.md`. Fixed allowlist in `limits.py`; fixed read-only probe; no replay ambiguous poll/update.
- Service/health/inventory/Docker/logs → `docs/LIFECYCLE.md`; `docs/LOGS_METRICS.md`. Ownership before every mutation. Disabled → enable first. Uninstall keeps files. Default removal never deletes shared root.
- Packaging/install/gateway/CI → `docs/INSTALLATION.md`; `docs/GATEWAY.md`. Hashed locks mandatory; no public fallback; lock changes only with release.
- Issues/labels/domain → `docs/agents/issue-tracker.md`; `docs/agents/triage-labels.md`; `GLOSSARY.md`. Triage labels: `needs-triage` maintainer evaluates; `needs-info` await reporter; `ready-for-agent` AFK agent starts; `ready-for-human` human implements; `wontfix` not actioned. `/wayfinder`: `wayfinder:map` map issue; `wayfinder:<research|prototype|grilling|task>` child ticket type.

## Rules
- No real secrets/passwords/tokens/htpasswd/task payloads in repo/docs; synthetic markers only.
- Windows code under `windows/` behind `System`; Linux tests use `tests/fakes.py`; never weaken prod checks for fakes; real Windows = `-m windows`.
- Wheel excludes `tests/`, `fakes`, `devtools`, test targets; `build_release.py` verifies.
- No network in validate/plan/status `--all`/docker; no authenticated queue poll in CLI diagnostics/auth.
- Prose: terse; drop grammar. Code: no comments to explain confusing code — rename/clarify instead.
- Pre-commit: `git diff --check`; offline suite; wheel build if packaging/assets changed; `gitleaks git -v` if present (zero findings; never paste raw). No hooks/CI/tools without approval.
- Doc links resolve in-repo; external sources use pinned links in `docs/design.md`.
