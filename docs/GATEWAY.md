# Gateway, VPS identity and release acceptance (W21/W22/W23)

## Gateway configuration

deploy/gateway contains the hardened Nginx edge (same three routes only: GET poll, POST update-v2, POST tasks; other paths 404, methods 405; Basic realm ComEx worker; Authorization headers stripped; HTTP/1.1 upstream; proxy_next_upstream off; body limit 128 KiB; access log with UTC timestamp, remote user, method, uri, status, request time only). Compose validates with docker compose -f deploy/gateway/compose.yaml config; it joins the external network comex-conductor-edge (override with COMEX_EDGE_NETWORK) on which the Conductor service is reachable by the alias engine. worker.htpasswd is mounted read-only and must never be committed.

## Queue scope (W24)

One logical target is one gateway deployment, task type comex_sql_probe and one SQL Server host/database. Every worker identity in worker.htpasswd shares that one queue and must target that logical target; a second SQL target requires an approved separate Conductor task type/route/queue (separate edge deployment or route), never a shared queue. The CLI pins one SQL target and the fixed task type and does not route or multiplex. Queue-scope peer-isolation proof (a worker credential cannot claim tasks outside its logical target/queue) remains staging evidence under W22/W23.

## VPS identity/rotation (W22)

- Keep admin.htpasswd, dagster.htpasswd and worker.htpasswd under separate ownership/permissions; worker.htpasswd root:nginx 0640, not world-readable.
- Add/rotate with deploy/vps/rotate-worker.sh <worker-id> reading password from stdin (htpasswd -B -C 10 -i, no -c), chmod 0640, nginx -t and reload. Nginx reads htpasswd per request; no container recreate needed.
- Password maximum is 72 ASCII bytes (bcrypt boundary; tested by CLI validation). Identity scope: confirm at the gateway/trusted backend that a worker credential cannot claim/report tasks outside its intended logical target/queue; verify Basic username == worker_id correlation.
- Rotation: change one user's password/revoke only that line, keep at least one valid worker user, confirm Nginx still serves peers and that removal reaches the running container on the next request. Old SQL grants removed only when not shared.
- Staging evidence state: one completion by win-sql-01 was proven in owner-approved production-window run 51559280948 (2026-12-24, request_id 4a89f4f1-0243-4670-94f0-acc394d23369, workflow_id 73a21d32-02b9-487a-b7aa-cc71530a3b4a, 3.241s). The two-worker identity check, revoke/rotate-while-peer-healthy, hash-file permissions and log checks remain open; no staging worker peer is deployed.

## Shared-queue acceptance harness (W23)

scripts/staging_queue_acceptance.py uses the control gateway (Dagster port 8083, Basic auth user dagster + COMEX_STAGING_DAGSTER_PASSWORD from staging environment) to start comex_sql_check workflows and inspect completed task worker IDs via includeTasks=true. Modes: run (verify one completion by expected worker; a peer completion never certifies a different expected worker), batch, guided-takeover (prompt operator to disable worker, verify peer takeover and actual retry timing, then re-enable and verify expected worker). Use only an isolated staging queue; a production-queue run requires explicit owner approval and must be recorded as an exception (run 51559280948 was such an exception; temporary exposure and secrets were removed at window end). Output is sanitized JSON evidence.

Gateway log lookup: locate by Compose service/container name (deploy gateway container comex-conductor-worker-edge; infrastructure stack service worker-edge) with docker logs --since; match UTC timestamps and worker id. Logs never contain headers or bodies.
