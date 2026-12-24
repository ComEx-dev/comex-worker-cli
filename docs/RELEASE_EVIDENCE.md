# Release evidence and remaining gaps (W21)

## What CI proves

.github/workflows/ci.yml runs the offline suite on Linux, builds the production wheel and verifies exclusion/hash proofs, writes redacted offline evidence, and uploads artifacts. .github/workflows/windows-acceptance.yml runs pytest -m windows on a real Windows runner (DPAPI, ACLs, Job Object child tree termination, SCM read-only, service host subclass, TaskHandler construction under Windows spawn, import safety and listener pickling) and records redacted evidence. .github/workflows/staging.yml runs scripts/staging_queue_acceptance.py against the staging environment (manual dispatch only). .github/workflows/release.yml builds/verifies/releases a tag wheel.

Evidence format (scripts/record_release_evidence.py): OS/platform/machine, Python version, identity class, started/ended UTC, command, pass/fail and return code, pinned package versions, redacted stdout/stderr tails. Gateway logs use compose service name comex-conductor-worker-edge or worker-edge; never paste raw secrets.

## Recorded evidence (GitHub Actions, 2026-12-24)

- Linux CI: [run 51553452560](https://github.com/ComEx-dev/comex-worker-cli/actions/runs/51553452560), success, 2026-12-24T09:15:26Z-09:16:19Z. CPython 3.12.16, x86_64 Linux, identity standard_user. Offline suite 91 passed / 7 deselected; production wheel built and verified; redacted release-evidence.json passed=true, returncode=0, rollback_proof=true. Artifact: production-wheel-and-evidence.
- Windows acceptance: [run 51553479926](https://github.com/ComEx-dev/comex-worker-cli/actions/runs/51553479926), success, 2026-12-24T09:15:30Z-09:16:04Z. Windows-2025Server-10.0.26100-SP0, CPython 3.12.10, hosted-runner elevated identity, 6 passed / 92 deselected. Scenarios: DPAPI machine-scope roundtrip and tamper rejection; ACL restrict/grant/revoke; Job Object child-tree termination; SCM read-only query; TaskHandler spawn import/pickle/listener; ServiceHost subclass. windows-evidence.json passed=true, returncode=0, rollback_proof=false. Artifact: windows-evidence.
- Staging acceptance (isolated staging queue): [run 51553521459](https://github.com/ComEx-dev/comex-worker-cli/actions/runs/51553521459), failure, 2026-12-24T09:15:50Z-09:15:56Z, mode run, input worker_id=win-sql-01. The staging environment had no secrets; the job exited 2 with "COMEX_STAGING_CONTROL_URL and COMEX_STAGING_DAGSTER_PASSWORD are required". No staging check ran and no production queue was touched.
- Staging acceptance (owner-approved controlled production window; no isolated staging stack): [run 51559280948](https://github.com/ComEx-dev/comex-worker-cli/actions/runs/51559280948), success, 2026-12-24T09:49:53Z-09:50:17Z, mode=run, worker win-sql-01. Preflight: 0 active workflows, 0 queued messages. A temporary cloudflared quick tunnel exposed control:8083 (Basic realm Dagster) to the GitHub-hosted runner; staging secrets were set 09:49:41Z-09:49:43Z; the window ended 09:51:00Z. Secrets were removed and the tunnel stopped immediately after; the endpoint returned 530 and the staging secret list was empty. Result: request_id 4a89f4f1-0243-4670-94f0-acc394d23369, workflow_id 73a21d32-02b9-487a-b7aa-cc71530a3b4a, completed_worker win-sql-01, elapsed 3.241s. Conductor workflow COMPLETED at 09:50:13.120Z; task 00c2e3d3-eea9-4a9c-8f12-71fb9b1dd513 (comex_sql_probe) COMPLETED on win-sql-01; gateway POST /api/tasks/update-v2 returned 204 at 09:50:13Z. The script's started_utc field (09:50:14Z) is stamped after the wait; use the Conductor endTime. This run was not isolated staging and proves only one completion on win-sql-01; it does not prove peer takeover, retry timing, concurrency, rotation or SQL failure classes.
- First push runs failed before fix 434acf0: pytest --basetemp=.tmp/pytest required the gitignored .tmp directory, absent in clean clones (CI 51553096523 and Windows 51553106767). Dropping --basetemp made the re-runs above green.

## Remaining gaps

- W02: approved Zscaler forwarding mode identification and service-identity cold boot/sign-out/reconnect checks; browser/redirect/TLS behavior at the real gateway.
- W03: server-owner agreement on single-attempt lost poll/update reconciliation policy. One single-worker timing was measured (3.241s, run 51559280948); fault-injection and reconciliation timing remain offline-only.
- W04: explicit stop-during-startup, stop-during-SQL, output-silence and no-second-instance-kill verification. Offline stop/timeout/Job-tree/v2-handoff tests and the Windows Job Object test pass, but those exact scenarios are not directly exercised.
- W05: real Windows SCM install, reboot without login, failure classes, recovery schedule and clean reinstall under a dedicated service account. The hosted runner proves import, SCM read-only queries and TaskHandler spawn, not service lifecycle.
- W07: SQL Server TLS/login/FQDN/read-only probe under the real service identity.
- W08: ACL denial for ordinary users on the actual service tree and account-rotation grant removal. The hosted runner proves only DACL restrict/grant/revoke on one file.
- W09: Event Viewer and real log sinks with real SDK errors; offline tests cover allowlisted events and sanitization on disk/stdout/JSON/export.
- W10: repeatable unattended run using available real service credentials. Offline --no-input, missing-input and password-file tests pass.
- W13: clean restricted-network install from the approved wheelhouse and proxy/trust behavior.
- W19: real network/SQL failure classification under the service identity.
- W21: isolated staging acceptance and the no-production-queue condition. Windows evidence JSON and single-worker controlled production-window run 51559280948 are recorded, but that run used the production queue under an explicit owner exception; an isolated staging stack remains unbuilt.
- W22/W23: rotation/revocation, peer takeover, redelivery/retry timing and measured concurrency. One completion by win-sql-01 is proven in run 51559280948; no peer worker exists.
- W24: queue-scope proof that only workers approved for the same logical target share the queue; a single-worker completion does not prove isolation and deployment evidence depends on W22/W23.
- W28: measured idle/busy polling cost with one and several workers and queue-wide alert thresholds.
- W29: Docker CLI behavior against the deployed Windows Docker version.

Current staging state: the `staging` environment secrets were removed and the temporary tunnel stopped after run 51559280948; no isolated staging Conductor or staging worker peer exists. Rerunning requires a reachable isolated staging control endpoint, credential and worker, or a new explicit owner-approved controlled window. Policy remains isolated staging first; a production-queue run is an explicit owner exception and must not be recorded as isolated staging evidence. Never leave temporary exposure or secrets behind.

Evidence artifacts were downloaded under .tmp (gitignored) for review; GitHub Actions retains the authoritative artifacts for runs 51553452560 and 51553479926 and the log for run 51559280948. Evidence JSON is redacted by scripts/record_release_evidence.py.

## Pin record

Tested in CI: Linux CPython 3.12.16, Windows CPython 3.12.10; local CPython 3.12.14. conductor-python 2.1.0, pyodbc 5.5.0, httpx 0.29.0, pywin32 pinned 312 (Windows-only), pytest 9.2.0. Worker runtime source revision is recorded in the wheel release_manifest.json and checksummed in CI. Unsupported combinations: non-x64 Windows, non-3.12 Python, non-ODBC-18 drivers, non-Windows hosts for mutating commands, non-HTTP/1.1 gateway responses.
