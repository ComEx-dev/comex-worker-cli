# Release evidence and remaining gaps (W21)

## What CI proves

.github/workflows/ci.yml runs the offline suite on Linux, builds the production wheel and verifies exclusion/hash proofs, writes redacted offline evidence, and uploads artifacts. .github/workflows/windows-acceptance.yml runs pytest -m windows on a real Windows runner (DPAPI, ACLs, Job Object child tree termination, SCM read-only, service host subclass, TaskHandler construction under Windows spawn, import safety and listener pickling) and records redacted evidence. .github/workflows/staging.yml runs scripts/staging_queue_acceptance.py against the staging environment (manual dispatch only). .github/workflows/release.yml builds/verifies/releases a tag wheel.

Evidence format (scripts/record_release_evidence.py): OS/platform/machine, Python version, identity class, started/ended UTC, command, pass/fail and return code, pinned package versions, redacted stdout/stderr tails. Gateway logs use compose service name comex-conductor-worker-edge or worker-edge; never paste raw secrets.

## Recorded evidence (local implementation run)

- Offline suite in this checkout (Linux, CPython 3.12, simulated System boundary) passes: see tests and final report. Production wheel build/verify passes and rejects test targets.
- No real Windows host, staging gateway/Conductor, SQL Server, Zscaler or VPS was available in this run; the following acceptance evidence remains to collect:
  - W02: approved Zscaler forwarding mode identification and service-identity cold boot/sign-out/reconnect checks; browser/redirect/TLS behavior at the real gateway.
  - W03: server-owner agreement on single-attempt lost poll/update reconciliation policy and measured staging timings.
  - W05/W07/W08/W09: real Windows SCM install/reboot/recovery under a dedicated account, SQL Server TLS/login/FQDN under service identity, ACL denial for ordinary users, Event Viewer/log sinks with real SDK errors.
  - W13: clean restricted-network install from the approved wheelhouse and proxy/trust behavior.
  - W19: real network/SQL failure classification under the service identity.
  - W21: Windows release-runner evidence JSON and staging checks.
  - W22/W23: gateway scope/rotation/revocation and shared-queue takeover/redelivery measurements.
  - W28: measured idle/busy polling cost with one and several workers and queue-wide alert thresholds.
  - W29: Docker CLI behavior against the deployed Windows Docker version.

## Pin record

Tested locally: CPython 3.12.14, conductor-python 2.1.0, pyodbc 5.5.0, httpx 0.29.0, pywin32 pinned 312 (Windows-only), pytest 9.2.0. Worker runtime source revision is recorded in the wheel release_manifest.json and checksummed in CI. Unsupported combinations: non-x64 Windows, non-3.12 Python, non-ODBC-18 drivers, non-Windows hosts for mutating commands, non-HTTP/1.1 gateway responses.
