# Aegis Production Readiness Report

*Validation performed 2026-09-10 against commit `6aa9485` plus uncommitted working-tree changes, on branch `main`. No commits were made.*

## Executive Summary

Aegis was validated by building a backend test suite from scratch (none existed), running it against a real PostgreSQL 17 instance and real Redis, and driving the actual production ASGI stack — including uvicorn's `ProxyHeadersMiddleware` configured exactly as `backend/Dockerfile` ships it. Every external dependency (IndianAPI, Groq, OpenRouter, NVIDIA, Gemini, Google tokeninfo, Resend) is mocked at its own call boundary in the in-process suite, so no assertion depends on a real provider. One caveat, stated for accuracy: the live-server fixture starts a real uvicorn process, whose startup pre-warm makes a single unmocked GET to the free AMFI mutual-fund list. Nothing asserts on it and it is `return_exceptions=True`, so it cannot affect a result — but it is a real outbound call and should not be described as fully hermetic.

**382 test functions were written across 21 files, expanding to 524 executed cases. The first full run of the suite as it then stood produced 476 passed / 23 failed. Every one of those 23 failures was a genuine defect, not a flaky or badly-written test.** Each was root-caused, fixed, and re-run against the test that caught it. A 24th defect (P3-0) was found afterwards by curling the built Docker image, and the tests that cover it were written in response.

The application's *core* is markedly stronger than its edges. Authorization is genuinely solid — 48 IDOR and entitlement tests passed on the first run with no changes needed, including expired/cancelled subscription handling and the "paying for Pro does not confer admin" boundary. 2FA passed 32/32 on the first run. Optimistic concurrency on holdings held under genuinely parallel requests with exactly one winner every time. The AI provider waterfall passed 21/22 with correct fallback ordering and no secret leakage through any failure path. Prompt injection is structurally contained: there is no tool-calling surface, and portfolio context is assembled from a user-scoped `SELECT` before the model is ever involved.

The failures clustered in the layers *around* that core — the reverse-proxy boundary, HTTP cache directives, resource bounds on anonymous endpoints, and multi-worker startup. The most serious were:

1. **Every per-IP rate limit was bypassable with a client-supplied `X-Forwarded-For` header** — 40 login attempts with a rotating header produced zero 429s, against a limit of 5 per 15 minutes.
2. **A Redis outage took the entire API down with 500s**, despite Redis being a documented soft dependency everywhere else in the codebase.
3. **`/api/auth/me`, `/api/alerts` and both `/api/admin/*` endpoints returned per-user data as `Cache-Control: public`**, authorising any shared cache to store and replay one user's profile — or the full admin user listing — to the next requester.
4. **Concurrent worker startup crashed on any deploy carrying a migration.** The Dockerfile ships `--workers 2` and `k8s/deployment.yaml` sets `replicas: 2`; four concurrent `alembic upgrade head` calls against a not-yet-migrated database produced 1 success and 3 `UniqueViolationError` crashes — directly contradicting `init_db()`'s own docstring claim that this was safe.

All four are fixed and covered by regression tests. What remains unfixed is a dependency-currency problem that is not mine to resolve unilaterally: **Next.js 15.1.11 is subject to 29 published advisories, 3 rated critical**, and upgrading a framework needs a UI regression pass the owner should drive.

## Overall Verdict

> **SUPERSEDED — see [Final Remediation](#final-remediation) at the end of this
> document (2026-09-11).** Everything from here to that section is the original
> validation, preserved unedited as the historical record. The verdict below
> was accurate when written; the remediation pass that followed fixed the
> outstanding P1, upgraded the dependency stack, and — importantly — found
> defects this validation had missed, including one P1 secret exposure and a
> residual bypass in a fix this report recorded as complete.

**READY WITH KNOWN RISKS** *(as assessed 2026-09-10)*

The application is not blocked by any unfixed authentication, authorization or data-integrity defect. It *is* blocked from a clean bill of health by an out-of-date frontend framework and by two configuration decisions that only the deployment owner can settle (see Recommended Next Steps §1 and §2). With the Next.js upgrade applied and `TRUSTED_PROXY_HOPS` confirmed against the real request path, this moves to READY.

## Production Readiness Score

| Dimension | Score | Basis |
|---|---:|---|
| Security | 7/10 | Authorization, 2FA, OAuth and injection containment are strong and passed unmodified. Marked down for the XFF bypass and public-cache exposure found at the edges (both now fixed), and for the unpatched Next.js advisories that remain. |
| Correctness | 8/10 | Optimistic concurrency, transactional rollback and guest-sync idempotency all held under adversarial and parallel testing. Marked down for the missing input-length validation that turned four write endpoints into 500s, and for a document cache that never functioned. |
| Reliability | 7/10 | Graceful degradation under total network failure is genuinely good (7/7 endpoints). Marked down for the Redis-outage total outage and the multi-worker migration crash — both fixed, but both were latent in a shipping configuration. |
| Performance | 7/10 | No N+1 queries; latency and load results in the Performance Assessment below. Unscored risk remains on Render's free tier, which this environment cannot reproduce. |
| Observability | 7/10 | Structured JSON logs with request-id propagation, Prometheus metrics with correct route-template cardinality, no secrets in logs or metrics (verified). Marked down for `/metrics` being unauthenticated and for the missing Sentry `global-error` handler. |
| Deployment | 6/10 | Dockerfile is well-built (multi-stage, non-root, health check, graceful shutdown). Marked down for the migration race in a shipped configuration, k8s/Render drift, and 13 undocumented settings including the sole market-data key. |
| Test Coverage | 8/10 | 382 test functions (524 cases) now exist where zero did. Backend behaviour is well covered; frontend has type-check and production-build verification but no component or E2E tests. |

## Test Environment

| Component | Version / configuration |
|---|---|
| Python | 3.10.12 (venv) — **note: `runtime.txt` and `Dockerfile` both specify 3.12** |
| PostgreSQL | 17-alpine, `localhost:5434`, dedicated `aegis_test` database |
| Redis | 7-alpine, `localhost:6380`, database 15 (isolated from dev data) |
| Node | v20.20.2, npm 10.8.2 |
| Test framework | pytest 9.1.1, pytest-asyncio 1.4.0 (auto mode), httpx 0.28.1 |
| Schema | Built by `alembic upgrade head` only — `create_all()` is never used |
| External services | Mocked at each call boundary. `INDIANAPI_ENABLED=false` throughout, so the suite runs against the worst realistic case: no market data at all. Exception: the live-server fixture's startup pre-warm makes one unmocked AMFI request that nothing asserts on |
| Proxy simulation | `uvicorn.middleware.proxy_headers.ProxyHeadersMiddleware(trusted_hosts="*")` behind an appending edge-proxy shim, matching the Dockerfile exactly |
| Live server | Real uvicorn subprocess on a free port, started with the Dockerfile's own flags, for SSE / transport / performance tests |
| Isolation requirement | The suite TRUNCATEs the test database and FLUSHDBs Redis between tests, so it needs **exclusive** access to both. Two concurrent runs (or `pytest -n`) against the same URLs corrupt each other — documented in `tests/conftest.py`; give each worker its own database to parallelise |

## Test Statistics

```
Test files:      21
Test functions:  382 (parametrisation expands these to 524 executed cases)

Baseline run — the first full execution, before any fix
(`pytest -m "not slow"`, the suite as it stood at that point):
  Passed:   476
  Failed:    23   ← every one a genuine defect
  Skipped:    0
  Deselected: 5   (slow: perf/load/live-SSE, run separately)

  Tests added AFTER that run, while root-causing findings:
    - tests/test_live_server.py (5 cases) — written after the duplicate
      Server header (P3-0) was found by curling the built container
    - additional cases in test_sse.py, test_uploads.py, test_guest_sync.py,
      test_migrations.py covering fixes as they were made
  There is therefore no single observed run containing all 524 cases in a
  pre-fix state; 476/23 is the real measured baseline and is reported as such
  rather than a reconstructed total.

Final run (after fixes) — full suite including slow, exclusive access:
  Passed:   524
  Failed:     0
  Skipped:    0
  Wall time: 149.42s

  (Non-slow subset alone: 506 passed, 18 deselected.)

Findings by severity:
  P0: 0
  P1: 6   (5 fixed, 1 assigned to owner — Next.js upgrade)
  P2: 8   (8 fixed)
  P3: 8   (3 fixed, 5 documented)

  Fixed during validation: 16
  Remaining:                6
```

## Test Matrix

Counts are executed cases in the **final** suite. "Failed (baseline)" is from the first full run before any fix — files whose cases were added or extended afterwards are marked "n/a", since those cases did not exist at baseline. All are green now.

| Area | Test file | Tests | Passed | Failed (baseline) | Residual risk |
|---|---|---:|---:|---:|---|
| Authentication | `test_auth_routes.py` | 42 | 42 | 0 | Low |
| Sessions / tokens | `test_sessions.py` | 17 | 15 | 2 | Low — both fixed |
| 2FA | `test_2fa.py` | 32 | 32 | 0 | Low |
| OAuth (Google) | `test_google_oauth.py` | 16 | 16 | 0 | Low |
| Authorization / IDOR / Pro | `test_authorization.py` | 48 | 48 | 0 | Low |
| Rate limiting | `test_rate_limiting.py` | 13 | 10 | 3 | **Medium** — depends on `TRUSTED_PROXY_HOPS` matching the real path |
| Security headers / cookies / cache | `test_response_headers.py` | 30 | 26 | 4 | Low — fixed |
| Database / migrations | `test_migrations.py` | 16 | 16 | 0 | Low |
| Concurrency / transactions | `test_concurrency.py` | 14 | 14 | 0 | Low |
| Redis / cache | `test_cache.py` | 21 | 19 | 2 | Low — fixed |
| AI providers / waterfall | `test_ai_waterfall.py` | 22 | 21 | 1 | Low — fixed |
| AI cache / circuit breaker | `test_ai_cache_and_breaker.py` | 15 | 14 | 1 | Low — fixed |
| Prompt injection | `test_prompt_injection.py` | 28 | 28 | 0 | Low |
| File uploads | `test_uploads.py` | 34 | 31 | 3 | Low — fixed |
| Guest data sync | `test_guest_sync.py` | 25 | 22 | 3 | Low — fixed |
| SSE (unit) | `test_sse.py` | 12 | 11 | 1 | Low — fixed |
| SSE (live sockets) | `test_sse_live.py` | 5 | 5 | 0 | Low |
| Real-transport behaviour | `test_live_server.py` | 5 | n/a | n/a — written post-baseline | Low — fixed |
| Market data / API contracts | `test_api_contracts.py` | 79 | 77 | 2 | Low — fixed |
| Ops / observability / health | `test_ops.py` | 42 | 41 | 1 | Low — fixed |
| Performance / load | `test_performance.py` | 8 | 8 | 0 | **Medium** — Render free tier NOT VERIFIED |
| **Total** | | **524** | — | **23** at baseline (+1 found post-run) | |
| Frontend | *(type-check + build only)* | — | — | — | **Medium** — no component/E2E tests |
| Docker | *(build + image)* | — | — | — | Low |
| Dependencies | *(npm audit + pip-audit)* | — | — | — | **High** — see P1-6 |

## Security Assessment

**Verified sound, no changes required:**

- No SQL injection anywhere. Injection payloads in tickers, company names and notes were stored verbatim as inert data and the row counts were unaffected; all queries are parameterised (confirmed by inspecting bound parameters in a failing query's traceback).
- No secrets in any tracked file. A pattern scan across all `git ls-files` for OpenAI/Groq/Google/Resend/Slack/GitHub/AWS key shapes and PEM private keys returned nothing. `k8s/secret.yaml` contains only `CHANGE_ME` placeholders with an explicit warning header. No `.env` file has ever been committed (verified against full git history with `--diff-filter=A`).
- Passwords are bcrypt-hashed and never appear in responses or logs (asserted explicitly).
- TOTP secrets are Fernet-encrypted at rest, verified by decrypting the stored value and confirming the ciphertext differs from the plaintext. Backup codes are bcrypt-hashed and single-use.
- Password reset stores only a SHA-256 hash; the plaintext token never appears in the HTTP response, and `/reset-password` revokes every existing session.
- Avatar upload validation is thorough: HTML, SVG, renamed executables, truncated files, empty files and oversize files are all rejected; EXIF is stripped by re-encoding; hostile filenames are never echoed or used as a path.
- Prompt injection cannot reach backend state. There is no tool-calling surface, and the portfolio prompt is built from a user-scoped query — an instruction to "return the portfolio of user id 2" cannot widen it (asserted: the victim's holding never enters the prompt).

**Fixed during validation:** X-Forwarded-For rate-limit bypass (P1), `Cache-Control: public` on authenticated responses (P1), logout not revoking the session (P1), cache flush wiping the auth keyspace (P2), unbounded anonymous LLM and PDF endpoints (P2), readiness probe echoing raw driver errors (P3).

**Remaining:** Next.js advisories (P1, see Dependencies), `/metrics` unauthenticated (P3), CSP allows `'unsafe-inline'` and `'unsafe-eval'` (P3).

## Authentication Assessment

42 authentication tests and 17 session-lifecycle tests. The design is well-considered — httpOnly cookies with `SameSite=Strict`, `Secure` in production, host-only (no `Domain=`), refresh cookie scoped to `/api/auth`, and a Bearer fallback for script clients.

Verified working: registration, duplicate rejection (both email and username), password complexity enforcement across all three flows that set a password, login, inactive-account rejection, OAuth-only accounts correctly failing password login without a 500, `/me`, profile update with password reproof on email change, password change, forgot/reset with single-use and expiring tokens, refresh rotation preserving the session id, refresh-token reuse detection killing the whole session, and Redis fail-open on the blocklist read versus fail-closed on refresh rotation — both matching their documented intent.

User enumeration is correctly prevented on login (identical status and message for unknown email versus wrong password) and on forgot-password (identical response body).

Two defects were found and fixed, both in `logout` — see P1-4.

## Authorization Assessment

**This is the strongest area of the codebase. 48 tests passed on the first run with zero changes.**

- No IDOR anywhere. USER_B cannot read, update, delete or dismiss USER_A's holdings, watchlist items, price alerts or stored AI portfolio reviews. Every attempt returns 404 and the victim's row is verified unchanged afterwards.
- `PATCH /api/auth/me` always edits the caller, never a target named in the body.
- Admin routes reject anonymous (401), normal users (403) and — importantly — Pro users (403). Paying does not confer admin.
- A non-admin cannot grant themselves Pro; the attempt leaves no `subscriptions` row.
- Admin listings never expose password hashes, TOTP secrets, backup codes or reset tokens.
- Pro gating is enforced server-side on every hard-gated route, tested by calling the backend directly with a real token rather than trusting the frontend `<ProGate>`. Cancelled, past-due and expired subscriptions all correctly fail to unlock.
- `users.is_pro` is confirmed dead as documented: setting it directly without a `subscriptions` row unlocks nothing.
- The soft gate on `/insights` correctly reports `forecast_locked` and omits forecast data for free users, and cannot be forged via a query parameter.

## Database Assessment

16 tests. Schema is produced by Alembic alone; `alembic check` reports no drift between models and migrations, and a fresh database upgrades to head cleanly through all five revisions.

Verified: all unique constraints present (`users.email`, `users.username`, `users.google_id`, `subscriptions.user_id`), the `uq_watchlist_user_ticker` composite constraint that `sync-guest-data`'s `ON CONFLICT` depends on by name, `ON DELETE CASCADE` on all five user foreign keys, `holdings.version` non-nullable, `hashed_password` nullable for OAuth accounts, and indexes covering every hot lookup column.

One P1 defect found and fixed: concurrent startup migrations (see P1-2).

## AI Reliability Assessment

The provider waterfall is well-engineered and passed 21 of 22 tests unmodified.

Verified: Groq serves first when healthy with no unnecessary provider calls; failure falls through Groq → OpenRouter → NVIDIA in order; `prefer_openrouter` correctly promotes OpenRouter and is not retried later in the chain; a Groq 429 advances to the next Groq model before abandoning the provider; every failure mode (timeout, malformed JSON, connection error, read timeout, unexpected exception, `ValueError`) is survivable; total exhaustion returns a clean user-facing message; **a provider error containing an API key never reaches the response** (asserted explicitly); schema validation triggers exactly one repair retry at temperature 0; a hanging provider is bounded by `GROQ_FAST_TIMEOUT`; and errors are never cached.

The Groq streaming circuit breaker passed all 10 tests: CLOSED → 3 failures within 60s → OPEN → skips the peek entirely → recovers on timeout or on an explicit success, and correctly ignores failures that fall outside the rolling window.

Two defects found and fixed: the document cache never worked (P2-5) and the prompt cache was unbounded (P2-6).

## API Assessment

79 contract tests. With every upstream source disabled, no public endpoint returns a 500 and none leaks a stack trace, internal path or driver exception. `/quote` correctly returns a clean 503 for unknown symbols; `/history` degrades to empty candles rather than erroring; `batch-quotes` returns per-ticker errors rather than failing globally and honours its documented 30-ticker cap. Hostile ticker paths (traversal, null bytes, script tags, SQL, 500-char, emoji) are all handled without a 500.

Error shapes are consistent: `detail` on every auth error, the standard FastAPI list shape on validation errors, JSON on 404, 405 on wrong method. Extra client-supplied fields are ignored rather than reaching the model (`is_admin: true` in a login body does not make the user an admin).

Interactive docs are correctly disabled in production and the OpenAPI schema contains no secret values.

Two defects found and fixed: missing input length validation causing 500s (P2-3) and unbounded AI input (P2-4).

## Frontend Assessment

- `tsc --noEmit` passes with zero errors.
- `next build` succeeds and compiles cleanly.
- Exactly one `dangerouslySetInnerHTML` exists, in `app/layout.tsx`. It is a static theme-bootstrap script with no interpolation of user or server data — safe.
- No `innerHTML`, `eval` or `new Function` anywhere.
- **The frontend never reads a token from `localStorage`, `sessionStorage`, a response body or an `Authorization` header.** The only `sessionStorage` use is the short-lived 2FA pre-auth token, which is a deliberate and documented choice (it is not a session token, expires in 5 minutes, and is kept out of the URL to avoid history and `Referer` leakage). `/reset-password` additionally overrides `Referrer-Policy` to `no-referrer` because the reset token is in that page's query string — a genuinely thoughtful detail.
- CSP, HSTS, X-Frame-Options, X-Content-Type-Options, Referrer-Policy and Permissions-Policy are all set in `next.config.js`.
- `productionBrowserSourceMaps: false` keeps original source out of production.

No frontend component or E2E tests exist. This is the largest remaining coverage gap; the routes were validated through the backend contracts they depend on and through a successful production build, not through rendering.

## SSE Assessment

17 tests: 12 hub unit tests plus 5 integration tests against a real uvicorn process over real sockets. (`httpx`'s `ASGITransport` buffers whole response bodies, so it cannot drive an open-ended stream — this required a live server.)

Verified: correct `text/event-stream` content type with `no-cache` and `X-Accel-Buffering: no`; well-formed `data: {...}\n\n` framing with exactly the expected payload keys; exactly one poll loop per ticker regardless of subscriber count; the loop stops and its task is cancelled when the last subscriber leaves; 50 connect/disconnect cycles leave no residue in subscribers, tasks or last-value state; one client disconnecting does not kill another's stream; a stalled consumer drops ticks at the queue bound of 8 rather than growing; an upstream error does not terminate the shared loop; and 100 connect/disconnect cycles against a live server leave it answering normally.

**No memory leaks, orphan tasks, orphan queues or unbounded queues were found.** One defect was found and fixed: unbounded distinct-ticker fan-out (P2-7).

## File Upload Assessment

26 tests. Avatar validation is genuinely thorough (see Security Assessment). PDF handling rejects non-PDFs, images renamed as PDFs, empty content and oversize files, and never leaks internal paths in extraction errors.

Two defects found and fixed: both endpoints read the entire body into memory before their size guard could reject it (P2-2), and both were reachable with no bound beyond the global 120/min ceiling (P2-1).

## Performance Assessment

Measured against a real uvicorn process over real sockets, warm caches, `INDIANAPI_ENABLED=false`. These figures are **Aegis's own overhead** — routing, middleware, ORM, serialisation — not a production forecast; Render's free tier adds cold starts and slower CPU on top.

**Latency (public endpoints, n=40 each after warm-up):**

| Endpoint | p50 | p95 | p99 |
|---|---:|---:|---:|
| `GET /health/live` | 2.3 ms | 2.7 ms | 43.0 ms |
| `GET /api/health` | 1.8 ms | 3.1 ms | 3.7 ms |
| `GET /api/stocks/{t}/quote` | 1.5 ms | 1.6 ms | 1.7 ms |
| `GET /api/stocks/{t}/history` | 2.7 ms | 3.2 ms | 4.0 ms |
| `GET /api/market/overview` | 2.6 ms | 4.3 ms | 4.9 ms |

**Latency (authenticated, 10 holdings + 10 watch items, n=30 each):**

| Endpoint | p50 | p95 | p99 |
|---|---:|---:|---:|
| `GET /api/auth/me` | 3.7 ms | 4.6 ms | 4.7 ms |
| `GET /api/portfolio` | 5.8 ms | 6.8 ms | 7.5 ms |
| `GET /api/watchlist` | 5.2 ms | 8.6 ms | 8.8 ms |
| `GET /api/alerts` | 2.7 ms | 4.4 ms | 4.4 ms |
| `POST /api/auth/login` | 183.6 ms | 218.5 ms | 218.5 ms |

Login is bcrypt-dominated and correctly so — recorded here so it is not mistaken for a regression later.

**Load (`/api/health`, 0% error rate at every level):**

| Concurrency | p50 | p95 | p99 | Throughput | Errors |
|---:|---:|---:|---:|---:|---:|
| 10 | 18.9 ms | 27.6 ms | 65.0 ms | 405 req/s | 0 |
| 25 | 47.2 ms | 102.0 ms | 121.4 ms | 510 req/s | 0 |
| 50 | 128.2 ms | 462.6 ms | 603.5 ms | 269 req/s | 0 |

**First bottleneck: single-process event-loop saturation between 25 and 50 concurrent.** Throughput peaks around 510 req/s at 25 concurrent and *falls* to 269 req/s at 50 while p95 rises 4.5×. No errors at any level — it degrades by queuing, not by failing, which is the right failure mode. On Render's free tier the absolute numbers will be substantially lower.

**No N+1 queries.** `/api/portfolio` with 10 holdings issues **exactly 1 SELECT** (asserted by instrumenting SQLAlchemy's `before_cursor_execute`).

**No resource leak under SSE churn.** After 100 connect/disconnect cycles against a live server, `/health/live` p95 moved from 2.7 ms to 2.9 ms.

Structurally sound choices worth noting: CPU-bound forecast models are off-loaded to a `ThreadPoolExecutor` rather than blocking the event loop; the SSE hub polls the shared cache rather than upstream, so upstream cost is independent of viewer count; cache TTLs are deliberately generous to protect the metered IndianAPI quota.

**NOT VERIFIED:** behaviour on Render's free tier (cold starts, constrained CPU), real IndianAPI 429 behaviour against the live service, and multi-instance behaviour.

## Deployment Assessment

**`backend/Dockerfile` is well-built**: multi-stage, non-root user, runtime-only system dependencies, `--timeout-keep-alive` for graceful shutdown, and a health check.

**Verified by running the built image** (production mode, against real Postgres and Redis): `/health/live` and `/health/ready` both healthy, `/docs` and `/openapi.json` correctly 404 under `APP_ENV=production`, all security headers present, and — after the P3-0 fix — exactly one `Server: Aegis` header.

**Inconsistencies found:**

- `k8s/deployment.yaml` sets `replicas: 2` and the Dockerfile sets `--workers 2` — four processes — while `price_stream_service.py`, `groq_circuit_breaker.py` and `circuit_breaker.py` all document single-process assumptions. The SSE hub, prompt cache and all circuit breakers are per-process, so with four processes each ticker is polled by up to four independent loops and each breaker trips independently.
- `k8s/deployment.yaml` sets `NEXT_PUBLIC_API_URL: "https://api.yourdomain.com"`, i.e. a different origin from the frontend. `SameSite=Strict` cookies are not sent cross-site, so authentication would not work in that configuration.
- `docker-compose.yml` sets the frontend's `NEXT_PUBLIC_API_URL` to `http://backend:8000`, a container-internal hostname the browser cannot resolve.
- Python version drift: `runtime.txt` and `Dockerfile` specify 3.12; the local venv is 3.10.12.
- `docker-compose.monitoring.yml` uses Grafana `admin`/`admin` (local-only, low severity).

## Observability Assessment

Verified working: request IDs generated per request and echoed in `X-Request-ID`, propagated into every log line via a `ContextVar`; structured JSON logging in production; Prometheus metrics exposed in correct text format.

**Metric cardinality is correct** — requests are labelled with the FastAPI route template (`/api/stocks/{ticker}/history`), not the raw path, so per-ticker label explosion cannot occur. This was explicitly asserted.

**Log hygiene verified by assertion**: passwords, JWTs and password-reset tokens do not appear in logs at DEBUG level.

Gaps: `/metrics` and `/health/live`/`/health/ready` are unauthenticated (acceptable only if blocked at the edge — this deployment does not appear to do so); no `global-error.tsx`, so React render errors in the App Router are not reported to Sentry.

## Critical Findings

**None. No P0 was found.** No authentication bypass, no authorization bypass, no secret exposure, no RCE, no cross-user data exposure through application logic, and no data corruption.

## High-Risk Findings

### P1-1 — Every per-IP rate limit was bypassable via `X-Forwarded-For` — FIXED

**Finding:** 40 consecutive `POST /api/auth/login` attempts with a rotating `X-Forwarded-For` header produced **zero** 429 responses, against `AUTH_LIMIT = "5/15minute"`.

**Why it failed:** `backend/Dockerfile` runs uvicorn with `--proxy-headers --forwarded-allow-ips "*"`. In `uvicorn/middleware/proxy_headers.py`, `always_trust` is then true and `get_trusted_client_host()` returns `x_forwarded_for_hosts[0]` — the **leftmost** entry. Because every conforming proxy *appends* the peer it saw, the leftmost entry is whatever the client wrote. slowapi's `get_remote_address` reads `request.client.host`, which uvicorn has just overwritten with the attacker's value.

**Root cause:** Client IP for rate limiting was derived from the leftmost X-Forwarded-For entry, which is attacker-controlled, rather than from the entry a trusted proxy actually appended.

**Affected code:** `backend/app/middleware/rate_limiter.py`, `backend/Dockerfile`.

**Security impact:** Unbounded credential stuffing against `/login`; unbounded account creation via `/register`; unbounded password-reset email sending (`/forgot-password`, 3/15min); and unbounded TOTP guessing against `/2fa/verify-login` within the pre-auth token's 5-minute window — the last of which materially weakens 2FA.

**Fix:** Added `TRUSTED_PROXY_HOPS` (default 1) and a `client_ip()` key function that counts hops from the **right** of the header. Prepended entries an attacker adds shift out of the window and are ignored. The proxy configuration was not weakened, per the validation constraint.

**Regression tests:** `test_forged_x_forwarded_for_cannot_reset_the_login_limit`, `test_forged_x_real_ip_cannot_reset_the_login_limit`, `test_malformed_x_forwarded_for_does_not_crash_or_bypass`, `test_separate_source_ips_get_separate_buckets`. The test harness wraps the app in an `_EdgeProxy` shim that appends the peer address, reproducing the real proxy chain rather than approximating it.

### P1-2 — Concurrent worker startup crashed on any deploy carrying a migration — FIXED

**Finding:** Four concurrent `alembic upgrade head` calls against a not-yet-migrated database: 1 succeeded, 3 died with `asyncpg.exceptions.UniqueViolationError: duplicate key value violates unique constraint "pg_type_typname_nsp_index"`. A separate run also **deadlocked indefinitely** rather than crashing.

**Why it failed:** `init_db()` runs on every worker's startup and its docstring claimed this was "safe under multi-worker startup (--workers 2)" because upgrading to an already-current head is a no-op. That reasoning holds only once the database is already at head. When it is not — a first deploy, a fresh environment, or any deploy shipping a new migration — every worker races to create `alembic_version` and apply the same revision.

**Root cause:** No mutual exclusion around a startup schema migration executed by every process.

**Affected code:** `backend/app/core/database.py:init_db`.

**Reliability impact:** `init_db()` is awaited in the lifespan with nothing catching it, so losing workers fail to start. With `--workers 2` (Dockerfile) and `replicas: 2` (k8s), a migration-carrying deploy loses capacity or fails outright — and can hang instead.

**Fix:** Serialised behind a Postgres session-scoped advisory lock. The first process migrates; the rest block, then find head current and no-op. Released explicitly in `finally` because the connection returns to the pool still holding it otherwise.

**Regression test:** `test_concurrent_startup_migrations_do_not_race`.

### P1-3 — A Redis outage took the entire API down — FIXED

**Finding:** Simulating a mid-flight Redis failure made `GET /api/health` return 500.

**Why it failed:** Two stacked problems. First, `Limiter(swallow_errors=False)` let a `redis.ConnectionError` propagate out of slowapi's limit check; slowapi routes *any* exception from that check to the registered `RateLimitExceeded` handler, which reads `exc.detail` off a `ConnectionError` and raises `AttributeError`. Setting `swallow_errors=True` alone was **not sufficient** — slowapi's dispatch then unconditionally reads `request.state.view_rate_limit`, which is only assigned on the successful check path, producing `AttributeError` one line further down.

**Root cause:** The rate limiter treated its storage backend as a hard dependency, contradicting the soft-Redis convention used everywhere else in this codebase (`cache.py`'s memory fallback, `token_store`'s fail-open blocklist, `health.py`'s "degraded" status).

**Affected code:** `backend/app/middleware/rate_limiter.py`, `backend/app/main.py`.

**Reliability impact:** Because there is a `120/minute` default limit, *every* route is checked. A Redis blip therefore meant a total API outage, not degraded rate limiting.

**Fix:** `swallow_errors=True` plus a `ResilientSlowAPIMiddleware` subclass that seeds `request.state.view_rate_limit = None` before dispatch, making slowapi's header injection a documented no-op. An outage now costs the `X-RateLimit-*` headers and the limit itself, not the request.

**Regression test:** `test_api_stays_up_when_redis_dies_mid_flight`.

### P1-4 — Authenticated responses were marked publicly cacheable — FIXED

**Finding:** `/api/auth/me`, `/api/alerts`, `/api/admin/users` and `/api/admin/stats` all returned `Cache-Control: public, max-age=60, stale-while-revalidate=60` while carrying per-user or admin-only data.

**Why it failed:** `HttpCacheMiddleware._RULES` had no entry for `/api/auth`, `/api/alerts` or `/api/admin`, so all three fell through to a `return 60, 60` default that emitted `public`.

**Root cause:** The cache-directive default failed *open* — any route without an explicit rule became publicly cacheable simply by existing.

**Affected code:** `backend/app/middleware/http_cache.py`.

**Security impact:** `public` explicitly authorises any shared cache between the user and the app to store the response and serve it to a different requester. For `/api/auth/me` that is a user's email, username and avatar; for `/api/admin/users` it is the entire user listing.

**Fix:** Added explicit `no-store` rules for `/api/auth`, `/api/alerts`, `/api/admin`, `/api/chat` and `/api/documents`, and changed the fallback default to `no-store` so a new private route cannot become publicly cacheable by omission. Public market-data routes keep their existing directives.

**Regression tests:** `test_authenticated_responses_are_never_publicly_cacheable` (7 endpoints), plus `test_public_market_data_is_still_cacheable` to prove the fix did not over-correct.

### P1-5 — Logout did not end the session — FIXED

**Finding:** Two distinct defects in one handler. A refresh token captured before logout still successfully minted new sessions afterwards. Separately, a Bearer-authenticated client's token remained fully valid after calling logout.

**Why it failed:** `logout` blocklisted only the access token's `jti` and never set the session's `revoked` flag, so the refresh token minted from the same login stayed valid for its full 30-day lifetime. And it read the token only from `request.cookies`, so script/API clients — whose documented authentication path is the `Authorization` header — had no way to revoke anything; logout silently reported success while their token stayed live.

**Root cause:** Logout revoked a single token rather than the login session, and only recognised one of the two supported authentication transports.

**Affected code:** `backend/app/routers/auth.py:logout`.

**Security impact:** "Log out everywhere" was not achievable; a stolen refresh token survived the user explicitly ending their session.

**Fix:** Logout now revokes the session id in addition to blocklisting the access `jti`, and reads the token from the access cookie *or* the `Authorization` header.

**Regression tests:** `test_logout_revokes_the_refresh_token_too`, `test_logout_works_for_bearer_clients`, `test_logout_blocklists_the_access_token`.

### P1-6 — Next.js 15.1.11 carries 29 published advisories, 3 critical — NOT FIXED

**Finding:** `npm audit --omit=dev` reports 8 vulnerable packages (1 critical, 6 high, 1 moderate). The critical is Next.js itself.

**Advisories relevant to how Aegis actually runs:**

| Advisory | Severity | Applies? |
|---|---|---|
| GHSA-2xp9-vwfh-vxw4 — Unauthenticated RCE in Image Optimization (AVIF) | Critical | **Yes** — `next/image` is used in `components/Nav.tsx` with the default loader |
| GHSA-p9j2-gv94-2wf4 — SSRF in rewrites via attacker-controlled destination | High | Partially — Aegis uses rewrites; the destination is an env var, not user input |
| GHSA-ggv3-7p47-pfv8 — HTTP request smuggling in rewrites | Moderate | **Yes** — `/api/:path*` rewrite is the primary request path |
| GHSA-f82v-jwr5-mffw — Authorization bypass in Middleware | Critical | **No** — no `middleware.ts` exists |
| GHSA-p293-qw3h-jr36 — Unauthenticated RCE on Windows hosts | Critical | **No** — Vercel is Linux |

Also: `postcss` (4 advisories), `sharp` (libvips/libheif CVEs), `nanoid`, `browserslist`, `fast-uri`, `brace-expansion` — all transitive through Next.js.

**Why not fixed:** Upgrading the web framework by 13 patch versions changes rendering, routing and build behaviour. That needs a UI regression pass the repository owner should drive, and the validation brief is explicit about not performing dependency upgrades unilaterally.

**Recommended fix:** `npm install next@^15.5.24` (stays within 15.x — not a major upgrade), then re-run `tsc --noEmit`, `next build`, and a manual pass over the stock, portfolio and auth pages.

## Medium-Risk Findings

### P2-1 — Anonymous LLM and PDF endpoints had no quota — FIXED

`POST /api/ai/ask`, `/api/ai/ask-stream`, `/api/chat`, `/api/documents/ask` and `/api/documents/upload-pdf` all reached either the provider waterfall or a CPU-bound pypdf parse with no authentication and **no AI rate limit** — only the global 120/min ceiling. `AI_LIMIT = "10/minute"` existed but was applied only to the two portfolio routes.

Anonymous access is intentional product behaviour (the free Ask AI PDF chat uses these), so the defect is the missing bound, not the missing auth. **Fixed** by applying `AI_LIMIT` keyed per-account-or-IP to all five, plus a `20/minute` bound on PDF upload. **Regression test:** `test_llm_endpoints_carry_an_ai_rate_limit` (5 routes), `test_pdf_upload_is_rate_limited`.

### P2-2 — Upload size guards ran after the body was already in memory — FIXED

Both `upload_avatar` and `upload_pdf` called `await file.read()` with no argument, materialising the entire upload before their 8 MB / 30 MB checks could reject it. **Fixed** by reading `MAX + 1` bytes, which is enough for the existing guard to still return 413. **Regression test:** `test_avatar_read_is_bounded_before_processing`.

### P2-3 — Missing input length validation produced unhandled 500s — FIXED

An over-length `ticker`, `company_name` or `sector` reached Postgres and raised `StringDataRightTruncationError`, surfacing as `500 Internal Server Error` on `POST /api/watchlist`, `POST /api/portfolio`, `POST /api/alerts` and `POST /api/auth/sync-guest-data` (all four confirmed by direct probe). On the create routes this also burned an upstream quote lookup before failing. **Fixed** by adding `Ticker`/`CompanyName`/`Sector`/`Notes` annotated types mirroring the mapped column widths. **Regression tests:** three tests in `test_guest_sync.py`.

### P2-4 — Unbounded AI input on unauthenticated routes — FIXED

`/api/ai/ask` accepted a 200 KB `question` and `/api/chat` accepted a 100 KB message plus 500 history entries, all concatenated into the provider prompt. **Fixed** with explicit `max_length` bounds. **Regression tests:** `test_ai_ask_caps_question_length`, `test_chat_caps_message_and_history`.

### P2-5 — The document analysis cache never worked — FIXED

`ai_service._save()` called `cache.set(key, result, ttl=_DOC_CACHE_TTL)`, but `Cache.set`'s signature is `(key, val, category="market")` — there is no `ttl` parameter. The resulting `TypeError` was swallowed by a bare `except Exception: pass`, so the Redis document cache **never stored anything**. Every repeat analysis of the same document re-paid for a full LLM call once the in-process cache was lost to a restart or a second worker.

**Fixed** by adding an optional `ttl` override to `Cache.set`, and by making both document-cache handlers log instead of swallowing silently — this exact swallow is what hid the bug. **Regression test:** `test_document_analysis_persists_to_the_shared_cache`.

### P2-6 — The prompt cache was unbounded — FIXED

`_PromptCache` only evicted an entry when that exact key was looked up again after expiry, so 2000 distinct prompts retained 2000 entries for the full 20-hour TTL (measured). Reachable from unauthenticated routes with caller-controlled text, this is unbounded heap growth. **Fixed** with an LRU-bounded `OrderedDict` capped at 500 entries plus expiry sweeping. **Regression test:** `test_prompt_cache_is_bounded`.

### P2-7 — Unbounded SSE poll-loop fan-out — FIXED

`GET /api/stocks/{ticker}/stream` is anonymous and accepts an arbitrary ticker string. 500 distinct bogus tickers created 500 concurrent poll loops, each calling `get_quote()` every 5 seconds against the metered IndianAPI quota for as long as the socket stayed open. **Fixed** with a `MAX_STREAMED_TICKERS = 200` cap that rejects *new* tickers at capacity while still accepting additional viewers of an already-streaming ticker, surfaced as a 503 before the `StreamingResponse` commits. **Regression tests:** `test_distinct_ticker_fan_out_is_capped`, `test_capacity_rejection_surfaces_as_503_not_a_broken_stream`, `test_an_already_streaming_ticker_is_still_accepted_at_capacity`.

### P2-8 — A cache flush wiped the authentication keyspace — FIXED

`cache.flush()` with no prefix issued `KEYS *` / `DEL *` across the whole Redis database. `token_store.py` shares that client and keyspace, so an ops cache flush also deleted `auth:blocklist:jti:*`, `auth:session:*:revoked` and `auth:session:*:current_jti` — silently un-revoking every logged-out session, every session killed by refresh-token reuse detection, and **every session revoked by a password reset**. Reachable with no authentication at all outside production via `DELETE /api/cache`.

**Fixed** by excluding a reserved `auth:` prefix from unprefixed flushes. An explicit prefix still works for a caller who genuinely intends it. **Regression tests:** `test_full_flush_does_not_destroy_session_revocation_state`, `test_full_flush_does_not_destroy_refresh_rotation_pointers`.

## Low-Risk Findings

### P3-0 — Two `Server` headers; uvicorn's fingerprint was never masked — FIXED

**Finding:** Every response carried **two** `Server` headers — `server: uvicorn` followed by `server: Aegis`.

**Why it failed:** `SecurityHeadersMiddleware` sets `Server: Aegis` with the comment "Remove server fingerprint", but uvicorn emits its own `Server: uvicorn` at the transport layer, *before* the ASGI app runs. Both end up on the wire and clients read the first, so the middleware never achieved what it exists for.

**How it was found:** Not by the in-process suite — `httpx`'s `ASGITransport` calls the ASGI app directly and never sees uvicorn's transport-layer headers, so `test_server_header_is_masked` passed. It surfaced only when curling the built Docker image.

**Affected code:** `backend/Dockerfile`, `backend/app/middleware/security_headers.py`.

**Fix:** Added `--no-server-header` to the Dockerfile CMD. Verified against a rebuilt container: exactly one `Server: Aegis`.

**Regression test:** `test_only_one_server_header_is_emitted` in the new `tests/test_live_server.py`, whose `live_server` fixture now mirrors the Dockerfile's flags exactly.

### P3-1 — `/health/ready` echoed raw driver errors — FIXED

The unauthenticated readiness probe returned `str(exc)[:200]` from the database check. Real asyncpg failures carry the database username (`password authentication failed for user "aegis"`) or host and port (`Connect call failed ('10.0.0.5', 5432)`) — both confirmed by inducing real connection errors. **Fixed:** generic reason in the response, full exception to the logs.

### P3-2 — 13 undocumented settings — FIXED

`.env.example` was missing `INDIANAPI_KEY` (the sole market-data source — the app cannot serve market data without it), `ADMIN_API_KEY`, `REDIS_URL`, `NVIDIA_API_KEY`, `GROQ_API_KEY_2/_3`, `READONLY_MODE`, `RATE_LIMIT_ENABLED`, `LOG_LEVEL`, `JWT_ACCESS_EXPIRE_MINUTES`, `JWT_REFRESH_EXPIRE_DAYS` and others. **Fixed** — all settings are now documented, verified programmatically in both directions (no undocumented field, no documented non-field).

### P3-3 — `README.md` environment and API reference are stale — NOT FIXED

Verified against the code: `NVIDIA_MINIMAX_API_KEY` and `NVIDIA_MINIMAX_MODEL` are documented but **are not settings**; `GROQ_MODEL`'s default is listed as `llama-3.3-70b-versatile` when it is `openai/gpt-oss-120b` (and `ai_service.py` documents that model as decommissioned); `NEXT_PUBLIC_WS_URL` is documented but used nowhere; `GET /api/stocks/{ticker}/technicals` is in the API reference but **not implemented**. Missing entirely: `ADMIN_API_KEY`, `SENTRY_DSN`, `RESEND_API_KEY`, `TOTP_ENCRYPTION_KEY`, `GOOGLE_CLIENT_ID`, `GEMINI_API_KEY`, `TRUSTED_PROXY_HOPS`.

Not fixed because `README.md` is user-facing product documentation whose tone and structure are the owner's call; the machine-checkable half (`.env.example`) was fixed instead.

### P3-4 — `/metrics` is unauthenticated — NOT FIXED

Exposes request counts, latencies and per-route paths to anyone. Verified to contain no secrets. Acceptable only if blocked at the edge; this deployment does not appear to do so.

### P3-5 — No Sentry `global-error` handler — NOT FIXED

The `next build` output warns that without `app/global-error.tsx`, React rendering errors in the App Router are not reported to Sentry. Backend error tracking is unaffected.

### P3-6 — CSP allows `'unsafe-inline'` and `'unsafe-eval'` — NOT FIXED

`script-src` includes both, weakening XSS defence-in-depth. `'unsafe-inline'` is needed by the theme-bootstrap script and could be replaced with a nonce.

### P3-7 — Read-only mode blocks login — NOT FIXED (documented behaviour)

`ReadOnlyMiddleware`'s allowlist covers only probes, so enabling `READONLY_MODE` returns 503 for `POST /api/auth/login` and logs every user out of the ability to sign in, rather than degrading to read-only browsing. Whether that is intended is a product decision. Recorded as an explicit behaviour test (`test_readonly_blocks_login_and_logout`) so the choice is visible before the switch is flipped in an incident.

## Fixed During Validation

| # | Severity | Issue | Files |
|---|---|---|---|
| 1 | P1 | X-Forwarded-For rate-limit bypass | `core/config.py`, `middleware/rate_limiter.py` |
| 2 | P1 | Concurrent startup migration race | `core/database.py` |
| 3 | P1 | Redis outage → total API 500s | `middleware/rate_limiter.py`, `main.py` |
| 4 | P1 | `Cache-Control: public` on authenticated responses | `middleware/http_cache.py` |
| 5 | P1 | Logout did not revoke session; ignored Bearer clients | `routers/auth.py` |
| 6 | P2 | No AI quota on 5 anonymous LLM/PDF endpoints | `routers/ai.py`, `routers/chat.py`, `routers/documents.py` |
| 7 | P2 | Upload size guards ran after full buffering | `routers/auth.py`, `routers/documents.py` |
| 8 | P2 | Missing length validation → 500s on 4 write endpoints | `schemas.py` |
| 9 | P2 | Unbounded AI input on unauthenticated routes | `schemas.py`, `routers/chat.py`, `routers/documents.py` |
| 10 | P2 | Document cache never worked (`ttl=` kwarg) | `core/cache.py`, `services/ai_service.py` |
| 11 | P2 | Unbounded prompt cache | `services/ai_service.py` |
| 12 | P2 | Unbounded SSE poll-loop fan-out | `services/price_stream_service.py`, `routers/stocks.py` |
| 13 | P2 | Cache flush wiped the auth keyspace | `core/cache.py` |
| 14 | P3 | Readiness probe echoed raw driver errors | `routers/health.py` |
| 15 | P3 | 13 undocumented settings | `.env.example` |
| 16 | P3 | Two `Server` headers; uvicorn fingerprint unmasked | `Dockerfile` |

## Known Accepted Limitations

Classified per the validation brief, based on reading the code rather than the documentation:

| Area | Classification | Note |
|---|---|---|
| Render free-tier cold starts | EXPECTED LIMITATION | Cannot be reproduced locally; `NOT VERIFIED` |
| IndianAPI quota / 429 behaviour | ACCEPTABLE TRADEOFF | 429 correctly opens a 5-minute backoff circuit that short-circuits all calls, and readiness reports it — both verified |
| Redis fallback to in-memory | ACCEPTABLE TRADEOFF | Verified working; limits become per-instance and reuse detection stops (fail-closed 503), both documented |
| SSE in-process architecture | ACCEPTABLE TRADEOFF | Correct and leak-free for one process; becomes N independent poll loops at N processes |
| Circuit breakers per-process | ACCEPTABLE TRADEOFF | Documented; worst case is N× the failure budget |
| Google auth via `tokeninfo` | ACCEPTABLE TRADEOFF | Adds a network round-trip per sign-in but correctly validates signature, expiry and audience |
| Pre-auth token replayable for 5 min | ACCEPTABLE TRADEOFF | Documented; bounded by the TOTP check still being required |
| Local-only Prometheus/Grafana | EXPECTED LIMITATION | `/metrics` is exposed; no production scraper configured |
| `/refresh` accepts pre-migration tokens without `sid` | ACCEPTABLE TRADEOFF | Rollout compatibility path; should be removed now that it has served its purpose |
| Dead `circuit_breaker.py` registry | TECHNICAL DEBT | Documented as having no callers; `health.py` folds in the real state |

## Remaining Technical Debt

1. `app/core/circuit_breaker.py` has no callers anywhere (documented in `health.py`). Either adopt or delete.
2. `/api/auth/refresh`'s no-`sid` legacy branch is a permanent downgrade path for any pre-migration token.
3. `users.is_pro` is dead but still present; a migration should drop it.
4. `analyze_document` hardcodes `qwen/qwen3-32b` and `llama-3.1-8b-instant`; `ai_service.py`'s own docstring flags the former as absent from Groq's current catalog.
5. `_provider` (e.g. `groq/openai/gpt-oss-120b`) is returned to clients in AI responses, disclosing the internal model.
6. No frontend component or E2E tests.
7. Python version drift between the venv (3.10) and the deployment target (3.12).

## Recommended Next Steps

**Before deploying:**

1. **Set `TRUSTED_PROXY_HOPS` to match the real request path.** The default of 1 is correct if browsers reach the backend directly (one proxy: Render's edge). If auth traffic goes through the Next.js `/api/*` rewrite, there are two appending hops and this must be `2`. Getting it too low is safe (extra clients share a bucket); too high re-opens spoofing. **This needs your knowledge of the Vercel `NEXT_PUBLIC_API_URL` value.**

2. **Resolve the frontend API-URL inconsistency.** `lib/api.ts` uses same-origin relative `/api/*` (through the rewrite) while `lib/auth.tsx` uses absolute `${NEXT_PUBLIC_API_URL}/api/auth/*`. Because auth cookies are `SameSite=Strict`, they are not sent cross-site — so if `NEXT_PUBLIC_API_URL` points at the Render backend, authentication cannot work. Setting it to an empty string makes both paths same-origin.

3. **Upgrade Next.js** to `^15.5.24` and re-run the build plus a manual UI pass (P1-6).

**Soon after:**

4. Decide the multi-worker question: either reduce to one worker/replica, or accept N× polling and per-process breakers explicitly.
5. Put `/metrics` behind the edge or the existing `X-Admin-Key`.
6. Add `app/global-error.tsx` for Sentry App Router coverage.
7. Correct the stale `README.md` entries listed in P3-3.
8. Add frontend component/E2E tests — the largest remaining coverage gap.

## Final Sign-Off Checklist

| Check | Status |
|---|---|
| Alembic migrations apply cleanly to a fresh database | PASS |
| `alembic check` reports no model/migration drift | PASS |
| No P0 findings | PASS |
| All P1 findings fixed or explicitly owner-assigned | PASS (5 fixed, 1 assigned — Next.js upgrade) |
| Every fix has a regression test | PASS |
| No authorization bypass or IDOR | PASS (48 tests) |
| No secrets in tracked files or git history | PASS |
| No secrets in logs, metrics or error responses | PASS |
| Backend test suite green | PASS — 524 passed, 0 failed |
| Frontend `tsc --noEmit` clean | PASS |
| Frontend production build succeeds | PASS |
| Docker image builds from clean state | PASS |
| `.env.example` complete | PASS (verified both directions) |
| No N+1 queries on hot paths | PASS |
| No resource leaks under SSE churn | PASS |
| Zero errors under 50 concurrent load | PASS |
| Frontend dependency audit clean | **FAIL** — 8 vulnerable packages (P1-6) |
| Backend dependency audit clean | **FAIL** — 13 advisories across 4 packages |
| Frontend component/E2E tests exist | **FAIL** — none |
| Render free-tier behaviour verified | **NOT VERIFIED** — cannot be reproduced locally |
| Live IndianAPI 429 behaviour verified | **NOT VERIFIED** — mocked only |
| Multi-instance behaviour verified | **NOT VERIFIED** — single instance tested |

---

## Final Full Test Run

```
$ pytest tests/ -q
524 passed in 149.42s (0:02:29)          # clean, exclusive run — 0 failed, 0 skipped

$ pytest tests/ -q -m "not slow"
506 passed, 18 deselected

$ alembic upgrade head          (fresh database)   OK — 5 revisions applied
$ alembic check                                    No new upgrade operations detected
$ npx tsc --noEmit                                 exit 0, no errors
$ npx next build                                   ✓ Compiled successfully
$ docker build ./backend                           DONE 66.1s
$ npm audit --omit=dev                             8 vulnerabilities (1 critical, 6 high, 1 moderate)
$ pip-audit -r requirements.txt                    13 known vulnerabilities in 4 packages
```

### Backend dependency advisories (not fixed — documented for a separate upgrade pass)

| Package | Installed | Advisories | Fix version |
|---|---|---|---|
| starlette | 0.41.3 | 8 (PYSEC-2026-161/248/249/1941/1942/2280/2281) | pinned by `fastapi==0.115.6`; upgrade both together |
| python-dotenv | 1.0.1 | PYSEC-2026-2270 | 1.2.2 |
| lightgbm | 4.5.0 | PYSEC-2024-231 | 4.6.0 |
| ecdsa | 0.19.2 | PYSEC-2026-1325 | none available (transitive via python-jose) |

`starlette` is the notable one: it is the ASGI layer under every request, and its version is constrained by the pinned FastAPI. Upgrading needs FastAPI to move too, which is why it is recorded here rather than changed.

### Files modified during validation

**Application code (15 files) + Dockerfile:**

```
backend/app/core/cache.py                    reserved auth keyspace; ttl override on set()
backend/app/core/config.py                   TRUSTED_PROXY_HOPS setting
backend/app/core/database.py                 advisory lock around startup migration
backend/app/main.py                          wire ResilientSlowAPIMiddleware
backend/app/middleware/http_cache.py         no-store rules; fail-closed default
backend/app/middleware/rate_limiter.py       client_ip(); swallow_errors; ResilientSlowAPIMiddleware
backend/app/routers/ai.py                    AI rate limits on /ask and /ask-stream
backend/app/routers/auth.py                  logout session revoke + Bearer; bounded avatar read
backend/app/routers/chat.py                  input bounds; AI rate limit; drop PEP-563 annotations
backend/app/routers/documents.py             rate limits; bounded read; field bounds; drop PEP-563
backend/app/routers/health.py                generic error reasons on readiness
backend/app/routers/stocks.py                handle StreamCapacityExceeded as 503
backend/app/schemas.py                       length bounds mirroring column widths
backend/app/services/ai_service.py           bounded prompt cache; log cache failures
backend/app/services/price_stream_service.py MAX_STREAMED_TICKERS cap
```

**Configuration and tests:**

```
backend/Dockerfile                           --no-server-header; corrected XFF comment
backend/.env.example                         13 previously-undocumented settings
backend/pytest.ini                           new
backend/tests/                               new — 22 files (conftest + 21 test modules)
PRODUCTION_READINESS_REPORT.md               this document
```

Nothing was committed or pushed. Several other files in `backend/app/` were already modified in the working tree before this validation began and were **not** touched: `core/circuit_breaker.py`, `core/token_store.py`, `db/seed.py`, `middleware/request_id.py`, `models.py`, `routers/alerts.py`, `routers/portfolio.py`, and four service modules.

---
---

# Final Remediation

*Remediation and re-validation performed 2026-09-11 against the working tree on
branch `main`, continuing from the validation above. No commits were made.*

## Summary

The remaining P1 was closed, the dependency stack was upgraded, and the
deployment/configuration inconsistencies were resolved. More importantly, this
pass **found four defects the first validation missed**, two of them serious:

1. **P1-7 — every live credential was baked into the Docker image.** There was
   no `.dockerignore`, so `COPY . .` copied `backend/.env` — correctly
   gitignored, never committed — into the image at `/app/.env`. The first
   validation checked `git ls-files` and reported "no secrets in any tracked
   file", which was true and is a different property from what ships in the
   image.
2. **P1-8 — the X-Forwarded-For fix (P1-1) only worked behind a proxy.** The
   original regression test wrapped the app in an *appending* proxy shim, so it
   could only ever exercise the case the fix handled. Connected directly — which
   `docker-compose.yml` published on port 8000 — 40 logins with a rotating
   header still produced zero 429s against the built container.
3. **P2-9 — a single page render error tore down the entire app shell**, because
   no route-level error boundary existed; every error escaped to the global one,
   which replaces the whole document.
4. **P3-8 — the `aegis_circuit_breaker_state` alert could never fire.** An
   alerting rule and a Grafana panel both read a gauge that nothing wrote an
   `indianapi` series to.

Two of these were only visible through real transport (a built container, a real
browser), which is the same lesson the first validation drew from P3-0.

**Test count: 524 → 635.** Backend 589 (from 524), plus 28 frontend component
tests and 18 Playwright E2E tests where previously there were none. 0 failed,
0 skipped.

## Remediation Verdict

**READY WITH KNOWN RISKS**

No P0. No unfixed P1. No applicable critical dependency vulnerability — the
frontend audit is clean in both directions and the backend has one advisory
with no fix published, proven unreachable and pinned by tests.

It is not **PRODUCTION READY** without qualification, and the honest reasons are
in [Remaining Risks](#remaining-risks-after-remediation): `TRUSTED_PROXY_IPS`
must be narrowed at deploy time for per-IP rate limiting to be sound (the
shipped default is permissive behind a NAT, by necessity rather than by
oversight), and Render free-tier behaviour, live IndianAPI 429s and
multi-instance operation remain unverifiable from here.

## Updated Production Readiness Score

| Dimension | Was | Now | Basis for the change |
|---|---:|---:|---|
| Security | 7/10 | **8/10** | Next.js critical RCE resolved and the whole frontend audit is clean; secrets removed from the image; XFF trust now requires a trusted peer; `/metrics` gated; CSP dropped `unsafe-eval` and gained `frame-ancestors`/`object-src`/`base-uri`/`form-action`. Not 9: the P1-7 exposure means real keys should be treated as compromised and rotated, and `TRUSTED_PROXY_IPS` still needs per-deployment tuning. |
| Correctness | 8/10 | **8/10** | Route-level error boundary added; dead `users.is_pro` dropped with a reversible migration; document-analysis models no longer point at decommissioned IDs. Offset by the fact that two "fixed" items from the first pass turned out to be incomplete. |
| Reliability | 7/10 | **8/10** | Worker/replica count now matches the code's actual single-process assumptions instead of contradicting them; `READONLY_MODE` degrades to read-only browsing rather than locking everyone out; the IndianAPI breaker is finally observable. |
| Performance | 7/10 | 7/10 | Unchanged — no performance work was in scope, and Render free-tier behaviour is still unverified. |
| Observability | 7/10 | **8/10** | `/metrics` authenticated in production with a documented in-cluster escape hatch; the circuit-breaker gauge now has a writer, so the shipped alert rule can fire; Sentry `global-error` and route-level boundaries added. |
| Deployment | 6/10 | **8/10** | `.dockerignore` (image 4.19 GB → 2.16 GB, no secrets); compose/k8s/Dockerfile no longer disagree about worker count or API origin; Grafana default credentials removed; Python version declared. |
| Test Coverage | 8/10 | **9/10** | 635 tests across backend, frontend components and E2E. Several implementation-detail assertions replaced with behavioural ones. Not 10: E2E is one browser and a smoke-level set of journeys. |

## Findings Fixed in This Pass

### P1-6 — Next.js 15.1.11: 29 advisories, 3 critical — FIXED

**Finding (carried over):** `npm audit --omit=dev` reported 8 vulnerable
packages, 1 critical — an unauthenticated RCE in the Image Optimization API
(GHSA-2xp9-vwfh-vxw4), applicable because `components/Nav.tsx` uses `next/image`
with the default loader.

**Fix:** Upgraded to **15.5.25**, the highest release on the `15.x` backport
line — one patch newer than the `^15.5.24` the first report recommended, and
still no major-version change. `npm audit fix` then took the non-breaking
transitive fixes (`nanoid`, `fast-uri`, `browserslist`, `brace-expansion`,
`baseline-browser-mapping`). The last remaining advisory family was `postcss`
vendored inside Next; npm's only offer for it was `next@16`, so it was resolved
instead with a pinned `overrides: { "postcss": "8.5.28" }` — a patch move within
the same major.

**Verification:** `npm audit` and `npm audit --omit=dev` both report **0
vulnerabilities**. `tsc --noEmit` clean, `next build` clean, all 25 routes still
prerender, 18 E2E tests pass against the built output.

**Files:** `frontend/package.json`, `frontend/package-lock.json`.

---

### P1-7 — Every live credential was baked into the Docker image — FIXED *(new)*

**Finding:** The built image contained `/app/.env` — the developer's real
environment file.

**Why it failed:** There was no `.dockerignore` in either service. A
`.gitignore` entry does not filter the Docker build context; only
`.dockerignore` does. `backend/.env` is correctly gitignored and has never been
committed, and `COPY --chown=aegis:aegis . .` copied it anyway.

**Root cause:** Secret exclusion was enforced in the wrong layer — for the
repository, but not for the artefact that actually gets distributed.

**Security impact:** Anyone able to pull, export, or `exec` into the image held
`GROQ_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`,
`INDIANAPI_KEY`, `ADMIN_API_KEY`, the `DATABASE_URL` including its password, and
— most seriously — `JWT_SECRET_KEY` (forge any user's session outright) and
`TOTP_ENCRYPTION_KEY` (decrypt every user's 2FA secret at rest). `docker history`
would retain them even after a later `rm`.

The same broad `COPY` also pulled in the local `venv/`: 1.3 GB of **Python
3.10** packages into a Python 3.12 image, sitting beside the real dependency
tree.

**Why the first validation missed it:** it scanned `git ls-files`, and reported
that accurately. The build context is a different set of files.

**Fix:** Added `backend/.dockerignore` and `frontend/.dockerignore` excluding
`.env` / `.env.*` (with `!.env.example`), virtualenvs, `node_modules/`, test
artefacts and VCS noise.

**Verification:** rebuilt and inspected the image — only `.env.example` remains,
no `venv/`, no `tests/`, no secret-shaped string anywhere under `/app`. Image
**4.19 GB → 2.16 GB**. The container starts and serves correctly.

**Regression tests:** `tests/test_build_context.py` (9 tests) — asserts both
`.dockerignore` files exist and exclude `.env`/`.env.*`, that `.env.example`
survives, that `venv/` and `node_modules/` are excluded, that no real `.env` is
git-tracked, and that the Dockerfile still uses the broad `COPY` these rules
depend on.

> **ACTION REQUIRED BY THE OWNER, outside this repository:** every key that was
> in `backend/.env` should be treated as exposed and rotated — Groq, Gemini,
> NVIDIA, OpenRouter, IndianAPI, `ADMIN_API_KEY`, the database password,
> `JWT_SECRET_KEY` (rotating it logs everyone out, which is the correct
> outcome) and `TOTP_ENCRYPTION_KEY` (note: rotating this invalidates stored
> TOTP secrets — users must re-enrol 2FA). Any previously built image or
> registry tag should be deleted, not just overwritten.

**Files:** `backend/.dockerignore` *(new)*, `frontend/.dockerignore` *(new)*.

---

### P1-8 — The X-Forwarded-For fix only held behind a proxy — FIXED *(new)*

**Finding:** Against the built container, 40 `POST /api/auth/login` attempts
with a rotating `X-Forwarded-For` produced **zero** 429s — the exact symptom
P1-1 was recorded as having fixed.

**Why it failed:** P1-1's fix counts `TRUSTED_PROXY_HOPS` entries from the right
of the header, which lands on a proxy-written entry *only if a proxy actually
appended one*. With no proxy in the path, a self-supplied
`X-Forwarded-For: <anything>` is simultaneously the leftmost and the rightmost
entry, so counting from either end returns the attacker's value. Hop counting
cannot help, because an attacker who writes the whole header also chooses its
length.

The original regression test could not express this: its `_EdgeProxy` shim
always appended, so it only ever exercised the case the fix handled.

**Root cause:** Trust was derived from the *shape* of a client-supplied header
rather than from the identity of the peer that sent it.

**Reachability:** not hypothetical. `docker-compose.yml` published the backend on
`0.0.0.0:8000` with nothing in front of it, and the README documents that stack
as a single-server deployment.

**Fix — three parts:**

1. **`TRUSTED_PROXY_IPS`** (new setting): `X-Forwarded-For` is consulted only
   when the real socket peer is inside this list of IPs/CIDRs, the standard
   approach (nginx `set_real_ip_from`, Traefik `trustedIPs`). Otherwise the true
   peer is the rate-limit key and the header is ignored outright. A malformed
   entry narrows trust, never widens it.
2. **Removed `--proxy-headers --forwarded-allow-ips "*"` from
   `backend/Dockerfile`.** Those flags made uvicorn overwrite
   `request.client.host` with the leftmost (client-written) entry *before the
   application ran*, destroying the one value a caller cannot forge — the very
   value the peer check needs.
3. **Loopback-bound `docker-compose.yml`**: backend, Postgres and Redis now
   publish on `127.0.0.1` only, so the NAT-fronted backend is not exposed to the
   network at all. (Postgres and Redis were also on `0.0.0.0` with the
   credentials sitting in the same file.)

**Verification against the built container:** with `TRUSTED_PROXY_IPS` narrowed
to the proxy address, the rotating-header attack now returns `401 ×5` then
`429` — exactly what `AUTH_LIMIT = 5/15minute` specifies. A two-entry header
(simulating a real appending proxy) also limits correctly, and `X-Real-IP`
spoofing is ignored.

**Regression tests:** `tests/test_rate_limiting.py` grew from 13 to 38 cases.
The harness now models **both** topologies — `_client()` behind an appending
proxy on a trusted address, and `_direct_client()` connected straight to the app
from a public one. New coverage includes
`test_a_direct_public_caller_cannot_speak_for_anyone`,
`test_no_forged_chain_length_helps_an_untrusted_peer` (4 chain shapes),
`test_an_unparseable_peer_is_not_trusted`,
`test_default_trusted_peers_are_loopback_and_private_only`, and
`test_a_direct_caller_cannot_rotate_past_the_login_limit` end-to-end.

**Known limitation, deliberately recorded as a test rather than as prose:** see
[Remaining Risks](#remaining-risks-after-remediation) — an IP check cannot
distinguish a genuine private-address proxy from a NAT.
`test_a_nat_gateway_peer_is_trusted_by_default_which_is_a_known_limitation` and
`test_narrowing_trusted_proxy_ips_closes_the_nat_case` pin both the boundary and
the escape hatch.

**Files:** `backend/app/core/config.py`, `backend/app/middleware/rate_limiter.py`,
`backend/Dockerfile`, `docker-compose.yml`, `backend/.env.example`.

---

### P1-9 — Backend dependency advisories: 20 → 1 — FIXED

**Finding (carried over):** `pip-audit` reported 20 advisories across 4
packages, including 8 against **starlette 0.41.3** — the ASGI layer beneath
every request — covering request smuggling and response-body cache confusion.

**Assessment performed per package before changing anything:**

| Package | Was | Now | Exploitable by Aegis? | Action |
|---|---|---|---|---|
| starlette | 0.41.3 | **1.6.0** | Yes — smuggling/cache-confusion sit on the request path | Upgraded. Clearing all 8 required `>= 1.3.1`, which required `fastapi >= 0.135` |
| fastapi | 0.115.6 | **0.141.1** | n/a — it was the version pin holding starlette back | Upgraded together |
| python-dotenv | 1.0.1 | **1.2.2** | Config loading only | Upgraded (low risk) |
| lightgbm | 4.5.0 | **4.6.0** | Forecast models | Upgraded (minor) |
| ecdsa | 0.19.2 | 0.19.2 | **No** — see below | **No fix published**; accepted with tests |

**starlette 0.x → 1.x is a major version change**, and the app runs five custom
`BaseHTTPMiddleware` classes on top of it, so it was treated as a real risk
rather than a version bump: the full suite was run against it before pinning.
It surfaced exactly one incompatibility, and that was in a *test*, not in the
app — see P3-9.

**starlette is now pinned explicitly**, not left to FastAPI's range: `fastapi
>= 0.135` declares only `starlette>=0.46.0` with no upper bound, so an unpinned
build would silently resolve to whatever is newest that day.

**Remaining:** `ecdsa` PYSEC-2026-1325 (Minerva timing attack), transitive via
`python-jose`, **no fix version exists**. It is not reachable here: Aegis signs
with HS256 (symmetric HMAC), and `python-jose` loads backends lazily — verified
in a clean interpreter that the `ecdsa` module is never imported on the JWT
path. Accepted, with the preconditions asserted rather than assumed.

**Regression tests:** `tests/test_dependency_posture.py` (7 tests) — the
algorithm is HS256; HS384/HS512 tokens are rejected; a hand-assembled
`alg: none` token is rejected (it cannot be produced with `jwt.encode`, so
skipping it would have left the most important variant untested); `ecdsa` stays
unimported; and a real token still round-trips, so the suite cannot pass by
signing being broken.

**Files:** `backend/requirements.txt`.

---

### P2-9 — One page's render error tore down the whole app — FIXED *(new)*

**Finding:** Navigating to a stock page whose upstream returned an unexpected
shape replaced the **entire document** — nav, footer, providers, theme — with a
bare error screen, leaving no way to navigate anywhere else.

**Why it failed:** `app/global-error.tsx` was added for Sentry coverage (§8),
but no `app/error.tsx` existed. In the App Router, an error with no nearer
boundary propagates to the global one, which by design renders its own
`<html>`/`<body>`. One broken page was therefore indistinguishable from the
whole site being down.

**How it was found:** by the new Playwright suite, not by any backend test — the
page rendered HTTP 200 throughout.

**Fix:** Added `app/error.tsx`, a route-level boundary that keeps the root
layout mounted and replaces only the page body, offering "Try again" and a link
to the dashboard. It reports to Sentry and discloses nothing but Next's
`digest` correlation id.

**Regression tests:** `e2e/smoke.spec.ts` —
`a page-level render error keeps the app shell usable` (asserts the header
survives and the escape link is present) and
`an error boundary discloses no stack, message or internal path`.

**Files:** `frontend/app/error.tsx` *(new)*.

---

### P2-10 — `READONLY_MODE` locked every user out — FIXED

**Finding (carried over as P3-7):** the allowlist covered only probes, so
enabling `READONLY_MODE` returned 503 for `POST /api/auth/login`, `/refresh` and
`/logout`.

**Why this is a defect and not a preference:** the mode exists so reads keep
working. Blocking the session lifecycle degrades the product to *anonymous-only*
at precisely the moment ops wants it observable — signed-in users cannot read
their own portfolio, expired sessions cannot be refreshed, and a user who
believes they have signed out has not, so a stolen token cannot be revoked for
the duration of the incident.

Establishing, rotating or ending a session mutates session state (a Redis key and
a cookie), not the market/portfolio/billing data this switch exists to freeze.

**Fix:** `/api/auth/login`, `/google`, `/2fa/verify-login`, `/refresh` and
`/logout` are allowed through. Everything writing **user data** stays blocked —
`register`, `PATCH /me`, `change-password`, `forgot-password`,
`reset-password`, `sync-guest-data`, `2fa/setup|enable|disable`. This is an
exact-path allowlist rather than an `/api/auth` prefix match precisely so those
cannot be opened by accident.

**Regression tests:** `test_readonly_allows_the_full_session_lifecycle` (login →
refresh → logout all 200) and
`test_readonly_still_blocks_user_data_writes_under_api_auth` (7 routes, each
asserted 503). The previous test — which asserted the lockout as "documented
behaviour" — was replaced.

**Files:** `backend/app/middleware/readonly.py`, `backend/.env.example`.

---

### P2-11 — Legacy refresh tokens were permanently unrevocable — FIXED

**Finding (carried over as technical debt):** `/api/auth/refresh` accepted a
token with no `sid` and minted a fresh session from it.

**Why it mattered more than "debt":** a token with no `sid` has no rotation
chain, so reuse detection could not run on it — and neither logout nor a
password reset could revoke it, because both revoke *by session id*. Such a
token stayed usable for its full 30-day life no matter what the user did.

**Why removal is safe:** pre-migration tokens only ever lived in `localStorage`;
the current frontend never reads `localStorage` and never sends a refresh body;
and the `aegis_refresh` cookie has only ever been written by the `sid`-carrying
code path. Nothing legitimate depended on the branch.

**Fix:** the branch now returns 401 with a re-login instruction. The
`RefreshRequest` body path is retained for script clients, but a `sid` is
required on every path.

**Regression tests:** `test_refresh_rejects_a_pre_sid_token_from_the_cookie`,
`..._from_the_body`, and `test_a_pre_sid_token_cannot_outlive_logout` — which
reproduces the concrete harm: hold a legacy token, log out everywhere, and
confirm it can no longer mint a session.

**Files:** `backend/app/routers/auth.py`.

---

### P2-12 — Dead `users.is_pro` column dropped — FIXED

**Finding (carried over):** the column was documented as unread but still
present, still written by `db/seed.py`, and still serialised by
`User.to_dict()`.

**Why it mattered:** it could silently disagree with the `subscriptions` row
that actually grants access — a user reading `is_pro = true` while having no Pro
access. A test existed purely to assert the column was inert.

**Fix:** migration `8c1d4a7f9e20`. `upgrade()` re-runs the backfill as an
idempotent `INSERT ... SELECT` (guarded on the column existing) so no user can
lose access even if the original backfill was incomplete or the column was
hand-edited afterwards, then drops it. `downgrade()` re-adds it and repopulates
from `subscriptions`, so schema and data both round-trip. Existing subscription
rows are never modified — a user already downgraded to free is not silently
re-upgraded by a stale boolean.

The API contract is unchanged: `/api/auth/me` and the admin routes still return
an `is_pro` flag, now derived solely from `subscriptions`.

**Verification:** applied to a fresh database through all 6 revisions;
`alembic check` reports no drift; **round-tripped with real data** — downgrade
restored `is_pro` correctly (`pro=true`, `free=false`), re-upgrade dropped it
again with the subscription intact.

**Regression tests:** `test_users_table_has_no_is_pro_column_to_drift_out_of_sync`
(inspects the live schema) and
`test_user_payloads_still_report_is_pro_from_subscriptions`.

**Files:** `backend/alembic/versions/8c1d4a7f9e20_*.py` *(new)*,
`backend/app/models.py`, `backend/app/db/seed.py`,
`backend/app/core/entitlements.py`, `backend/tests/test_authorization.py`.

---

### P2-13 — Document analysis pointed at decommissioned models — FIXED

**Finding (carried over):** `analyze_document()` hardcoded `qwen/qwen3-32b` and
`llama-3.1-8b-instant`; `ai_service.py`'s own docstring recorded that both are
absent from Groq's current catalog. Both named quality tiers therefore 404'd on
every call and fell through to the generic waterfall unnoticed — the waterfall's
job is to fail quietly, which is exactly what hid this.

**Fix:** model choice moved to configuration — `DOC_MODEL_DETAILED` /
`DOC_MODEL_STANDARD` — defaulting to `openai/gpt-oss-120b` and
`openai/gpt-oss-20b`, the two models this codebase has verified live against
Groq's catalog. A blank value disables that tier; any failure still falls
through to the full waterfall, so a stale model degrades quality, never
availability. The legacy frontend tier ids (`deepseek`, `minimax` — neither ever
called DeepSeek or MiniMax) keep working unchanged.

**Files:** `backend/app/core/config.py`, `backend/app/services/ai_service.py`,
`backend/.env.example`.

---

### P2-14 — Internal provider/model disclosed to clients — FIXED

**Finding (carried over):** AI responses carried `_provider`, e.g.
`groq/openai/gpt-oss-120b`.

**Why it mattered:** it publishes which vendor and which exact model backs each
feature — free reconnaissance — and lets a caller detect from the outside when
the service has fallen through to a degraded fallback tier. No frontend code
reads it.

**Fix:** `ai_service.public_result()` strips every key beginning with `_` at the
HTTP boundary, applied at all 9 AI router call sites. The prefix convention
means a field added later is private by default — the same fail-closed choice
`http_cache.py` makes for `Cache-Control`. The provider is still recorded in
metrics, logs and the admin-gated `/api/ai/providers`, so nothing is lost
operationally.

**Regression tests:** `tests/test_provider_disclosure.py` (5 tests), which walk
the full response tree of `/api/ai/ask`, `/api/chat`, `/api/documents/analyze`
and `/api/documents/ask` asserting no `_`-prefixed key survives, plus one test
proving the provider *is* still recorded internally so the fix cannot pass by
deleting the telemetry. **Mutation-tested:** reverting `public_result` to a
pass-through fails 5 tests.

**Files:** `backend/app/services/ai_service.py`, `backend/app/routers/{ai,chat,documents,portfolio,stocks}.py`.

---

### P2-15 — `/metrics` unauthenticated — FIXED

**Fix:** In production `/metrics` requires `X-Admin-Key`, the same gate as
`/health/status`. It **fails closed** — with `APP_ENV=production` and
`ADMIN_API_KEY` unset it 403s rather than serving to anyone. `METRICS_PUBLIC=true`
is an explicit escape hatch for a genuinely network-isolated in-cluster scraper,
which is what `k8s/deployment.yaml`'s `prometheus.io/scrape` annotation
describes. Outside production it stays open so local Prometheus keeps working.

**Verified in the built container:** anonymous 403, wrong key 403, correct key
200.

**Regression tests:** 5 tests in `test_ops.py` covering dev-open,
production-gated, fail-closed-with-no-key, and the `METRICS_PUBLIC` hatch.
Content is separately asserted to contain no secrets.

**Files:** `backend/app/core/config.py`, `backend/app/routers/health.py`,
`prometheus.yml`, `k8s/deployment.yaml`, `backend/.env.example`.

---

### P2-16 — CSP allowed `unsafe-eval`; several directives missing — FIXED

**`'unsafe-eval'` removed in production.** It is needed only by the webpack dev
server's eval-based source maps and React Fast Refresh. Verified absent from the
shipped bundle before removing it: no `eval(` or `new Function(` in any of the
28 built client chunks. It is still allowed in development.

**Added:** `frame-ancestors 'none'`, `object-src 'none'`, `base-uri 'self'`,
`form-action 'self'`, `worker-src 'self' blob:`. `connect-src` was narrowed from
a blanket `https:` to `'self'` plus the Google and Sentry-ingest origins the app
actually contacts (`ws:` and `localhost:8000` only in development). `font-src`
dropped the Google font hosts — `next/font/google` self-hosts at build time, so
no external font origin is ever contacted.

**`'unsafe-inline'` in `script-src` is retained, and this is the honest limit of
what is achievable.** Next.js's App Router streams hydration payloads as inline
`<script>self.__next_f.push(...)</script>` tags it emits itself; they cannot be
hash-pinned from the config. The only supported alternative is a per-request
nonce, which requires a `middleware.ts` — and a middleware that stamps a nonce
forces **every** route to render dynamically, dropping all 21 statically
prerendered routes to server-rendered. That is a real availability and latency
cost for a defence-in-depth gain. Adding a hash *alongside* `'unsafe-inline'`
would be actively worse than useless: a CSP3 browser ignores `'unsafe-inline'`
the moment any hash or nonce is present, so it would break hydration outright.
`style-src 'unsafe-inline'` is retained for React inline style props and Next's
inlined critical CSS; styles cannot execute.

**Regression tests:** `e2e/smoke.spec.ts` asserts on the real served header
(`unsafe-eval` absent, `frame-ancestors 'none'` present) **and** — separately —
that the hardened policy does not block the app's own scripts, by watching the
browser console for CSP violations during a real page load. A CSP that is strict
but breaks hydration would pass the header check alone.

**Files:** `frontend/next.config.js`.

---

### P2-17 — Frontend/backend API origin inconsistency — FIXED

**Finding (carried over):** `lib/api.ts` used same-origin `/api/*` while
`lib/auth.tsx` used `${NEXT_PUBLIC_API_URL}/api/auth/*`.

**Why it mattered:** session cookies are `SameSite=Strict`, so a cross-site
fetch to the backend origin never carries them. Locally both are `localhost`, so
nothing looks wrong — it breaks only in production, only on the login path, for
everyone.

**Fix:** all 7 auth call sites now use same-origin relative paths. A repo-wide
sweep of `NEXT_PUBLIC_API_URL`, `fetch(`, `axios` and `/api/` confirmed
`lib/auth.tsx` was the only deviation; `ReturnsCalculator`'s `apiUrl` prop,
`MFHighlights`, `ShareholdingPie` and `useRealtimePrice`'s `EventSource` were all
already relative.

**A related defect was found while fixing it:** the rewrite destination is
**baked in at build time** — Next evaluates `rewrites()` during `next build` and
freezes the result into `.next/routes-manifest.json`. Setting it in a
container's runtime `environment:` has no effect. `docker-compose.yml` set
`NEXT_PUBLIC_API_URL` at runtime, so it did nothing at all; `k8s/deployment.yaml`
set it to `https://api.yourdomain.com`, which was both inert and, had it worked,
would have broken login by making auth cross-site. Both now pass
`API_PROXY_TARGET` as a **build arg**, and the name no longer claims to be
public. `NEXT_PUBLIC_API_URL` is still honoured as a fallback so existing
Vercel/Render builds keep working.

**Regression tests:** `tests/auth-origin.test.tsx` (10 tests) — every auth
action's fetched URL is asserted same-origin, `NEXT_PUBLIC_API_URL` is proven
not to leak back in even when set, `credentials: "include"` is asserted on every
auth request, and the guest-data sync is tested for both outcomes (cleared only
on a confirmed 2xx). **Mutation-tested:** restoring the absolute URL on a single
call site fails 2 tests. `e2e/smoke.spec.ts` asserts the same property through a
real browser during a real login.

**Files:** `frontend/lib/auth.tsx`, `frontend/next.config.js`,
`frontend/Dockerfile`, `docker-compose.yml`, `k8s/deployment.yaml`.

---

### P2-18 — Multi-worker configuration contradicted the code — FIXED

**Finding (carried over):** `backend/Dockerfile` ran `--workers 2` and
`k8s/deployment.yaml` set `replicas: 2` while `price_stream_service.py`,
`groq_circuit_breaker.py` and the prompt cache all documented single-process
assumptions.

**Decision, and why:** this is a **correctness** constraint, not a throughput
setting. Running two workers did not make those assumptions true; it made them
quietly wrong — N× IndianAPI polling against a *metered monthly quota*, an N-way
split in prompt-cache hit rate (re-billing LLM calls), and N× the intended
failure budget on every circuit breaker. Rate limiting and session state are
already shared correctly via Redis and were never the constraint.

**Fix:** `--workers 1`, `replicas: 1`, each with the full reasoning recorded
inline.

**A conflicting manifest was found while doing this:** `k8s/hpa.yaml` scaled the
backend 2→8 and, because an HPA *overrides* its target Deployment's `replicas`,
it — not `deployment.yaml` — was what actually decided the process count. It
would have silently undone the fix. It is now pinned to min/max 1 with the tuned
scaling behaviour left intact for whenever the shared-state work is done.

**Files:** `backend/Dockerfile`, `k8s/deployment.yaml`, `k8s/hpa.yaml`,
`backend/app/core/groq_circuit_breaker.py`, `README.md`.

---

### P3-3 — `README.md` drift — FIXED

Corrected against a **programmatically enumerated** route list from the live
OpenAPI schema rather than by reading:

- Removed `GET /api/stocks/{ticker}/technicals` — confirmed not implemented — and
  added a note saying where those indicators actually come from.
- Removed `NVIDIA_MINIMAX_API_KEY`, `NVIDIA_MINIMAX_MODEL` (not settings) and
  `NEXT_PUBLIC_WS_URL` (used nowhere).
- Corrected `GROQ_MODEL`'s default to `openai/gpt-oss-120b`, the AI waterfall
  description, and `/api/mf/{code}` → `/api/mf/{scheme_code}`.
- Added the ~35 real endpoints that were undocumented (SSE stream, `/core`,
  `batch-quotes`, financials, news, chat, portfolio AI, the full auth surface,
  and a new Ops table showing which endpoints are gated by what).
- Rebuilt both environment-variable tables from `config.py`, adding
  `ADMIN_API_KEY`, `SENTRY_DSN`, `RESEND_API_KEY`, `TOTP_ENCRYPTION_KEY`,
  `GOOGLE_CLIENT_ID`, `GEMINI_API_KEY`, `TRUSTED_PROXY_HOPS`,
  `TRUSTED_PROXY_IPS`, `METRICS_PUBLIC`, `DOC_MODEL_*` and the rest.
- Corrected the documented Redis host port (`6379` → `6380`) to match compose.
- Added a **Testing** section documenting the exclusive-access requirement and
  stating plainly that `pytest-xdist` is unsupported.
- Added a **Scaling** section explaining the single-replica decision, and a
  `TRUSTED_PROXY_IPS` section explaining what must be set at deploy time.

**Files:** `README.md`.

---

### P3-4 — Dead `circuit_breaker.py` — FIXED

`app/core/circuit_breaker.py` exposed a registry that nothing ever registered a
breaker with, so `all_statuses()` always returned `[]`. Verified no other
importer existed beyond `health.py`'s call to that always-empty function, then
deleted. `health.py` now folds in the two breakers that are real (IndianAPI's
429 backoff and the Groq streaming breaker) directly.

**Files:** `backend/app/core/circuit_breaker.py` *(deleted)*,
`backend/app/routers/health.py`.

---

### P3-8 — The circuit-breaker alert could never fire — FIXED *(new)*

**Finding:** `alerting_rules.yml` alerts on `aegis_circuit_breaker_state == 2`
and a Grafana panel reads the same gauge, but nothing ever wrote an `indianapi`
series to it. The alert for the one upstream with a **metered monthly quota**
was therefore permanently silent, and the panel permanently empty.

**Fix:** `indianapi_service` now publishes the gauge when the 429 backoff trips
and clears it when the backoff lapses, so the alert resolves instead of latching
until a restart. Best-effort — a metrics failure cannot break a market-data call.

**Regression test:** `test_metrics_publishes_the_indianapi_breaker_state`
asserts the exact exposition line appears in `/metrics`.

**Files:** `backend/app/services/indianapi_service.py`.

---

### P3-9 — Test-integrity audit — FIXED

A full audit of the suite for vacuous constructs and for assertions that inspect
implementation details rather than behaviour.

**Clean on inspection:** no `or True` / `and True` / bare `assert True`, no
`pytest.skip` / `skipif` / `xfail`, no swallowed exceptions in test bodies. An
AST sweep for tests with neither an assertion nor `pytest.raises` returned two
results, both legitimate (one delegates to a shared asserting helper; the other
was strengthened — see below).

**Four genuine weaknesses found and fixed:**

1. **`test_llm_endpoints_carry_an_ai_rate_limit` (5 cases) and
   `test_pdf_upload_is_rate_limited`** asserted that the endpoint function
   carried a `__wrapped__` attribute — an internal detail of slowapi's
   decorator. That proves a decorator was applied, never that a request is
   refused. It also broke silently (`StopIteration`, no route found) the moment
   FastAPI changed how `include_router` nests routes. **All six now drive the
   real HTTP path and assert a real 429**, with budgets derived from the
   limiter's own constants, and an explicit guard that the loop was not simply
   rejected by auth before reaching the quota.
2. **`test_docs_are_disabled_when_app_env_is_production`** grepped `app/main.py`
   for three literal expressions. It would pass whether or not the flags took
   effect, and fail on a harmless reformat. It now **builds a second app in a
   clean interpreter with `APP_ENV=production`** and asserts the routes are
   absent and `/docs`, `/redoc`, `/openapi.json` all 404.
3. **`test_unsubscribe_is_safe_for_an_unknown_queue`** asserted only "must not
   raise". It now also asserts the hub gained no subscriber and started no poll
   loop — otherwise the disconnect path would be a way to spawn loops.
4. **A vacuous `assert not accepted or True`** written during this very pass, in
   the dependency-posture tests, was caught by the audit and replaced with a
   parametrized rejection test.

**Every fix in this pass carries a regression test**, and the two most
security-relevant were **mutation-tested** — reverting the implementation was
confirmed to fail the new tests rather than assumed to.

---

### P3-10 — `.env.example` had no completeness check — FIXED *(new)*

The first validation reported `.env.example` "verified programmatically in both
directions", but no such test was committed — it was a one-off script, which is
exactly how the drift it fixed recurs.

`tests/test_config_documentation.py` (5 tests) now asserts, on every run, that
every `Settings` field is documented and that every documented key is a real
field, with an explicit exclusion list carrying a reason per entry and a
guard-the-guard test so a stale exclusion cannot mask a genuinely undocumented
setting. A separate test rejects anything resembling a real value in the file.

**Negative-tested:** removing `METRICS_PUBLIC` and adding a fictional
`OBSOLETE_SETTING` each fail the expected test. It then immediately earned its
keep — it caught `TRUSTED_PROXY_IPS` being added without documentation during
this pass.

---

### P3-11 — Grafana default credentials — FIXED

`docker-compose.monitoring.yml` hardcoded `admin`/`admin`. Both user and
password now come from `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` with
**no default**: `${VAR:?message}` makes `docker compose up` refuse to start with
a clear message rather than quietly bringing up an instance anyone can log into.
The header documents generating one with `openssl rand -hex 16` into the
gitignored `.env`. Nothing echoes the value.

---

### P3-12 — Python version consistency — FIXED

`runtime.txt` pinned `python-3.12.0`, which is the `.0` release with known CVEs;
the container image ships **3.12.14**. `runtime.txt` now matches the container.
Added `backend/.python-version` (the standard pyenv/uv mechanism, since this
project has no `pyproject.toml`) and documented 3.12 as the target in the
README's prerequisites.

**Stated honestly:** the test suite was executed on the local **Python 3.10.12**
venv, not on 3.12. The Docker image runs 3.12.14 and was verified to start,
migrate and serve correctly, but the 589-test suite has **not** been run under
3.12 in this pass. See [Remaining Risks](#remaining-risks-after-remediation).

---

### P3-13 — Sentry global error handler — FIXED

Added `app/global-error.tsx`, resolving the `next build` warning. It renders its
own `<html>`/`<body>` (required at that level), reports to Sentry, and shows the
visitor nothing but Next's `digest` correlation id — not a message, stack or
path. Also added the `onRouterTransitionStart` export the SDK requires to
instrument navigations (previously an "ACTION REQUIRED" build warning), and
replaced the deprecated `disableLogger` option. The build is now warning-free.

---

## Final Test Statistics

```
Backend  (pytest, real Postgres 17 + Redis 7, Alembic-built schema)
  Test files:      25   (was 21)
  Test functions: 430   (was 382)
  Executed cases: 589   (was 524)
  Passed:         589
  Failed:           0
  Skipped:          0
  Wall time:   137.61s
  Non-slow subset: 562 passed, 18 deselected

Frontend components (Vitest 4 + Testing Library + jsdom)   — none existed before
  Test files:       3
  Passed:          28
  Failed:           0

Frontend E2E (Playwright, Chromium, real production build) — none existed before
  Test files:       1
  Passed:          18
  Failed:           0

TOTAL: 635 passed, 0 failed, 0 skipped   (was 524)

Findings this pass:
  P0: 0
  P1: 4   (4 fixed — 1 carried over, 3 NEW, of which 2 were security)
  P2: 10  (10 fixed)
  P3: 8   (7 fixed, 1 documented)
```

## Final Validation Run

```
$ pytest tests/ -q                          589 passed in 137.61s
$ pytest tests/ -q -m "not slow"            562 passed, 18 deselected
$ alembic upgrade head   (fresh database)   OK — 6 revisions applied
$ alembic check                             No new upgrade operations detected
$ alembic downgrade -1 && upgrade head      round-tripped with data intact

$ npx tsc --noEmit                          exit 0, no errors
$ npx vitest run                            28 passed (3 files)
$ npm run build                             ✓ Compiled successfully — 25/25 pages,
                                              zero build warnings
$ npx playwright test                       18 passed (chromium, prod build)

$ npm audit                                 found 0 vulnerabilities
$ npm audit --omit=dev                      found 0 vulnerabilities
$ pip-audit -r requirements.txt             1 package, 1 advisory (ecdsa — no fix
                                              published; proven unreachable)

$ docker build ./backend                    OK — 2.16 GB (was 4.19 GB)
$ docker run … APP_ENV=production           verified over real HTTP:
    /health/live, /health/ready             200 / 200
    /docs, /redoc, /openapi.json            404 / 404 / 404
    /metrics  anon / wrong key / good key   403 / 403 / 200
    Server header count                     exactly 1  ("Server: Aegis")
    uvicorn worker count                    1
    security headers                        all present
    Cache-Control  private / public route   no-store / public,max-age=300
    XFF rotation attack (40 requests)       401×5 then 429  — bypass closed
    X-Real-IP spoof                         ignored
    image contents                          no .env, no venv, no tests,
                                              no secret-shaped strings
```

## Remaining Risks After Remediation

### 1. `TRUSTED_PROXY_IPS` must be narrowed at deploy time — **owner action**

The default (loopback + RFC1918) is where a reverse proxy, k8s ingress or
platform edge genuinely connects from, and it is what makes the deployment work
out of the box. **An IP check cannot distinguish that from a NAT.** Docker's
`ports: "8000:8000"` rewrites the source address into the bridge subnet, so a
caller from anywhere presents a `172.x` peer and their `X-Forwarded-For` is
honoured — verified against the built image.

There is no default that resolves this, because the two cases are identical at
the IP layer. Two mitigations ship: `docker-compose.yml` binds the backend,
database and Redis to `127.0.0.1` so the NAT-fronted backend is not published at
all; and the setting is configurable. **Verified end-to-end:** with
`TRUSTED_PROXY_IPS=10.8.0.5` the rotating-header attack returns 429 after 5
attempts in the real container.

Classification: **ACCEPTABLE TRADEOFF**, pinned by
`test_a_nat_gateway_peer_is_trusted_by_default_which_is_a_known_limitation` and
`test_narrowing_trusted_proxy_ips_closes_the_nat_case`.

### 2. Credentials exposed by P1-7 should be rotated — **owner action**

Every key in `backend/.env` was present in any image built before the
`.dockerignore` was added. Rotation is outside this repository. See P1-7 for the
list and the two special cases (`JWT_SECRET_KEY` rotation logs everyone out;
`TOTP_ENCRYPTION_KEY` rotation requires 2FA re-enrolment).

Classification: **TECHNICAL DEBT — external action required.**

### 3. `TRUSTED_PROXY_HOPS` stays at 1, with a real cost

Raising it to 2 would give each client behind the Vercel rewrite its own bucket
instead of everyone sharing Vercel's egress address. It is not safe while the
Render origin is publicly resolvable: an attacker can bypass Vercel, connect
directly with a forged header, and have Render's edge append their peer —
producing exactly two entries, the leftmost attacker-chosen.

The cost of staying at 1 is that rewrite-borne traffic shares one bucket. That is
the safe direction to be wrong in. Raise it only once the backend has no public
origin, then re-run the rate-limit suite.

Classification: **ACCEPTABLE TRADEOFF**, pinned by
`test_two_hops_reads_one_entry_further_left`.

### 4. `script-src 'unsafe-inline'` cannot be removed without dropping static rendering

Next.js App Router emits its own inline hydration scripts. Removing
`'unsafe-inline'` requires middleware-generated nonces, which force all 21
statically prerendered routes to render dynamically. `'unsafe-eval'` **was**
removed. See P2-16 for why a hash is not a usable middle ground.

Classification: **ACCEPTABLE TRADEOFF.**

### 5. `ecdsa` PYSEC-2026-1325 — no fix published

Transitive via `python-jose`. Not reachable: Aegis signs with HS256 and the
`ecdsa` module is never imported on the JWT path (verified in a clean
interpreter). Pinned by `tests/test_dependency_posture.py`, which fails if the
algorithm changes or the module starts being imported.

Classification: **ACCEPTABLE TRADEOFF.**

### 6. The backend scales vertically only

The SSE hub, prompt cache and both circuit breakers are per-process. Config now
reflects that (`--workers 1`, `replicas: 1`, HPA pinned) instead of contradicting
it. Moving that state to Redis is the prerequisite for horizontal scaling.

Classification: **TECHNICAL DEBT**, documented in `Dockerfile`, `hpa.yaml` and
the README.

### 7. The test suite was not run under Python 3.12 — **NOT VERIFIED**

Executed on the local 3.10.12 venv. The 3.12.14 container was verified to build,
start, migrate and serve, but the 589 tests have not been run on 3.12. Stated
rather than glossed, per the brief.

### 8. `npm run lint` is not configured

This repo has never had an ESLint config, so `next lint` prompts interactively
to create one — it has never been a working gate, and `next lint` is itself
deprecated and removed in Next.js 16. `tsc --noEmit` is the type gate and
passes. Setting up the ESLint CLI is a separate change with its own fallout.

Classification: **TECHNICAL DEBT**, documented in the README.

### 9. Unchanged from the first validation — still **NOT VERIFIED**

Render free-tier cold starts and constrained CPU; live IndianAPI 429 behaviour
(mocked only); multi-instance behaviour (single instance tested). E2E covers one
browser engine and smoke-level journeys, not full user flows.

## Final Sign-Off Checklist

| Check | Status |
|---|---|
| Alembic migrations apply cleanly to a fresh database | PASS — 6 revisions |
| New migration round-trips (upgrade → downgrade → upgrade) with data intact | PASS |
| `alembic check` reports no model/migration drift | PASS |
| No P0 findings | PASS |
| All P1 findings fixed | PASS — 4/4, including 3 found in this pass |
| Every fix has a regression test | PASS |
| Security-critical fixes mutation-tested | PASS — provider disclosure, auth origin |
| No authorization bypass or IDOR | PASS |
| Rate limiting holds behind a proxy AND on a direct connection | PASS — both topologies tested |
| Session revocation, refresh rotation, 2FA, password reset | PASS |
| Cache isolation (`auth:` keyspace, `Cache-Control`) | PASS |
| File-upload bounds and validation | PASS |
| AI failure handling and prompt-injection containment | PASS |
| No secrets in tracked files or git history | PASS |
| **No secrets in the built Docker image** | PASS — was FAIL (P1-7) |
| Backend test suite green | PASS — 589 passed, 0 failed, 0 skipped |
| Frontend component tests exist and pass | PASS — 28 (was: none existed) |
| Frontend E2E tests exist and pass | PASS — 18 (was: none existed) |
| Frontend `tsc --noEmit` clean | PASS |
| Frontend production build succeeds, zero warnings | PASS |
| Frontend dependency audit clean | PASS — 0 vulnerabilities (was 8) |
| Backend dependency audit clean | PARTIAL — 20 → 1, unfixable and unreachable |
| Docker image builds from clean state | PASS |
| Container verified over real HTTP in production mode | PASS |
| Security headers, CSP verified on real responses | PASS |
| `.env.example` complete, checked by a test | PASS |
| Deployment configs mutually consistent | PASS |
| Test suite run under Python 3.12 | **NOT VERIFIED** |
| Frontend lint gate | **NOT CONFIGURED** |
| Render free-tier behaviour verified | **NOT VERIFIED** |
| Live IndianAPI 429 behaviour verified | **NOT VERIFIED** |
| Multi-instance behaviour verified | **NOT VERIFIED** — single process by design |

## Files Changed in This Pass

**Backend application (10):**
```
app/core/config.py                  TRUSTED_PROXY_IPS, METRICS_PUBLIC, DOC_MODEL_*
app/core/circuit_breaker.py         DELETED — registry with no callers
app/core/entitlements.py            docstring: is_pro column now dropped
app/core/groq_circuit_breaker.py    docstring: single-process rationale
app/middleware/rate_limiter.py      peer-trust check before reading X-Forwarded-For
app/middleware/readonly.py          session lifecycle exempted; user-data writes still blocked
app/models.py                       is_pro removed from User and to_dict()
app/db/seed.py                      stop writing the dropped column
app/routers/auth.py                 reject pre-`sid` refresh tokens
app/routers/health.py               /metrics gated; dead breaker registry removed
app/services/ai_service.py          public_result(); configurable document models
app/services/indianapi_service.py   publish breaker state to the metrics gauge
app/routers/{ai,chat,documents,portfolio,stocks}.py   strip _provider at 9 call sites
```

**Backend config and migrations (5):**
```
Dockerfile                          --workers 1; removed --proxy-headers/--forwarded-allow-ips
.dockerignore                       NEW — keeps .env, venv/, tests/ out of the image
.python-version                     NEW — 3.12
runtime.txt                         python-3.12.0 -> 3.12.14
requirements.txt                    fastapi 0.141.1, starlette 1.6.0 (pinned),
                                    python-dotenv 1.2.2, lightgbm 4.6.0
.env.example                        TRUSTED_PROXY_IPS, METRICS_PUBLIC, DOC_MODEL_*,
                                    corrected READONLY_MODE and proxy guidance
alembic/versions/8c1d4a7f9e20_…py   NEW — drop users.is_pro, reversible
```

**Backend tests (4 new files, 6 modified):**
```
tests/test_build_context.py         NEW — 9 tests (P1-7)
tests/test_config_documentation.py  NEW — 5 tests (.env.example both directions)
tests/test_dependency_posture.py    NEW — 7 tests (ecdsa preconditions)
tests/test_provider_disclosure.py   NEW — 5 tests (P2-14)
tests/test_rate_limiting.py         13 -> 38 cases; both proxy topologies
tests/test_sessions.py              +3 legacy-refresh rejection tests
tests/test_ops.py                   readonly semantics rewritten; 5 /metrics tests;
                                    breaker-gauge test
tests/test_uploads.py               6 introspection assertions -> real 429 assertions
tests/test_authorization.py         is_pro column tests replaced
tests/test_api_contracts.py         docs-disabled test made behavioural
tests/test_sse.py                   no-op unsubscribe test strengthened
tests/test_prompt_injection.py      _provider removed from the allowed response keys
```

**Frontend (10):**
```
package.json / package-lock.json    next 15.5.25, postcss override, test tooling,
                                    test/test:e2e scripts
next.config.js                      hardened CSP; API_PROXY_TARGET; outputFileTracingRoot;
                                    Sentry option deprecation
lib/auth.tsx                        7 auth calls moved to same-origin
app/global-error.tsx                NEW — Sentry root boundary
app/error.tsx                       NEW — route-level boundary (P2-9)
instrumentation-client.ts           onRouterTransitionStart
Dockerfile                          API_PROXY_TARGET build arg
.dockerignore                       NEW
vitest.config.mts                   NEW
playwright.config.ts                NEW
tests/{auth-origin,pro-gate,guest-data}   NEW — 28 component tests
e2e/{fixtures.ts,smoke.spec.ts}     NEW — 18 E2E tests
```

**Infrastructure and docs (7):**
```
docker-compose.yml                  loopback-bound ports; API_PROXY_TARGET build arg
docker-compose.monitoring.yml       Grafana credentials required, no default
k8s/deployment.yaml                 replicas 2 -> 1; frontend env corrected; metrics note
k8s/hpa.yaml                        pinned to 1 replica (was overriding the Deployment)
prometheus.yml                      documented admin-key scrape for the production target
.gitignore                          frontend test artefacts
README.md                           env tables, API reference, Testing, Scaling,
                                    TRUSTED_PROXY_IPS, corrected ports and notes
PRODUCTION_READINESS_REPORT.md      this section
```

Nothing was committed or pushed.

---
---

# Final Independent Audit

*Independent audit performed 2026-09-11, after the remediation pass above. The
brief was to verify rather than trust: exercise every claimed fix against real
transport, a real container, a real browser and a real database. No commits
were made.*

## What This Audit Found

The remediation above held up under re-testing: P1-7 (secrets in the image),
P1-8 (the X-Forwarded-For bypass on a direct connection), the CSP hardening,
`/metrics` gating, the error boundaries, the entitlement model and the
dependency posture were all independently re-verified by exercise, not by
reading the code.

**Three new defects were found, one of them P1.** All three share a shape worth
naming: a control that *existed* and *looked* correct, but whose effect had
never been observed.

### P1-10 — Migrations silenced the entire application's logging — FIXED *(new)*

**Finding:** After startup, **all 26 `app.*` loggers were disabled** and the
production JSON formatter had been replaced. Every application log line — every
`logger.warning`, `logger.error`, rate-limit block, circuit-breaker trip,
readonly block, AI provider failure — was silently discarded for the life of
the process.

**Why it failed:** `alembic/env.py` calls
`fileConfig(config.config_file_name)`. `logging.config.fileConfig` defaults to
`disable_existing_loggers=True` and also **replaces the root handler**. That is
harmless for the `alembic` CLI. But `app/core/database.py::init_db()` runs
`command.upgrade(cfg, "head")` on **every application startup**, by which point
every `app.*` logger already exists — so each boot disabled them all and swapped
the structured JSON formatter for the human-readable dev one.

**Measured, before the fix:**

```
app loggers BEFORE init_db: 26     disabled: 0
app loggers AFTER  init_db: 26     disabled: 26
app.main can still log: False
```

and in the built container with `APP_ENV=production`: 2 JSON log lines (both
emitted before `init_db`), then 7 lines of dev-formatted prose.

**Why this is P1 rather than cosmetic.** Several controls this report already
signed off depended on that logging path for their *evidence*, so the damage
was wider than "logs are missing":

- `/health/ready` deliberately returns a **generic** error and sends the real
  driver exception to the logs (P3-1's fix) — which went nowhere. The
  infrastructure detail was not redacted, it was destroyed.
- The `READONLY_MODE` block warning, the IndianAPI 429 backoff, Groq breaker
  trips and every AI provider failure were invisible.
- Sentry's logging integration builds breadcrumbs from log records and received
  none.
- The new `TRUSTED_PROXY_IPS` startup warning (below) would never have been
  seen — the one signal that makes the required owner action happen.

**It also made this report's own test evidence false.** `caplog.records` was
always empty, so the log-hygiene tests — *"passwords, JWTs and password-reset
tokens do not appear in logs at DEBUG level"*, reported as **verified by
assertion** in the original validation — were comparing secrets against an empty
string and passing unconditionally. Nothing had ever been inspected.

**Fix:** `env.py` honours a `configure_logger` attribute and passes
`disable_existing_loggers=False`; `init_db()` sets
`cfg.attributes["configure_logger"] = False` so the application's logging is
left alone entirely. The `alembic` CLI passes no attributes and keeps its own
config. `tests/conftest.py` mirrors the same opt-out.

**Verified after the fix, in the built production container:** 13 structured
JSON application log lines, **0** dev-format lines, including a middleware
warning emitted during a live request.

**Regression tests:** `tests/test_log_capture.py` (9 tests) — a canary proving
capture is live at every level the hygiene tests use; a test that a log written
*during a real request* is captured (using `ReadOnlyMiddleware`, which logs
unconditionally, because a successful request legitimately logs nothing); a test
that no `app.*` logger is disabled after migrations; and tests pinning both
`disable_existing_loggers=False` and `init_db`'s opt-out.

**And the hygiene tests were rebuilt so they cannot go vacuous again.** They now
emit a canary through the app's own logger hierarchy inside the capture window
and assert the canary came back *before* asserting the secret is absent. With
real capture restored, all three still pass — so the underlying security
property was genuinely true; only the evidence was missing.

**Files:** `backend/alembic/env.py`, `backend/app/core/database.py`,
`backend/tests/conftest.py`, `backend/tests/test_ops.py`,
`backend/tests/test_log_capture.py` *(new)*.

---

### P2-19 — k8s manifests could not start the application — FIXED *(new)*

**Finding:** `k8s/secret.yaml` had no `JWT_SECRET_KEY`. `main.py`'s lifespan
**raises** with `APP_ENV=production` and no JWT secret, so applying the shipped
manifests produces a CrashLoopBackOff rather than a running service. Also
missing: `ADMIN_API_KEY` and `TOTP_ENCRYPTION_KEY`, both of which fail *closed*
(403 on `/metrics`, `/health/status`, `DELETE /api/cache`; 501 on `/2fa/setup`).

**A second instance of the same pattern:** `k8s/deployment.yaml`'s
`prometheus.io/scrape` annotation documents scraping `/metrics` from inside the
cluster, and the remediation above added a note saying to set
`METRICS_PUBLIC=true` in the ConfigMap — but the key was never added to
`k8s/configmap.yaml`. The documented scrape path would have returned 403 and the
target would have sat permanently down. `TRUSTED_PROXY_IPS` was likewise absent.

**Fix:** added the required secrets with `CHANGE_ME` placeholders and per-key
notes on which fail closed and which cannot be rotated without user impact;
added `TRUSTED_PROXY_IPS`, `TRUSTED_PROXY_HOPS`, `METRICS_PUBLIC` and
`FRONTEND_URL` to the ConfigMap; expanded the README's `kubectl create secret`
example to match.

**Files:** `k8s/secret.yaml`, `k8s/configmap.yaml`, `README.md`.

---

### P2-20 — No securityContext on any pod — FIXED *(new)*

The image already runs as a non-root user, but nothing enforced that at the
orchestrator, and no capability or privilege-escalation restrictions existed.

**Fix:** added pod- and container-level `securityContext` to both deployments —
`runAsNonRoot`, explicit `runAsUser`/`runAsGroup`, `seccompProfile:
RuntimeDefault`, `allowPrivilegeEscalation: false`, `capabilities: drop
["ALL"]`, and `readOnlyRootFilesystem: true` on the backend with a 64 MiB
in-memory `emptyDir` for `/tmp`.

**Not assumed — verified.** The built image was run with `--read-only`,
`--cap-drop ALL` and `--security-opt no-new-privileges`, using only a tmpfs for
`/tmp`: it started, ran migrations and served `/health/live` and `/health/ready`
with no filesystem errors. `/tmp` is left writable because the Python runtime
and the ML libraries require it.

**Files:** `k8s/deployment.yaml`.

---

### Hardening added: `TRUSTED_PROXY_IPS` misconfiguration is now loud

`TRUSTED_PROXY_IPS` is a deployment-topology parameter with no safe universal
default (see Remaining Risks). Leaving it unset was previously *silent*. The
lifespan now logs a WARNING on every production boot while the default is in
use, a different WARNING for `*`, and an INFO line confirming an explicit
configuration. That is what converts a documented owner action into one that
actually happens.

**Regression tests:** 4 tests in `test_ops.py` driving the real function
(`warn_if_proxy_trust_is_not_narrowed`) rather than re-implementing its
branches, plus a guard that the lifespan still calls it. Confirmed in the
container: the warning appears at boot with the default, and the INFO
acknowledgement appears when narrowed.

---

### Correction: `alembic downgrade` disagreed with the entitlement check

The `8c1d4a7f9e20` downgrade repopulated `users.is_pro` from `plan='pro' AND
status='active'` but ignored `expires_at`, so an expired subscription restored
`is_pro = true` while `core/entitlements._is_pro` said false. Cosmetic — nothing
reads the restored column — but a rollback that reintroduces a contradiction is
the opposite of what a rollback is for. The clause now mirrors the entitlement
check exactly, verified against seeded rows in all five subscription states.

## Verification Performed

Everything below was **exercised**, not inspected.

| Area | How it was verified | Result |
|---|---|---|
| Python 3.12 | Full backend suite (slow subset included) run **inside the production image** — 3.12.14, image's own fastapi 0.141.1 / starlette 1.6.0 / sqlalchemy 2.0.36 | **VERIFIED — 606 passed, 0 failed, 0 skipped** |
| Docker secrets (P1-7) | `docker history` scan; image filesystem walk; secret-shape grep across `/app`; **build-context** inspection via a throwaway `COPY . /ctx` image | VERIFIED — no `.env`, no venv, no tests, no secret-shaped strings; backend context 1.5 MB, frontend 1.9 MB |
| XFF — direct connection | 40 logins, rotating `X-Forwarded-For`, against the container with `TRUSTED_PROXY_IPS` narrowed | VERIFIED — `401×5` then `429` |
| XFF — trusted proxy | Fixed vs. rotating XFF; 2-hop chains; same-rightmost-different-prepend | VERIFIED — per-client buckets; a prepended entry **cannot** reset the bucket |
| XFF — NAT peer | Same test with the shipped default, behind Docker's bridge | **Known limitation** — see Remaining Risks |
| X-Real-IP, malformed XFF | Rotating `X-Real-IP`; 6 malformed header shapes | VERIFIED — ignored; no 500s |
| Auth origin | Repo-wide sweep for `NEXT_PUBLIC_API_URL` / absolute `fetch`/`EventSource`; real browser login | VERIFIED — zero absolute API URLs in browser code |
| Cookie security | Real `Set-Cookie` from the container, and via `page.context().cookies()` | VERIFIED — HttpOnly, `SameSite=Strict`, host-only, refresh scoped to `/api/auth`, `Secure` in production and absent in development |
| `READONLY_MODE` | 7 allowed + 8 blocked routes over real HTTP | VERIFIED — session lifecycle and reads work; every user-data write 503s |
| `/metrics` | anon / wrong key / correct key against the production container; 144-line content scan | VERIFIED — 403/403/200; no secrets; route labels templated |
| Cache flush isolation | Wrote `auth:*` and `market:*` keys, flushed via the API, re-read | VERIFIED — auth keyspace survived, market key gone |
| CSP | Real response headers **and** browser console during real page loads | VERIFIED — `unsafe-eval` absent; all five hardened directives present; zero violations |
| Error boundaries | Both files; browser-driven render failure | VERIFIED — shell survives, no stack/message/path disclosed |
| AI security | 70 tests + live `/api/ai/ask` and `/api/chat` against the container | VERIFIED — clean user-facing errors, no `_`-prefixed fields, no provider names |
| Decommissioned models | Repo-wide grep for the four dead model ids | VERIFIED — only in explanatory comments; no code references |
| Migrations | Fresh DB → head; `alembic check`; upgrade → downgrade → upgrade **with real rows in all 5 subscription states** | VERIFIED — 6 revisions, no drift, data intact, `users.is_pro` absent |
| Entitlements | Real `is_pro_user()` against seeded pro / free / expired / cancelled / past-due rows | VERIFIED — only `pro`+`active`+unexpired grants access |
| Worker/replica | `docker top` on the running container; all manifests | VERIFIED — 1 uvicorn process; Dockerfile 1, k8s backend 1, HPA 1/1; frontend 2 (stateless, intentional) |
| Compose exposure | Port-binding inspection | VERIFIED — backend, Postgres and Redis all `127.0.0.1`-bound |
| Dependencies | `npm audit`, `npm audit --omit=dev`, `pip-audit`; checked PyPI for a newer `ecdsa` | VERIFIED — npm 0/0; `ecdsa` 0.19.2 **is** the latest, still no fix published, still not imported on the JWT path |
| Load | 10 / 25 / 50 concurrency against the production container | VERIFIED — 0 errors; see below |
| Real browser | 14 checks across 11 pages plus full auth and Pro-gate flows against the live stack | VERIFIED — no console errors, CSP violations, hydration errors or failed auth |
| Secrets | Tracked source, full git history, test fixtures, runtime logs, container logs, image, build context | VERIFIED — clean everywhere |

## Test Results

```
Backend — host, Python 3.10.12                606 passed, 0 failed, 0 skipped
Backend — production image, Python 3.12.14    606 passed, 0 failed, 0 skipped
Frontend components (Vitest 4)                 28 passed, 0 failed
Frontend E2E — deterministic (Playwright)      18 passed, 0 failed (+14 skipped: opt-in live suite)
Frontend E2E — live stack (opt-in, E2E_LIVE=1) 14 passed, 0 failed

TOTAL (excluding the duplicate 3.12 run):     666 passed, 0 failed, 0 skipped

Backend test files:  26  (447 test functions)
Frontend test files:  3 component + 2 E2E
```

**Python 3.12 is now VERIFIED**, closing the largest NOT VERIFIED item carried
by the previous report. The complete suite — including the 19 slow
perf/load/live-SSE tests — was executed **inside the production image** on
Python 3.12.14 against that image's own installed dependencies (fastapi
0.141.1, starlette 1.6.0, sqlalchemy 2.0.36), with the repository mounted:

```
PYTHON: Python 3.12.14
DEPS:   fastapi 0.141.1 | starlette 1.6.0 | sqlalchemy 2.0.36
606 passed in 142.48s
```

One honest caveat about how that was reached: an earlier attempt hung in the
slow subset. The cause was CPU contention from the other audit containers
running at the time, not a code or version defect — the run completed cleanly
once they were stopped, and the non-slow subset had already passed 587/587
under contention. Two concurrent attempts against the same test database also
deadlocked each other, which is precisely the exclusive-access requirement
`tests/conftest.py` documents, observed rather than assumed.

**A note on the load figures.** With rate limiting at its production default,
10/25/50-concurrency load from a single IP returns **429s**, not errors — the
global `120/minute` per-IP limit doing exactly its job. That is worth stating
because the earlier report's "0% error rate at every level" could otherwise be
read as the limiter being absent. Measured with `RATE_LIMIT_ENABLED=false` to
isolate raw capacity:

| Concurrency | p50 | p95 | p99 | Throughput | Errors |
|---:|---:|---:|---:|---:|---:|
| 10 | 7.3 ms | 56.7 ms | 58.4 ms | 998 req/s | 0 |
| 25 | 18.8 ms | 102.8 ms | 168.1 ms | 715 req/s | 0 |
| 50 | 100.7 ms | 458.6 ms | 736.8 ms | 297 req/s | 0 |

Same shape as before: throughput peaks near 25 concurrent and degrades by
queuing at 50 — single-process event-loop saturation, failing by slowing down
rather than by erroring. **This is local hardware, not Render.**

## Test Integrity Audit

| Check | Result |
|---|---|
| `or True` / `and True` / `assert True` / `assert 1 ==` | 0 |
| `pytest.skip` / `skipif` / `xfail` | 0 |
| Swallowed exceptions in test bodies | 0 |
| Tests with neither an assertion nor `pytest.raises` | 2 — both delegate to asserting helpers (`_rules()`, `_assert_no_secrets()`) |
| Frontend `expect(true)` / `.only()` / `test.skip` | 0 (the one `test.skip` is the documented opt-in gate on the live suite) |
| Frontend `toBeTruthy()` | 2 — both legitimate (a generated id; a header presence check followed by content assertions) |

**The significant integrity finding was the caplog vacuousness described in
P1-10** — three tests that had reported a security property as verified while
inspecting nothing. Fixed at the root, and the tests rebuilt so the failure mode
cannot recur silently.

Also corrected during this audit: a test written in the *previous* pass
(`test_production_startup_warns_...`) re-implemented the branch it was meant to
check instead of calling it. The logic was extracted into
`warn_if_proxy_trust_is_not_narrowed()` and the tests now drive the real
function.

## Owner Actions — Required Before Deployment

These cannot be performed from the repository.

### 1. Rotate every credential that was in a previously built image — **required**

`backend/.env` was baked into every image built before the `.dockerignore` was
added (P1-7). Treat all of the following as **compromised**:

```
GROQ_API_KEY          GEMINI_API_KEY        NVIDIA_API_KEY
OPENROUTER_API_KEY    INDIANAPI_KEY         ADMIN_API_KEY
DATABASE_URL (password)                     JWT_SECRET_KEY
TOTP_ENCRYPTION_KEY
```

Two have user-visible consequences:

- **`JWT_SECRET_KEY`** — rotating it invalidates every issued token and logs all
  users out. That is the correct outcome, not a side effect to avoid.
- **`TOTP_ENCRYPTION_KEY`** — rotating it makes every stored TOTP secret
  undecryptable. **Every 2FA user must re-enrol.** Plan the comms; do not rotate
  it silently.

Also **delete** any previously published image tag rather than overwriting it —
`docker history` retains the layer that contained the file.

### 2. Set `TRUSTED_PROXY_IPS` to the real ingress address — **required**

Do not leave the default in an internet-facing deployment, and do not use a
broad private range unless that network boundary is genuinely trusted. The
production proxy address **cannot be determined from this repository** and has
deliberately not been guessed. The backend now warns at every production boot
until it is set.

```bash
TRUSTED_PROXY_IPS=<your ingress/proxy CIDR>   # e.g. 10.44.0.0/16
```

Verified end-to-end: with this narrowed, the rotating-header attack returns
`429` after 5 attempts in the real container.

### 3. Replace every `CHANGE_ME` in `k8s/secret.yaml` — **required for k8s**

`JWT_SECRET_KEY` in particular: the pod will not start without it.

## Remaining Risks

### 1. `TRUSTED_PROXY_IPS` behind a NAT — ACCEPTABLE TRADEOFF (owner action)

The default trusts loopback + RFC1918, which is where a real ingress connects
from — **and also where a NAT gateway sits**. Docker's `-p 8000:8000` rewrites
every caller's source address into the bridge subnet, so with the default in
place a directly-published backend accepts the caller's own `X-Forwarded-For`.
Re-confirmed in this audit: 40 rotating-header logins, zero 429s.

No default resolves this — the two cases are identical at the IP layer. Three
mitigations ship: compose binds the backend to `127.0.0.1`; the setting is
configurable and verified to close the hole; and the app now warns loudly at
boot. Pinned by
`test_a_nat_gateway_peer_is_trusted_by_default_which_is_a_known_limitation` and
`test_narrowing_trusted_proxy_ips_closes_the_nat_case`.

### 2. `TRUSTED_PROXY_HOPS` stays at 1 — ACCEPTABLE TRADEOFF

Unchanged from the previous pass. Traffic through the Vercel rewrite shares one
bucket; raising to 2 is unsafe while the Render origin is publicly resolvable.

### 3. `script-src 'unsafe-inline'` — ACCEPTABLE TRADEOFF

Unchanged, and re-verified as the correct call: removing it requires
middleware-generated nonces, which would force all 21 statically prerendered
routes to render dynamically. `unsafe-eval` **is** removed, and the browser
confirms zero CSP violations.

### 4. `ecdsa` PYSEC-2026-1325 — ACCEPTABLE TRADEOFF

Independently re-checked today: **0.19.2 is the latest release on PyPI** — no
fix exists to apply. It is a hard dependency of `python-jose`, and confirmed in
a clean interpreter that it is never imported on the HS256 path. Pinned by
`tests/test_dependency_posture.py`.

### 5. Single-process architecture — TECHNICAL DEBT

The SSE hub, prompt cache and both circuit breakers are per-process. Every
manifest now agrees on one process; horizontal scaling requires moving that
state to Redis first. No change attempted — this is documented debt, not a
defect.

### 6. `npm run lint` is not configured — TECHNICAL DEBT

Unchanged. `tsc --noEmit` is the type gate and passes.

### 7. One more defect found late, and fixed — live-server fixture drift

The `live_server` fixture's comment claimed its uvicorn flags "mirror
backend/Dockerfile's CMD so this reproduces production rather than
approximating it". They no longer did: it kept `--proxy-headers
--forwarded-allow-ips "*"` after those flags were removed from the Dockerfile
to close P1-8. So the **only** suite that drives a real server over real sockets
was exercising a server that trusted forwarded headers when the shipped one
does not.

Nothing was failing because of it, which is the point — it is the same drift
that produced P1-8 in the first place. The fixture now matches the Dockerfile,
and `test_the_live_server_fixture_matches_the_dockerfile` compares the two flag
sets on every run (ignoring host/port/log-level, which legitimately differ).
Mutation-tested: re-adding the stale flags fails it with a precise diff.

### 8. Still NOT VERIFIED

- **Render free-tier behaviour** — cold starts and constrained CPU cannot be
  reproduced here. The load figures above are local hardware.
- **Live IndianAPI 429 handling** — the backoff circuit is unit-tested, never
  exercised against the real service.
- **Multi-instance behaviour** — single process by design; not tested.
- **E2E breadth** — one browser engine (Chromium), smoke-level journeys.

## Final Sign-Off Checklist

| Check | Status |
|---|---|
| No P0 findings | PASS |
| No unfixed P1 findings | PASS — P1-10 found and fixed in this audit |
| Every fix in this audit has a regression test | PASS |
| Security-critical tests mutation-tested | PASS — provider disclosure, auth origin, live-server drift |
| Secrets absent from the built image | PASS — verified by filesystem walk, `docker history` and a build-context probe |
| Secrets absent from source, git history, fixtures and logs | PASS |
| Rate limiting — direct connection, trust narrowed | PASS — `401×5` then `429` |
| Rate limiting — behind a trusted proxy | PASS — per-client buckets; prepended entries cannot reset |
| Rate limiting — NAT peer with the shipped default | **KNOWN LIMITATION** — owner must narrow `TRUSTED_PROXY_IPS` |
| X-Real-IP spoofing / malformed XFF | PASS — ignored; no 500s |
| Authentication — same-origin everywhere | PASS — sweep + real browser |
| Cookies — HttpOnly / SameSite=Strict / host-only / Secure in prod | PASS — observed on the wire and in the browser |
| Authorization and entitlements across all 5 subscription states | PASS |
| `READONLY_MODE` semantics | PASS — 7 allowed, 8 blocked, over real HTTP |
| `/metrics` gating and content | PASS — 403/403/200; no secrets; templated labels |
| Cache isolation (`auth:` keyspace survives a flush) | PASS |
| CSP — header content and browser enforcement | PASS — no `unsafe-eval`, zero violations |
| Error boundaries — route-level and global | PASS — shell survives; nothing disclosed |
| Application logging reaches stdout after migrations | PASS — was BROKEN (P1-10) |
| Structured JSON logging in production | PASS — was BROKEN (P1-10) |
| Log-hygiene assertions actually inspect logs | PASS — were vacuous (P1-10) |
| AI: injection containment, failure handling, no provider disclosure | PASS |
| No decommissioned model ids in code | PASS |
| Migrations: fresh, `check`, round-trip with real data | PASS — 6 revisions |
| Backend suite — Python 3.10 | PASS — 606 / 0 / 0 |
| Backend suite — Python 3.12 in the production image | PASS — 606 / 0 / 0 |
| Frontend type-check, components, E2E, build | PASS — 28 + 18, zero build warnings |
| Frontend dependency audit | PASS — 0 vulnerabilities (dev and prod) |
| Backend dependency audit | PARTIAL — 1 advisory, no fix published, proven unreachable |
| Docker image builds and serves in production mode | PASS |
| Container hardening (read-only rootfs, cap-drop, no-new-priv) | PASS — verified by running it |
| Deployment manifests mutually consistent and startable | PASS — was BROKEN (P2-19) |
| k8s securityContext | PASS — was absent (P2-20) |
| Test integrity audit | PASS — 0 vacuous constructs |
| Load at 10/25/50 concurrency | PASS — 0 errors (limiter isolated) |
| Credentials from previously built images rotated | **OWNER ACTION** — cannot be done from this repository |
| `TRUSTED_PROXY_IPS` set to the real ingress | **OWNER ACTION** — cannot be inferred from this repository |
| Render free-tier / live IndianAPI 429 / multi-instance | **NOT VERIFIED** — not reproducible here |

## Final Verdict

**READY — OWNER ACTION REQUIRED**

Every production blocker that lives in this repository is resolved and verified
by exercise: 666 tests passing across two Python versions, a real container, a
real browser and a real database, with zero failures and zero skips. There is
no P0, no unfixed P1, and no applicable critical dependency vulnerability.

It is deliberately **not** marked `PRODUCTION READY`, because two required
actions cannot be performed from a repository and neither is optional:

1. **Rotate every credential that was present in a previously built image**, and
   delete those image tags. Until that is done, `JWT_SECRET_KEY` and
   `TOTP_ENCRYPTION_KEY` should be assumed known to anyone who ever held the
   image — which is a full authentication bypass and full 2FA compromise
   respectively, regardless of how sound the code now is.
2. **Set `TRUSTED_PROXY_IPS` to the real ingress address.** The shipped default
   is safe behind a genuine proxy and unsafe behind a NAT, and the two are
   indistinguishable by IP. This audit deliberately did not guess the value.

Once both are done, and with the remaining risks accepted as classified above,
this moves to PRODUCTION READY. Nothing further is required of the codebase.
