# Network policy, retries and diagnostics

## Approved route policy (W02)

Both CLI network checks and the service child build clients from one NetworkPolicy (network.py): fixed endpoint https://worker.hecvncomex.com/api, approved CA bundle, HTTP/1.1 only, redirects disabled, proxy resolution shared, trust_env disabled, TLS verification on. A separate TLS context is created from the CA file with check_hostname and CERT_REQUIRED; verify=False is never used.

Forwarding modes (config network.mode):
- system: resolve the OS proxy settings (urllib proxy settings; honours no_proxy for the fixed host) and pass the resulting http(s) proxy explicitly;
- explicit: one approved http(s) proxy URL without embedded credentials;
- none: direct connection.

The exact approved Zscaler forwarding mode is site-specific: identify it in staging under the service identity (cold boot before sign-in, sign-out, reconnect) and configure the matching mode. Until that site evidence exists, this remains an open verification gap; the code enforces the same policy on creation and reset (SDK RESTClientObject patched in sdk_policy.py, _reset_connection rebuilds with the same policy). Redirect responses, browser challenges/HTML block pages, bad HTTP versions, proxy 407 and wrong realms fail with distinct sanitized classes; no request is sent to a redirect target.

## Retry/replay layers (W03)

Layers that exist and their policy:
1. HTTPX transport: retries=0.
2. SDK RESTClientObject: replaced by PolicyRestClient with a single attempt for every request; protocol/timeout errors reset the connection for future requests and raise, never replay. No automatic response replay.
3. SDK TaskRunner: default update-v2 retry loop (4 attempts with 10/20/30 s sleeps) is replaced by PolicyTaskRunner: exactly one update-v2 attempt per completed task; no v1 fallback replay. Poll loop continues on new polls with SDK backoff (generic poll failure cap 120 s; auth failures <=60 s); each poll is a new bounded request, not a replay.
4. Gateway: proxy_next_upstream off; allowed routes only.

Bounded policy (agreed with the server owner 2026-12-25, issue #13): poll request timeout 30 s client-side (connect 5 s), update attempt single with the same timeout, SQL connect timeout 10 s, statement timeout 30 s. Task attempt timeout 90 s, response timeout 75 s, retryCount 1 with 15 s fixed delay (worst-case task activity 195 s), workflow hard stop 300 s. A lost poll response or lost update acknowledgement is ambiguous: no replay; task result reconciliation relies on server response timeout/retry and task/request IDs. A retry may execute the read-only probe again with the same request_id; the server owner confirmed late/duplicate update-v2 for the same task cannot corrupt the result. Tests in tests/test_runtime_worker.py inject lost poll response, lost update acknowledgement and repeated 503s and record one attempt, elapsed/category events and no duplicate update. Controlled-window staging fault-injection timing is tracked under W21/W23 (see docs/RELEASE_EVIDENCE.md).

## Doctor/validation (W19)

- validate is offline (zero network requests).
- doctor makes at most one anonymous preflight GET plus, only when the caller is measured under the configured service account, one bounded read-only SQL probe. It never sends an authenticated queue poll.
- Individual checks report name, status, evidence label (measured/stale/unavailable), duration_ms, cause code, owner and retryable. Total deadline is enforced across checks; exhausted deadline fails the remaining check as total_deadline_exceeded.
- Simulated DNS failure, proxy 407, redirect, HTML block page, unexpected realm, TLS fault, timeout, 429 and 5xx produce distinguishable sanitized outcomes without headers/bodies. Service context is accepted only from the real process identity matching the configured account, never from an environment marker.
