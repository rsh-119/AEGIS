"""/api/ai/* — grounded Q&A endpoint."""

import asyncio
import logging
import time

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.config import get_settings
from app.middleware.rate_limiter import AI_LIMIT, limiter, user_or_ip_key
from app.schemas import AskRequest
from app.services import ai_service, bulk_deals_service, news_service, stock_service

settings = get_settings()

router = APIRouter(prefix="/api/ai", tags=["ai"])
logger = logging.getLogger(__name__)

_AI_UNAVAILABLE = "AI temporarily unavailable. Try again in a few minutes."


async def _gather_ask_context(
    ticker: str,
) -> tuple[dict | None, dict | None, list[dict], list[dict]]:
    """Single-pass fetch for Ask AI — quote, history, and bulk deals run in
    parallel (Stage 1, none of the three depend on each other); news depends
    on the company name resolved from `quote`, so it runs after (Stage 2).
    Returns (quote, hist, articles, bulk_deals) — quote is None on a
    resolution error (bad/unknown ticker)."""
    quote, hist, all_deals = await asyncio.gather(
        stock_service.get_quote(ticker),
        stock_service.get_history(ticker, "3mo"),
        bulk_deals_service.get_bulk_deals(limit=75),
    )
    if "error" in quote:
        return None, None, [], []

    bare = ticker.replace(".NS", "").replace(".BO", "")
    bulk_deals = [d for d in all_deals if d.get("symbol") == bare][:10]

    company = quote.get("company_name")
    news_data = await news_service.get_news_and_sentiment(ticker, company)
    articles = news_data.get("articles", [])

    return quote, hist, articles, bulk_deals


@router.post("/ask")
@limiter.limit(AI_LIMIT, key_func=user_or_ip_key)
async def ask(request: Request, response: Response, body: AskRequest):
    quote = hist = bulk_deals = None
    articles: list[dict] = []
    if body.ticker:
        t0 = time.monotonic()
        quote, hist, articles, bulk_deals = await _gather_ask_context(body.ticker)
        logger.info(
            "ask pre_fetch_ms=%.0f ticker=%s", (time.monotonic() - t0) * 1000, body.ticker
        )

    result = ai_service.public_result(
        await ai_service.answer(body.question, quote, hist, articles, bulk_deals)
    )
    return {"question": body.question, **result}


@router.post("/ask-stream")
@limiter.limit(AI_LIMIT, key_func=user_or_ip_key)
async def ask_stream(request: Request, response: Response, body: AskRequest):
    """Streaming counterpart to /ask — see ai_service.stream_answer().

    We wait for the first chunk *before* committing to a StreamingResponse:
    HTTP headers can't be un-sent once streaming starts, so this is the only
    point where a failure can still become a clean JSON error response.

    Content-Type is text/event-stream per spec, but the payload is raw
    decoded text chunks (no "data: " SSE framing) — the frontend reads this
    via fetch + ReadableStream, not the native EventSource API.
    """
    quote = hist = bulk_deals = None
    articles: list[dict] = []
    if body.ticker:
        t0 = time.monotonic()
        quote, hist, articles, bulk_deals = await _gather_ask_context(body.ticker)
        logger.info(
            "ask-stream pre_fetch_ms=%.0f ticker=%s",
            (time.monotonic() - t0) * 1000, body.ticker,
        )

    if not settings.openrouter_api_key:
        return JSONResponse({"question": body.question, "error": _AI_UNAVAILABLE})

    gen = ai_service.stream_answer(body.question, quote, hist, articles, bulk_deals)
    try:
        first_chunk = await asyncio.wait_for(anext(gen), timeout=settings.ai_timeout_seconds)
    except Exception as e:
        logger.warning("ask-stream failed before first chunk (ticker=%s): %s", body.ticker, e)
        await gen.aclose()
        return JSONResponse({"question": body.question, "error": _AI_UNAVAILABLE})

    async def _emit():
        yield first_chunk
        async for chunk in gen:
            yield chunk

    return StreamingResponse(_emit(), media_type="text/event-stream")


@router.get("/diagnostics")
async def diagnostics():
    """AI call observability — calls served by model (or prompt cache),
    average latency, and how often schema validation needed a repair retry.
    Process-lifetime in-memory counters, not persisted across restarts."""
    return {
        "providers": ai_service.get_provider_stats(),
        "schema_repairs": ai_service.get_repair_counts(),
    }
