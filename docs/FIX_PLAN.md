# MASTER PROMPT — Aegis hardening & architecture fixes

You are working in the Aegis repo (`/home/rsh/Desktop/aegis`): Next.js 15 frontend (Vercel) + FastAPI backend (Render, single uvicorn worker) + Supabase Postgres + Upstash Redis + IndianAPI (metered, ~10k req/month) + OpenRouter (sole LLM provider — this is a deliberate decision, do NOT re-add Groq/NVIDIA/Gemini or any multi-provider chain).

Read `CLAUDE.md` first and follow its conventions: short single-line commit messages, NO `Co-Authored-By` trailer, don't gate quote/chart/fundamentals/market endpoints.

## Ground rules
1. Work phase by phase in the order below. One logical change = one commit. Do not start a phase until the previous phase's tests pass.
2. Before editing any file, read it. Preserve existing intentional design (fail-open blocklist / fail-closed refresh rotation, trusted-proxy IP logic, read-only mode allowlist, `public_result()` stripping, prompt VERSION cache keys, optimistic locking on holdings).
3. After every phase run: `cd backend && venv/bin/python -m pytest -q -m "not slow"` and (when frontend touched) `cd frontend && npm run test && npm run build`. Report pass/fail counts honestly; never skip or delete a test to make it pass — fix the cause, or if a test encodes old behaviour that was intentionally changed, update it and say so.
4. Add/adjust tests for every behaviour you change.
5. Anything that requires an operator/dashboard action (Render settings, Vercel env, paid plan, secrets) — do NOT pretend it's done. List it under "Manual steps for the owner" in your final report.
6. Keep code comments concise; don't add multi-paragraph essays. Update docs where your change makes them wrong.
7. Do not push, deploy, or touch production. Commit locally only.

---

## Phase 0 — Make the test suite trustworthy + CI
- Fix `backend/tests/conftest.py`: the TRUNCATE-between-tests fixture causes `DeadlockDetectedError` / duplicate-key errors (currently ~24 failed / 57 errors; modules pass in isolation). Root-cause it (likely lingering pooled connections / background tasks holding locks — e.g. engine not disposed, prewarm/home-refresh/SSE tasks running during tests). Fix by disabling background tasks under test, disposing/awaiting connections before TRUNCATE, or using `lock_timeout` + retry — whichever is the real cause. Goal: full suite green, deterministic across 3 consecutive runs.
- Update `backend/.env.example` to remove dead keys (`GROQ_*`, `NVIDIA_*`, `GEMINI_*`, `DOC_MODEL_*`) so `test_no_documented_key_is_a_dead_setting` passes. Same cleanup in `k8s/secret.yaml`, the Dockerfile `--workers 1` comment (mentions `groq_circuit_breaker`), `prewarm_service.py` docstring (Groq rate limits), `cache_service.py` docstring, `ai_service._record_call` comment (claims no metrics infra), `PROJECT_KNOWLEDGE.md`, `README.md`.
- Ensure the backend venv / CI use Python 3.12 (local venv is 3.10).
- Add `.github/workflows/ci.yml`: backend job (Python 3.12, Postgres 17 + Redis 7 services, alembic upgrade, pytest `-m "not slow"`, ruff) and frontend job (Node 22, `npm ci`, `npm run lint`, `npm run test`, `npm run build`). Exclude live-server/SSE-live tests that need external network.
- Delete the stray `{backend/...}` directory at repo root (failed brace expansion; verify it's empty first).

## Phase 1 — Async Redis (biggest perf issue)
- `core/cache.py`, `core/token_store.py`, and every caller use sync `redis-py` inside async code → blocks the event loop on every authenticated request (`is_access_revoked`) and every cache read. Migrate to `redis.asyncio`:
  - `Cache.get/set/delete/flush` become `async`; keep the in-memory fallback and the RESERVED_PREFIXES (`auth:`) protection.
  - `token_store` functions become async; keep the exact fail-open/fail-closed semantics documented in its docstring.
  - `get_current_user_id` / `get_optional_user_id` become async dependencies.
  - Update all call sites (services, routers, rate limiter's `user_or_ip_key` if affected, health checks, tests).
  - Connect in lifespan, close on shutdown.
- Replace `KEYS *` in `flush()` with `SCAN` iteration + batched deletes.
- Leave slowapi's own storage as-is (it manages its own client) unless trivially switchable.

## Phase 2 — Protect AI & IndianAPI quota (abuse/cost)
- Create `backend/app/services/usage_service.py`: Redis-backed daily counters (key `usage:{feature}:{user_or_ip}:{YYYYMMDD}`, TTL to end of IST day), with in-memory fallback mirroring `cache.py`. Fail-open on Redis error.
- Apply a free-tier daily AI cap (config: `FREE_AI_DAILY_LIMIT`, default 10 for anonymous, `FREE_AI_DAILY_LIMIT_USER` default 25 for logged-in non-Pro; Pro unlimited or high cap) to: `/api/ai/ask`, `/api/ai/ask-stream`, `/api/chat`, `/api/documents/ask`. Return 429 JSON `{error, limit, used, reset_at}` when exceeded. Expose current usage via `GET /api/auth/me` (`ai_usage: {used, limit}`) or a small `/api/usage` endpoint.
- Add `@limiter.limit(AI_LIMIT, key_func=user_or_ip_key)` to `/api/stocks/{ticker}/ai-summary` and `/health-diagnosis` (cached-hit path should stay cheap; if possible only count toward the limit on cache miss).
- Add per-route limits to `/api/stocks/batch-quotes` and `/api/chat/stocks` (e.g. 30/minute) and to `/api/stocks/{ticker}/stream` subscription creation.
- Negative-cache unknown/invalid tickers in `stock_service.get_quote` (short TTL, e.g. 10 min) so invented symbols can't burn IndianAPI quota repeatedly. Validate ticker format (regex) at the router boundary.
- Admin-gate (`X-Admin-Key` in production, same pattern as `/health/status`) these currently-public ops endpoints: `/api/ai/diagnostics` (leaks model name), `/api/market/indianapi-usage`, `/api/cache/stats`. Update frontend callers if any.
- Do NOT add other LLM providers. OpenRouter-only stays.

## Phase 3 — Outbound HTTP & memory hygiene
- Replace per-call `httpx.AsyncClient(...)` (≈15 sites incl. `ai_service`, `indianapi_service`) with shared, lifespan-managed clients (one for OpenRouter, one for IndianAPI, one generic) with sensible limits/timeouts; close them on shutdown. Keep tests mockable.
- Bound `_MemStore` (cache.py) and `cache_service._mem` with an LRU max size + expiry sweep (reuse the `_PromptCache` approach).
- Fix `HTTP-Referer` in `ai_service._openrouter_headers` to use `settings.frontend_url`.
- `ai_cache` table: Alembic migration adding a UNIQUE index on `cache_key` (dedupe existing rows first, keep newest), switch `cache_service.set` to `INSERT … ON CONFLICT (cache_key) DO UPDATE`, and add a periodic purge of rows older than the max TTL (piggyback on the existing background task loop).

## Phase 4 — Auth & security gaps
- Password reset: in `APP_ENV=production` with no `RESEND_API_KEY`, never log the reset link — log a warning without the token and return the same generic response (enumeration-safe). Dev behaviour unchanged.
- 2FA: prevent TOTP replay (store last-used time-step per user; reject reuse) — needs a column/migration or Redis key `auth:totp_used:{user_id}:{step}`. Count failed `/2fa/verify-login` attempts per pre-auth token/user (e.g. 5 per token), not just per IP; invalidate the pre-auth token after the limit.
- `get_current_user_id`: optionally cache `is_active` per user in Redis (short TTL) and reject deactivated users; or revoke all sessions when admin deactivates a user. Pick the cheaper correct option and explain.
- `admin.set_user_pro`: clear `expires_at` when granting Pro; add pagination (`limit`/`offset`) to `/api/admin/users`.
- Evaluate replacing `python-jose` with `PyJWT` (HS256 only, explicit `algorithms=["HS256"]`); do it if the change is contained, keep the existing alg-none / ecdsa tests passing.

## Phase 5 — Data correctness migration
- One Alembic migration: convert money/quantity columns from `Float` to `Numeric(18,4)`: `holdings.shares`, `holdings.avg_price`, `watchlist.target_price`, `price_alerts.target_price`. Use `USING col::numeric` casts; write a downgrade.
- Make timestamps timezone-aware: `DateTime(timezone=True)` for all `created_at/updated_at/expires_at/triggered_at/reset_token_expires_at/password_changed_at`; replace every `datetime.utcnow()` with `datetime.now(timezone.utc)`; fix comparisons (`entitlements._is_pro`, reset-token expiry, cache_service cutoff).
- Update Pydantic schemas / serialization (Decimal → JSON number) and `finance_math` (P&L, XIRR) so API response shapes are unchanged for the frontend. Add tests proving rounding is exact (e.g. 0.1+0.2 share cases).

## Phase 6 — Scale-readiness (prepare, don't flip the switch)
- Move per-process state behind interfaces so multi-worker becomes possible:
  - IndianAPI circuit breaker state → Redis key with TTL (fallback to in-process).
  - Prompt cache in `ai_service` → Redis (keep in-process L1 small).
  - SSE price hub: design (and implement if contained) Redis pub/sub fan-out with a single leader poll loop per ticker (Redis lock), keeping the 200-ticker cap.
- Move Alembic upgrade out of request-serving startup into a separate release command (`python -m app.db.migrate`) while keeping the advisory-lock behaviour; keep a dev-only auto-migrate flag so local runs still work.
- Leave `--workers 1` / `maxReplicas: 1` unchanged; document exactly what's now shared and what still blocks raising them.

## Phase 7 — Frontend
- `/stock/[ticker]`: convert the page shell to a Server Component with `generateMetadata` (title, description, OpenGraph using company name + price fetched server-side with `revalidate`), keep interactive cards as client components. Do the same metadata treatment for `/mf/[code]`, `/sector/[name]`, `/index/[slug]`. Add `app/sitemap.ts` and `app/robots.ts`.
- Split `app/stock/[ticker]/page.tsx` (1,521 lines) and `app/concall/page.tsx` (883 lines) into feature components + hooks without changing behaviour.
- Add the AI usage indicator ("3/10 AI questions used today") using the Phase 2 usage data, and handle the new 429 gracefully in `AskAI.tsx`, the ask page, and chat (show limit + reset time + Pro upsell linking `/pricing`).
- Update `ProGate`/callers if any admin-gated endpoint they used changed.
- Verify SSE (`useRealtimePrice.ts`) reconnects with backoff and doesn't reconnect-storm if the Vercel proxy cuts long streams.

## Phase 8 — Docs
- Update `CLAUDE.md` §3 (usage caps now exist; what's gated), `README.md` API/env reference, `PROJECT_KNOWLEDGE.md`, `.env.example` (all new settings documented — the config-documentation test must pass).
- Trim `PRODUCTION_READINESS_REPORT.md` only if asked; otherwise leave it.

---

## Final report (required)
1. Table: each item above → done / partially done / skipped, with commit hash and one-line reason for anything not done.
2. Test results: backend + frontend counts before and after, and CI workflow status.
3. **Manual steps for the owner**, at minimum:
   - Set new env vars on Render/Vercel (`FREE_AI_DAILY_LIMIT*`, any new ones).
   - Run the new migrations as a release step on Render.
   - Make the Render backend non-public (private service / IP allowlist to Vercel) or add a shared-secret proxy header; then set `TRUSTED_PROXY_HOPS=2` and re-run `tests/test_rate_limiting.py`.
   - Upgrade Render off the free tier (sleeping instance kills background tasks + cold starts).
   - Ensure `RESEND_API_KEY` is set in production.
   - Add OpenRouter credits / confirm the model's daily request limit matches expected traffic.
4. Any risks or behaviour changes the frontend/users will notice.
