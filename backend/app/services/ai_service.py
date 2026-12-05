"""
ai_service.py — AI for Indian stock analysis, served by OpenRouter only.

Single provider, single key, single model (settings.openrouter_model). There is
no multi-provider waterfall and no model fallback list: a failed call returns
{"error": ...} to the caller. The only retry is the one-shot schema repair in
_call_validated (same model, temperature=0) when a response fails Pydantic
validation.

  0. Prompt cache (20h TTL) — returns instantly for repeated calls
  1. OpenRouter  settings.openrouter_model

Four capabilities:
  • analyse_stock()    — valuation, risks, outlook (structured, data-cited)
  • diagnose_health()  — "what's going wrong" over recent quarters
  • answer()           — grounded Q&A with live context injection
  • analyze_document() — deep concall / annual report analysis
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import get_settings
from app.services import stock_service, news_service, peer_service
from app.services.prompts import analysis as _p_analysis
from app.services.prompts import health as _p_health
from app.services.prompts import ask as _p_ask
from app.services.prompts import chat as _p_chat
from app.services.prompts import document as _p_document
from app.services.prompts import portfolio as _p_portfolio

logger   = logging.getLogger(__name__)
settings = get_settings()

# ── Sampling — tuned per task ───────────────────────────────────────────────
_TEMP_STRUCTURED    = 0.2   # fact-grounded JSON: analysis, health, Ask AI, document Q&A
_TEMP_CONVERSATIONAL = 0.35  # portfolio review/Q&A — uncached, meant to read naturally
                             # run-to-run, but still grounded in the injected snapshot

# ── AI call observability — in-memory, process-lifetime counters ──────────
# Deliberately not Prometheus/Grafana (no metrics infra exists elsewhere in
# this codebase) — just enough visibility to answer "which provider is
# actually serving traffic" and "how often does schema validation fail" via
# a debug endpoint, without standing up new infrastructure.
_provider_stats: dict[str, dict[str, float]] = {}
_repair_counts:  dict[str, int] = {}


def _record_call(provider: str, latency_s: float) -> None:
    s = _provider_stats.setdefault(provider, {"calls": 0, "total_latency_s": 0.0})
    s["calls"] += 1
    s["total_latency_s"] += latency_s


def _record_repair(schema_name: str) -> None:
    _repair_counts[schema_name] = _repair_counts.get(schema_name, 0) + 1


def public_result(result: dict) -> dict:
    """Strip internal, non-contract fields before an AI result crosses the HTTP
    boundary.

    Every AI result is tagged the payload with `_provider` (e.g.
    "openrouter/<model>") so latency can be attributed per provider/model
    in _record_call and get_provider_stats. That is operational telemetry, not
    part of any API contract — no frontend code reads it — and shipping it to
    clients publishes which vendor and which exact model serve each feature.
    That is free reconnaissance for anyone looking to target the provider
    directly (or to fingerprint when a fallback tier is being used, i.e. when
    the service is degraded).

    Convention: any key starting with "_" is internal. Filtering on the prefix
    rather than a hardcoded name means a field added later is private by
    default — the same fail-closed choice middleware/http_cache.py makes for
    Cache-Control. The provider is still recorded in metrics, in logs and via
    /api/ai/providers (admin-gated), so nothing is lost operationally.

    Non-dict values pass through untouched (streaming chunks, error strings).
    """
    if not isinstance(result, dict):
        return result
    return {k: v for k, v in result.items() if not k.startswith("_")}


def get_provider_stats() -> dict:
    """Calls served and average latency per provider since process start."""
    return {
        provider: {
            "calls": int(s["calls"]),
            "avg_latency_s": round(s["total_latency_s"] / s["calls"], 2) if s["calls"] else 0.0,
        }
        for provider, s in _provider_stats.items()
    }


def get_repair_counts() -> dict:
    """How many times each response schema needed the one-shot repair retry."""
    return dict(_repair_counts)


# ── Document analysis semaphore — limit concurrent AI calls ──────────────────
_DOC_CONCURRENCY = 2
_DOC_SEMAPHORE: asyncio.Semaphore | None = None

def _doc_semaphore() -> asyncio.Semaphore:
    global _DOC_SEMAPHORE
    if _DOC_SEMAPHORE is None:
        _DOC_SEMAPHORE = asyncio.Semaphore(_DOC_CONCURRENCY)
    return _DOC_SEMAPHORE

# ── Request-level prompt cache ────────────────────────────────────────────────
# Keyed by sha256(system+user); TTL matches analysis cache so same context
# never re-hits any provider within the same day.
_PROMPT_CACHE_TTL = 20 * 3600  # 20 hours

_PROMPT_CACHE_MAX_ENTRIES = 500   # see _PromptCache.set

class _PromptCache:
    """Bounded LRU-ish TTL cache.

    The size cap matters because unauthenticated routes (/api/ai/ask,
    /api/chat, /api/documents/ask) reach this cache with caller-controlled
    text. Entries were previously only ever removed when that exact key was
    looked up again after expiry, so N distinct prompts pinned N entries for
    the full 20-hour TTL — a caller could grow the worker's heap without
    bound just by never repeating a question.
    """

    def __init__(self, ttl: int, max_entries: int = _PROMPT_CACHE_MAX_ENTRIES):
        self._ttl   = ttl
        self._max   = max_entries
        self._store: OrderedDict[str, tuple[dict, float]] = OrderedDict()

    def _key(self, system: str, user: str) -> str:
        return hashlib.sha256((system + user).encode()).hexdigest()[:24]

    def get(self, system: str, user: str) -> dict | None:
        k = self._key(system, user)
        entry = self._store.get(k)
        if entry and time.monotonic() - entry[1] < self._ttl:
            self._store.move_to_end(k)   # mark as recently used
            return entry[0]
        if entry:
            del self._store[k]
        return None

    def set(self, system: str, user: str, value: dict) -> None:
        now = time.monotonic()
        self._store[self._key(system, user)] = (value, now)
        self._store.move_to_end(self._key(system, user))

        # Drop anything already expired before evicting anything still live.
        for k in [k for k, (_, ts) in self._store.items() if now - ts >= self._ttl]:
            del self._store[k]
        while len(self._store) > self._max:
            self._store.popitem(last=False)   # evict least-recently-used

_prompt_cache = _PromptCache(ttl=_PROMPT_CACHE_TTL)
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_AI_UNAVAILABLE = "AI temporarily unavailable. Try again in a few minutes."


def _openrouter_headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "Content-Type":  "application/json",
        "HTTP-Referer":  "https://aegis.app",
        "X-Title":       "AEGIS Stock Intelligence",
    }


def _parse_json(raw: str | None) -> dict:
    """Parse JSON defensively — strips <think> blocks and markdown fences."""
    if not raw:
        raise json.JSONDecodeError("Empty response from model", "", 0)
    text = raw.strip()
    # strip DeepSeek chain-of-thought <think>...</think> block
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    # strip ```json ... ``` or ``` ... ```
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$",          "", text)
    return json.loads(text.strip())


# ── OpenRouter call ───────────────────────────────────────────────────────────

async def _call_openrouter(system: str, user: str, max_tokens: int, temperature: float | None = None) -> dict:
    if not settings.openrouter_api_key:
        raise RuntimeError("OPENROUTER_API_KEY not configured")
    payload = {
        "model": settings.openrouter_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
        "temperature": temperature if temperature is not None else _TEMP_STRUCTURED,
        "max_tokens":  max_tokens,
        "response_format": {"type": "json_object"},
        # Nemotron free models emit a separate `reasoning` stream that burns the
        # max_tokens budget — answers truncate (finish_reason=length) or come
        # back empty. Disable it; models without the switch simply ignore this.
        "reasoning": {"enabled": False},
    }
    async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as http:
        r = await http.post(_OPENROUTER_URL, json=payload, headers=_openrouter_headers())
        r.raise_for_status()
        data = r.json()
        raw  = data["choices"][0]["message"]["content"]
        return _parse_json(raw)


def _repair_prompt(user: str, errors: str) -> str:
    return (
        f"{user}\n\n---\nYour previous JSON response failed schema validation:\n{errors}\n"
        "Return corrected JSON only — every required field present, matching the exact"
        " types and enum values requested. No markdown, no commentary."
    )


async def _call_validated(
    call_fn, system: str, user: str, max_tokens: int, schema: type[BaseModel] | None,
    temperature: float = _TEMP_STRUCTURED,
) -> dict:
    """Run one provider call at the task's tuned `temperature` and validate its
    JSON against `schema` if given. On a validation failure, retry exactly once
    at temperature=0 (independent of the task temperature — a repair pass wants
    the most deterministic output possible) with the validation errors appended
    to the prompt. If the repair also fails validation, the ValidationError
    propagates and _chat_json turns it into an {"error": ...} result."""
    result = await call_fn(system, user, max_tokens, temperature=temperature)
    if schema is None:
        return result
    try:
        schema.model_validate(result)
        return result
    except ValidationError as e:
        _record_repair(schema.__name__)
        logger.warning("%s failed schema validation — repairing once at temp=0: %s", schema.__name__, e)
        result = await call_fn(system, _repair_prompt(user, str(e)), max_tokens, temperature=0.0)
        schema.model_validate(result)  # raises again if still broken -> caller moves to next provider
        return result


async def _chat_json(
    system: str, user: str, max_tokens: int = 1200,
    use_cache: bool = True,
    schema: type[BaseModel] | None = None, temperature: float = _TEMP_STRUCTURED,
) -> dict:
    """One OpenRouter call (plus the schema repair retry). Returns a dict and
    never raises — any failure becomes {"error": ...}.
    Prompt-level cache: identical (system, user) pairs return the cached
    result within 20 hours without hitting the provider. use_cache=False for
    live-data prompts (portfolio review/Q&A) where a fresh call is expected.
    """
    t0 = time.monotonic()
    if use_cache:
        cached = _prompt_cache.get(system, user)
        if cached is not None:
            logger.debug("Prompt cache hit — skipping provider call")
            _record_call("cache", time.monotonic() - t0)
            return cached

    model = settings.openrouter_model
    try:
        result = await _call_validated(_call_openrouter, system, user, max_tokens, schema, temperature)
    except httpx.HTTPStatusError as e:
        logger.error("OpenRouter/%s: HTTP %s", model, e.response.status_code)
        return {"error": _AI_UNAVAILABLE}
    except Exception as e:
        logger.error("OpenRouter/%s: %s: %s", model, type(e).__name__, e)
        return {"error": _AI_UNAVAILABLE}

    result.setdefault("_provider", f"openrouter/{model}")
    if use_cache:
        _prompt_cache.set(system, user, result)
    _record_call(result["_provider"], time.monotonic() - t0)
    return result


# ── Helper: pre-compute derived metrics ──────────────────────────────────────

def _pct_off_high(q: dict):
    hi, price = q.get("week52_high"), q.get("current_price")
    if isinstance(hi, (int, float)) and isinstance(price, (int, float)) and hi:
        return round((price - hi) / hi * 100, 2)
    return None

def _pct_above_low(q: dict):
    lo, price = q.get("week52_low"), q.get("current_price")
    if isinstance(lo, (int, float)) and isinstance(price, (int, float)) and lo:
        return round((price - lo) / lo * 100, 2)
    return None

def _pct(v) -> str | None:
    """Convert a decimal like 0.145 → '14.5%'. Returns None if not a number."""
    if isinstance(v, (int, float)):
        return f"{round(v * 100, 1)}%"
    return None

def _crore(v) -> str | None:
    """Convert raw INR market cap to ₹ Crore string."""
    if isinstance(v, (int, float)) and v:
        cr = v / 1e7
        if cr >= 1_00_000:
            return f"₹{cr/1_00_000:.2f} Lakh Cr"
        if cr >= 1_000:
            return f"₹{round(cr):,} Cr"
        return f"₹{cr:.0f} Cr"
    return None

def _rsi_zone(rsi) -> str:
    if not isinstance(rsi, (int, float)):
        return "N/A"
    if rsi < 30:
        return f"{rsi:.1f} — Oversold (potential bounce zone)"
    if rsi > 70:
        return f"{rsi:.1f} — Overbought (may pull back)"
    return f"{rsi:.1f} — Neutral (no extreme signal)"

def _peg(q: dict) -> str | None:
    pe = q.get("pe_ratio")
    eg = q.get("earnings_growth")
    if isinstance(pe, (int, float)) and isinstance(eg, (int, float)) and eg > 0:
        peg = pe / (eg * 100)
        label = "attractive" if peg < 1 else ("fair" if peg < 2 else "stretched")
        return f"{peg:.2f} ({label}; <1 = undervalued for growth)"
    return None

_NA = "Not available"

def _vs_sector_pct(stock_val, sector_val, label: str) -> str | None:
    """Precompute a 'X% premium/discount to sector median' string — the model
    must never estimate this comparison itself."""
    if not isinstance(stock_val, (int, float)) or not isinstance(sector_val, (int, float)) or not sector_val:
        return None
    diff_pct = round((stock_val / sector_val - 1) * 100, 1)
    if abs(diff_pct) < 1:
        return f"in line with sector median {label} of {sector_val}"
    direction = "premium to" if diff_pct > 0 else "discount to"
    return f"{abs(diff_pct)}% {direction} sector median {label} of {sector_val}"

def _vs_sector_pp(stock_val, sector_val, label: str) -> str | None:
    """Precompute a percentage-point gap for already-percentage metrics (ROE, margin, growth)."""
    if not isinstance(stock_val, (int, float)) or not isinstance(sector_val, (int, float)):
        return None
    gap_pp = round((stock_val - sector_val) * 100, 1)
    if abs(gap_pp) < 0.5:
        return f"in line with sector median {label} of {round(sector_val * 100, 1)}%"
    direction = "above" if gap_pp > 0 else "below"
    return f"{abs(gap_pp)}pp {direction} sector median {label} of {round(sector_val * 100, 1)}%"

def _fill_na(d: dict) -> dict:
    """Structural half of the grounding contract: any missing scalar becomes the
    literal string 'Not available' so the model has nothing left to estimate."""
    out = {}
    for k, v in d.items():
        if v is None:
            out[k] = _NA
        elif isinstance(v, dict):
            out[k] = _fill_na(v)
        else:
            out[k] = v
    return out

def _build_context(quote: dict, hist: dict, sentiment: dict, signals: list[str], peer_avg: dict | None = None) -> dict:
    """Pre-compute all derived metrics so the AI explains rather than calculates.
    Every comparison to a sector benchmark is computed here in Python — the model
    only ever restates a number it was handed, never infers or recalls one."""
    price  = quote.get("current_price")
    hi52   = quote.get("week52_high")
    lo52   = quote.get("week52_low")
    rsi    = hist.get("latest_rsi")
    pos    = sentiment.get("positive", 0)
    neg    = sentiment.get("negative", 0)
    total  = pos + neg
    sent_ratio = f"{pos}/{total} positive" if total else "N/A"

    peer_avg = peer_avg or {}
    sector_comparison = {
        "sector_median_pe":        peer_avg.get("pe_ratio"),
        "pe_vs_sector":            _vs_sector_pct(quote.get("pe_ratio"), peer_avg.get("pe_ratio"), "P/E"),
        "sector_median_pb":        peer_avg.get("pb_ratio"),
        "pb_vs_sector":            _vs_sector_pct(quote.get("pb_ratio"), peer_avg.get("pb_ratio"), "P/B"),
        "sector_median_roe":       _pct(peer_avg.get("roe")),
        "roe_vs_sector":           _vs_sector_pp(quote.get("roe"), peer_avg.get("roe"), "ROE"),
        "sector_median_margin":    _pct(peer_avg.get("profit_margin")),
        "margin_vs_sector":        _vs_sector_pp(quote.get("profit_margin"), peer_avg.get("profit_margin"), "profit margin"),
        "sector_median_rev_growth": _pct(peer_avg.get("revenue_growth")),
        "rev_growth_vs_sector":    _vs_sector_pp(quote.get("revenue_growth"), peer_avg.get("revenue_growth"), "revenue growth"),
        "sector_median_de":        peer_avg.get("debt_to_equity"),
        "de_vs_sector":            _vs_sector_pct(quote.get("debt_to_equity"), peer_avg.get("debt_to_equity"), "debt/equity"),
    }

    ctx = {
        # Identity
        "company":      quote.get("company_name"),
        "ticker":       quote.get("ticker"),
        "sector":       quote.get("sector"),
        "industry":     quote.get("industry"),
        "market_cap":   _crore(quote.get("market_cap")),

        # Price & 52W range
        "current_price_inr":    f"₹{price:,.2f}" if isinstance(price, (int, float)) else None,
        "week52_high_inr":      f"₹{hi52:,.2f}"  if isinstance(hi52, (int, float))  else None,
        "week52_low_inr":       f"₹{lo52:,.2f}"  if isinstance(lo52, (int, float))  else None,
        "pct_below_52w_high":   f"{_pct_off_high(quote)}% (distance from peak)"  if _pct_off_high(quote) else None,
        "pct_above_52w_low":    f"{_pct_above_low(quote)}% (recovery from trough)" if _pct_above_low(quote) else None,

        # Valuation ratios
        "pe_ratio":             quote.get("pe_ratio"),
        "forward_pe":           quote.get("forward_pe"),
        "pb_ratio":             quote.get("pb_ratio"),
        "peg_ratio":            _peg(quote),
        "eps_inr":              quote.get("eps"),
        "dividend_yield":       _pct(quote.get("dividend_yield")),

        # Profitability
        "roe":                  _pct(quote.get("roe")),
        "profit_margin":        _pct(quote.get("profit_margin")),
        "revenue_growth_yoy":   _pct(quote.get("revenue_growth")),
        "earnings_growth_yoy":  _pct(quote.get("earnings_growth")),

        # Balance sheet — stored as "debt is X% of equity" (100% = D/E ratio of 1.0)
        "debt_to_equity_pct":   f"{quote.get('debt_to_equity'):.0f}%" if isinstance(quote.get("debt_to_equity"), (int, float)) else None,

        # Technicals
        "rsi_14":               _rsi_zone(rsi),
        "period_return":        f"{hist.get('pct_change'):.1f}%" if isinstance(hist.get("pct_change"), (int, float)) else None,
        "annualised_volatility": f"{hist.get('volatility_pct'):.1f}%" if isinstance(hist.get("volatility_pct"), (int, float)) else None,

        # Sentiment
        "news_sentiment":       sentiment.get("label"),
        "news_ratio":           sent_ratio,

        # Sector benchmark — every comparison already computed in Python
        "sector_comparison":    sector_comparison,

        # Pre-flagged signals
        "analyst_signals":      signals,
    }
    return _fill_na(ctx)


# ── Shared grounding fetch for analyse_stock/diagnose_health ─────────────────

async def fetch_ai_context(ticker: str):
    """Quote + 6mo history + news + peer-average fetch shared by
    analyse_stock/diagnose_health's callers — both routers/stocks.py's
    /ai-summary and /health-diagnosis endpoints and the background
    pre-warm task (services/prewarm_service.py) need the exact same inputs,
    just to feed a different single ai_service call each, so this lives
    once here rather than being duplicated across each caller. Returns
    None if the quote itself is unavailable."""
    quote, hist = await asyncio.gather(
        stock_service.get_quote(ticker),
        stock_service.get_history(ticker, "6mo"),
    )
    if "error" in quote and "current_price" not in quote:
        return None
    signals = stock_service.ratio_signals(quote)
    peer_data, news_data = await asyncio.gather(
        peer_service.get_peer_comparison(ticker, quote.get("sector", ""), quote.get("industry")),
        news_service.get_news_and_sentiment(ticker, quote.get("company_name")),
    )
    peer_avg = peer_data.get("sector_avg", {})
    return quote, hist, signals, news_data["sentiment"], news_data["articles"], peer_avg


# ── 1. Stock analysis ─────────────────────────────────────────────────────────

_AI_CACHE_TTL_HOURS = 20  # regenerate analysis once per day


async def analyse_stock(quote: dict, signals: list[str], hist: dict, sentiment: dict, peer_avg: dict | None = None) -> dict:
    from app.services import cache_service
    ticker = quote.get("ticker", "unknown")
    cache_key = f"analyse_stock:{ticker}:{_p_analysis.VERSION}"
    if (cached := await cache_service.get(cache_key, ttl_hours=_AI_CACHE_TTL_HOURS)) is not None:
        logger.info("AI analysis cache hit: %s", ticker)
        return cached

    ctx = _build_context(quote, hist, sentiment, signals, peer_avg)

    user = json.dumps(ctx, default=str)
    from app.schemas import AnalysisResponse
    # 3200, not 2800: measured real completions across several tickers
    # (2026-08-27) ranged 2012-2800+, with RELIANCE.NS actually hitting the
    # old 2800 ceiling and truncating (finish_reason="length") — a truncated
    # response can't parse as JSON, so that's a wasted full generation.
    # Raised, not lowered, specifically to stop that failure mode for
    # verbose tickers.
    result = await _chat_json(_p_analysis.SYSTEM, user, max_tokens=3200, schema=AnalysisResponse)
    if "error" not in result:
        await cache_service.set(cache_key, result, model=settings.openrouter_model)
    return result


# ── 2. Company health diagnosis ───────────────────────────────────────────────

async def diagnose_health(quote: dict, hist: dict, sentiment: dict, articles: list[dict], peer_avg: dict | None = None) -> dict:
    from app.services import cache_service
    ticker = quote.get("ticker", "unknown")
    cache_key = f"health:{ticker}:{_p_health.VERSION}"
    if (cached := await cache_service.get(cache_key, ttl_hours=_AI_CACHE_TTL_HOURS)) is not None:
        logger.info("Health cache hit: %s", ticker)
        return cached

    ctx = _build_context(quote, hist, sentiment, [], peer_avg)
    ctx["recent_headlines"] = [a["title"] for a in articles[:10]]
    user = json.dumps(ctx, default=str)
    from app.schemas import HealthResponse
    # 1500, not 1800: measured real completions across several tickers
    # (2026-08-27) ranged 935-1228 with zero truncations — comfortable
    # margin to trim from, unlike analyse_stock's ceiling above.
    result = await _chat_json(_p_health.SYSTEM, user, max_tokens=1500, schema=HealthResponse)
    if "error" not in result:
        await cache_service.set(cache_key, result, model=settings.openrouter_model)
    return result


# ── 3. Grounded Q&A ───────────────────────────────────────────────────────────

# Keyword buckets for the Ask AI intent classifier — deliberately coarse.
# A question hitting both buckets, or neither, resolves to "general" (see
# _classify_intent) rather than guessing: losing grounding data the model
# actually needed is worse than missing a pruning/routing optimization.
_RATIO_KEYWORDS = (
    "p/e", "pe ratio", "peg", "p/b", "debt", "d/e", "dividend", "margin",
    "rsi", "price", "valuation", "eps", "roe", "market cap",
)
_NEWS_KEYWORDS = (
    "news", "why", "sentiment", "management", "acquisition", "rumor",
    "rumour", "deal", "event", "announce",
)


def _classify_intent(question: str) -> str:
    """Cheap keyword classifier used for both context pruning and model
    routing. Biased toward "general" (= full context, default routing) on
    any ambiguity."""
    q = question.lower()
    is_ratio = any(k in q for k in _RATIO_KEYWORDS)
    is_news = any(k in q for k in _NEWS_KEYWORDS)
    if is_ratio and not is_news:
        return "ratios"
    if is_news and not is_ratio:
        return "news"
    return "general"


def _build_ask_grounding(
    quote: dict | None, hist: dict | None, articles: list[dict] | None,
    bulk_deals: list[dict] | None, intent: str,
) -> dict:
    """Shared grounding-dict builder for answer() and stream_answer(). Pulls
    every field from data the caller already fetched — no network calls in
    here (the router does one pass: quote/history/bulk-deals in parallel,
    then news once the company name is known — see routers/ai.py).

    `intent` (from _classify_intent) controls the one pruning lever that
    actually moves prompt size: a "ratios" question trims recent_news to 3
    items when more are available, since news detail rarely matters for a
    valuation question. Every other intent — including any ambiguous
    question — keeps the full 12-article window."""
    if not quote:
        return {}

    grounding: dict = {
        "company_name": quote.get("company_name"),
        "ticker": quote.get("ticker"),
        "sector": quote.get("sector"),
        "industry": quote.get("industry"),
        "current_price_inr": quote.get("current_price"),
        "previous_close_inr": quote.get("previous_close"),
        "day_high_inr": quote.get("day_high"),
        "day_low_inr": quote.get("day_low"),
        "week52_high_inr": quote.get("week52_high"),
        "week52_low_inr": quote.get("week52_low"),
        "market_cap_inr": quote.get("market_cap"),
        "pe_ratio": quote.get("pe_ratio"),
        "forward_pe": quote.get("forward_pe"),
        "pb_ratio": quote.get("pb_ratio"),
        "eps": quote.get("eps"),
        "roe": quote.get("roe"),
        "debt_to_equity": quote.get("debt_to_equity"),
        "profit_margin": quote.get("profit_margin"),
        "revenue_growth": quote.get("revenue_growth"),
        "earnings_growth": quote.get("earnings_growth"),
        "dividend_yield": quote.get("dividend_yield"),
        "beta": quote.get("beta"),
        "volume_today": quote.get("volume"),
        "avg_volume_3mo": quote.get("avg_volume"),
        "float_shares": quote.get("float_shares"),
        "shares_outstanding": quote.get("shares_outstanding"),
        "held_by_insiders_pct": quote.get("held_by_insiders_pct"),
        "held_by_institutions_pct": quote.get("held_by_institutions_pct"),
        "short_ratio": quote.get("short_ratio"),
        "current_leadership": quote.get("officers"),
        "company_summary": quote.get("summary"),
    }
    if hist:
        grounding["return_pct_3mo"] = hist.get("pct_change")
        grounding["rsi_14"] = hist.get("latest_rsi")
        grounding["annualised_volatility_pct"] = hist.get("volatility_pct")

    # Institutional & insider data (may be absent for Indian stocks)
    if quote.get("institutional_holders"):
        grounding["top_institutional_holders"] = quote["institutional_holders"]
    if quote.get("mutualfund_holders"):
        grounding["top_mutualfund_holders"] = quote["mutualfund_holders"]
    if quote.get("insider_transactions"):
        grounding["recent_insider_transactions"] = quote["insider_transactions"]

    if articles:
        cap = 3 if (intent == "ratios" and len(articles) > 5) else 12
        grounding["recent_news"] = [
            {
                "title": a["title"],
                "publisher": a.get("publisher", ""),
                "sentiment_score": a.get("sentiment", 0),
            }
            for a in articles[:cap]
        ]

    # Real NSE bulk/block deals for this ticker specifically — the
    # "top_institutional_holders"/"insider_transactions" fields above are
    # yfinance-era leftovers that IndianAPI never populates for Indian
    # stocks, so bulk-deal questions always fell through to "not available"
    # even though this exact data already powers /api/market/bulk-deals
    # elsewhere in the app.
    if bulk_deals:
        grounding["recent_bulk_deals"] = [
            {
                "date": d.get("date"),
                "entity": d.get("entity"),
                "deal_type": d.get("deal_type"),
                "quantity": d.get("quantity"),
                "price_inr": d.get("price"),
                "value_cr": d.get("value_cr"),
                "exchange": d.get("exchange"),
            }
            for d in bulk_deals
        ]

    return grounding


async def answer(
    question: str,
    quote: dict | None,
    hist: dict | None,
    articles: list[dict] | None = None,
    bulk_deals: list[dict] | None = None,
) -> dict:
    intent = _classify_intent(question)
    grounding = _build_ask_grounding(quote, hist, articles, bulk_deals, intent)
    user = json.dumps({"question": question, "context": grounding}, default=str)
    logger.debug(
        "ask context: ticker=%s intent=%s user_tokens_est=%d",
        quote.get("ticker") if quote else None, intent, len(user) // 4,
    )
    from app.schemas import AskResponse
    return await _chat_json(_p_ask.ANSWER_SYSTEM, user, max_tokens=900, schema=AskResponse)


async def stream_answer(
    question: str,
    quote: dict | None,
    hist: dict | None,
    articles: list[dict] | None = None,
    bulk_deals: list[dict] | None = None,
) -> AsyncGenerator[str, None]:
    """Streaming counterpart to answer() via OpenRouter's SSE stream — no
    schema validation and no repair-retry (a schema can't be validated before
    the full response has arrived). Raises if the stream can't be opened;
    routers/ai.py's /ask-stream turns that into an error response.

    Output format is NOT pure JSON: plain prose answer text, then a literal
    "___METADATA___" delimiter line, then a trailing single-line JSON blob
    — see ANSWER_STREAM_SYSTEM. response_format is intentionally omitted
    because of this (JSON mode requires the whole completion to be JSON).
    """
    if not settings.openrouter_api_key:
        raise RuntimeError("OPENROUTER_API_KEY not configured")
    intent = _classify_intent(question)
    grounding = _build_ask_grounding(quote, hist, articles, bulk_deals, intent)
    user = json.dumps({"question": question, "context": grounding}, default=str)
    logger.debug(
        "ask-stream context: ticker=%s intent=%s user_tokens_est=%d",
        quote.get("ticker") if quote else None, intent, len(user) // 4,
    )

    payload = {
        "model": settings.openrouter_model,
        "messages": [
            {"role": "system", "content": _p_ask.ANSWER_STREAM_SYSTEM},
            {"role": "user", "content": user},
        ],
        "temperature": _TEMP_STRUCTURED,
        "max_tokens": 900,
        "stream": True,
        "reasoning": {"enabled": False},
    }
    async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as http:
        async with http.stream("POST", _OPENROUTER_URL, json=payload, headers=_openrouter_headers()) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                # SSE: "data: {...}" events, ": OPENROUTER PROCESSING" keep-alive
                # comments, and a final "data: [DONE]".
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "error" in event:
                    raise RuntimeError(f"OpenRouter stream error: {event['error']}")
                choices = event.get("choices") or []
                delta = (choices[0].get("delta") or {}).get("content") if choices else None
                if delta:
                    yield delta


# ── 3b. Free-form chat (no ticker required) ──────────────────────────────────

async def chat(message: str, history_text: str, grounding: dict) -> dict:
    """Free-form Indian stock-market chat. Grounded in live data for any stock
    mentioned in the current message (via `grounding`); conversational for
    general market questions that cite no stock-specific numbers."""
    parts = []
    if history_text:
        parts.append(f"CONVERSATION SO FAR:\n{history_text}")
    if grounding:
        parts.append(f"LIVE DATA (INR, use for any stock-specific numbers):\n{json.dumps(grounding, default=str)}")
    parts.append(f"CURRENT MESSAGE: {message}")
    user = "\n\n".join(parts)
    from app.schemas import ChatResponse
    return await _chat_json(_p_chat.SYSTEM, user, max_tokens=2000, schema=ChatResponse)


# ── 4. Document analysis ──────────────────────────────────────────────────────

_DOC_CACHE_TTL = 4 * 3600  # 4 hours — same PDF content returns cached result


def _doc_cache_key(text: str, model: str) -> str:
    return "doc:analysis:" + hashlib.sha256((text[:9000] + model + _p_document.VERSION).encode()).hexdigest()[:20]


async def analyze_document(text: str, company: str | None = None, model: str = "deepseek") -> dict:
    """Deep analysis of an uploaded concall transcript / annual report / investor presentation."""
    model = model.lower()

    # ── Redis doc cache — same PDF + model → instant result, no API call ────
    cache_key = _doc_cache_key(text, model)
    try:
        from app.core.cache import cache as _redis_cache
        hit = _redis_cache.get(cache_key)
        if hit:
            logger.debug("Doc cache hit: %s", cache_key)
            return hit
    except Exception as exc:
        # Soft failure by design (a cache miss is always survivable), but
        # logged rather than swallowed silently — see _save() below for what
        # a silent swallow here cost us.
        logger.warning("Doc cache read failed for %s: %s", cache_key, exc)

    # ── Semaphore — queue excess concurrent requests, never let them all pile ─
    async with _doc_semaphore():
        from app.schemas import DocumentAnalysisResponse
        user = f"Company context: {company or 'Extract from document'}\n\n--- DOCUMENT START ---\n{text[:9000]}\n--- DOCUMENT END ---"
        system = _p_document.SYSTEM

        # In-process prompt cache — keyed on (system, user + model) so the two
        # named quality tiers can't collide and silently return each other's
        # cached result for the same document.
        cache_lookup_key = user + model
        cached = _prompt_cache.get(system, cache_lookup_key)
        if cached is not None:
            return cached

        def _save(result: dict) -> dict:
            _prompt_cache.set(system, cache_lookup_key, result)
            try:
                from app.core.cache import cache as _rc
                _rc.set(cache_key, result, ttl=_DOC_CACHE_TTL)
            except Exception as exc:
                # A failed cache write must never fail the analysis the user
                # already paid for — but it must be visible. This swallow
                # previously hid a hard TypeError (Cache.set had no `ttl`
                # parameter), which meant this cache never worked at all and
                # every repeat document analysis silently re-billed a full
                # LLM call.
                logger.warning("Doc cache write failed for %s: %s", cache_key, exc)
            return result

        # "deepseek" (Deep Reasoning) gets a larger output budget than the
        # other legacy tier ids — same model either way.
        max_tokens = 3500 if model == "deepseek" else 3000
        result = await _chat_json(system, user, max_tokens=max_tokens, schema=DocumentAnalysisResponse)
        if "error" not in result:
            _save(result)
        return result


async def ask_document(text: str, question: str, company: str | None = None) -> dict:
    """Answer a specific question about an uploaded document, grounded in the document text."""
    user = json.dumps({
        "company": company or "Unknown",
        "question": question,
        "document": text,
    }, default=str)
    from app.schemas import AskResponse
    return await _chat_json(_p_ask.ASK_DOCUMENT_SYSTEM, user, max_tokens=900, schema=AskResponse)


async def review_portfolio(context: str) -> dict:
    """Structured portfolio review — an overall verdict, 3-4 typed observations
    (each with a reasoned insight and a concrete action), and a per-holding
    news sentiment read (green/red flag friendly). Uncached at this layer — the
    router (routers/portfolio.py) does its own content-addressed caching with
    an explicit "Run again" bypass, so "uncached" here just means every call
    into this function is a genuine model pass."""
    from app.schemas import PortfolioReviewResponse
    result = await _chat_json(
        _p_portfolio.REVIEW_SYSTEM, context, max_tokens=1800, use_cache=False,
        temperature=_TEMP_CONVERSATIONAL, schema=PortfolioReviewResponse,
    )

    verdict = str(result.get("verdict") or "").strip() or None
    obs = result.get("observations")
    clean: list[dict] = []
    if isinstance(obs, list):
        for o in obs[:4]:
            if not isinstance(o, dict):
                continue
            sev = o.get("severity")
            title = str(o.get("title") or "").strip()
            insight = str(o.get("insight") or "").strip()
            action = str(o.get("action") or "").strip()
            if title and action:
                clean.append({
                    "severity": sev if sev in ("risk", "opportunity", "neutral") else "neutral",
                    "title": title,
                    "insight": insight,
                    "action": action,
                })

    sentiment: list[dict] = []
    raw_sentiment = result.get("holdings_sentiment")
    if isinstance(raw_sentiment, list):
        for s in raw_sentiment:
            if not isinstance(s, dict):
                continue
            ticker = str(s.get("ticker") or "").strip()
            sent = s.get("sentiment")
            headline = str(s.get("headline") or "").strip()
            reason = str(s.get("reason") or "").strip()
            if ticker and headline:
                sentiment.append({
                    "ticker": ticker,
                    "sentiment": sent if sent in ("positive", "negative", "neutral") else "neutral",
                    "headline": headline,
                    "reason": reason,
                })

    return {"verdict": verdict, "observations": clean, "holdings_sentiment": sentiment}


async def ask_portfolio(question: str, context: str) -> dict:
    """Portfolio-grounded Q&A: the user's holdings snapshot IS the grounding.
    Returns {"answer": str, "followups": [str, str]}. Uncached — the
    snapshot is live data, so every ask deserves a fresh model pass."""
    user = f"PORTFOLIO SNAPSHOT:\n{context}\n\nQUESTION: {question}"
    result = await _chat_json(
        _p_portfolio.ASK_SYSTEM, user, max_tokens=900, use_cache=False,
        temperature=_TEMP_CONVERSATIONAL,
    )
    answer = str(result.get("answer") or "").strip()
    followups = [str(f).strip() for f in (result.get("followups") or []) if str(f).strip()][:2]
    if not answer:
        return {"answer": None, "followups": []}
    return {"answer": answer, "followups": followups}
