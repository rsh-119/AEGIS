"""
alert_service.py — background evaluator that makes price alerts fire.

Users create rows in `price_alerts` (routers/alerts.py) and the frontend
alerts page polls /api/alerts every 30s, showing any row with `triggered_at`
set under "Triggered". This task is what sets `triggered_at`: it periodically
reads every active, not-yet-triggered alert, looks up a price for each
distinct ticker, and stamps the alerts whose condition is met.

Semantics (match the frontend's buckets):
  - "above" fires when price >= target_price; "below" when price <= target.
  - Firing sets `triggered_at` only. `is_active` stays True so the alert sits
    in the "Triggered" bucket until the user dismisses it (POST /dismiss sets
    is_active=False) or edits the target (PATCH resets triggered_at).

Cost — IndianAPI is metered (~10k/month), so prices come from:
  1. IndianAPI's batch live-price endpoint, one request per 40 distinct
     tickers per exchange per pass (never per-ticker /stock calls), bounded by
     a hard per-IST-day budget (settings.alert_eval_daily_upstream_budget).
  2. Otherwise, the shared `quote:{ticker}` cache that stock pages already
     fill (stock_service.get_quote, 1h TTL). Reading it is free.
  At the defaults (15-min passes, ~25 passes/trading day, budget 60/day) the
  worst case is ~1,300 calls/month, and only ~550 while alerts span <= 40
  NSE tickers.

Schedule — prices can't move outside NSE hours, so passes run only while
market_service.is_market_hours() is true, plus one pass after close on each
trading day to catch the closing print. The clock check itself is free.

Batch endpoint caveat (see indianapi_service.batch_live_price): one invalid
symbol fails its whole chunk. Alerts whose quote lookup failed at creation
(routers/alerts.py stores company_name == ticker in that case) are treated
as unverified and are evaluated from the cache only, never put in a batch.
Symbols in market_service._BATCH_EXCLUDE are kept out for the same reason.

Single-process by design (Render free tier, WEB_CONCURRENCY=1), like
HomeRefreshTask. The UPDATE is still guarded on the row's current state, so
a concurrent PATCH/dismiss from the user always wins over a stale evaluation.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select, update

from app.core.cache import cache
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models import PriceAlert

logger = logging.getLogger(__name__)

_BATCH_CHUNK = 40          # matches indianapi_service.batch_live_price default
_STARTUP_DELAY = 30        # seconds — let the app finish booting first


@dataclass(frozen=True)
class _AlertRow:
    id: int
    ticker: str
    company_name: str | None
    alert_type: str
    target_price: float

    @property
    def verified(self) -> bool:
        return bool(self.company_name) and self.company_name != self.ticker


def is_crossed(alert_type: str, price: float | None, target: float) -> bool:
    if price is None or price <= 0:
        return False
    if alert_type == "above":
        return price >= target
    if alert_type == "below":
        return price <= target
    return False


def _cached_price(ticker: str) -> float | None:
    q = cache.get(f"quote:{ticker}")
    if not isinstance(q, dict) or "error" in q:
        return None
    try:
        p = float(q.get("current_price") or 0)
    except (TypeError, ValueError):
        return None
    return p or None


class AlertEvaluatorTask:
    def __init__(self) -> None:
        self._running = False
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._post_close_done: date | None = None
        self._budget_day: date | None = None
        self._budget_used = 0

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self) -> None:
        settings = get_settings()
        if self._running or not settings.alert_eval_enabled:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="alert-evaluator")
        logger.info(
            "AlertEvaluatorTask started — every %ds in market hours, budget %d calls/day",
            settings.alert_eval_interval_seconds, settings.alert_eval_daily_upstream_budget,
        )

    def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("AlertEvaluatorTask stopped")

    async def maybe_run(self, now: datetime | None = None) -> int | None:
        """Run a pass if the clock says one is due. Returns the number of
        alerts triggered, or None when no pass was due."""
        from app.services.market_service import _IST, _MARKET_CLOSE, is_market_hours

        now = now.astimezone(_IST) if now else datetime.now(_IST)
        if is_market_hours(now):
            return await self.run_pass(now)
        trading_day = is_market_hours(now.replace(hour=12, minute=0))
        if trading_day and now.time() > _MARKET_CLOSE and self._post_close_done != now.date():
            self._post_close_done = now.date()
            return await self.run_pass(now)
        return None

    async def run_pass(self, now: datetime) -> int:
        async with self._lock:
            alerts = await self._load_pending()
            if not alerts:
                return 0
            prices = await self._prices_for(alerts, now.date())
            due = [a for a in alerts if is_crossed(a.alert_type, prices.get(a.ticker), a.target_price)]
            fired = await self._mark_triggered(due)
            logger.info(
                "AlertEvaluator: %d pending alerts, %d tickers priced, %d triggered",
                len(alerts), len(prices), fired,
            )
            return fired

    # ── Internals ─────────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        await asyncio.sleep(_STARTUP_DELAY)
        interval = max(60, get_settings().alert_eval_interval_seconds)
        while self._running:
            try:
                await self.maybe_run()
            except Exception as exc:
                logger.warning("AlertEvaluator: pass failed — %s", exc)
            await asyncio.sleep(interval)

    async def _load_pending(self) -> list[_AlertRow]:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(
                    PriceAlert.id, PriceAlert.ticker, PriceAlert.company_name,
                    PriceAlert.alert_type, PriceAlert.target_price,
                ).where(PriceAlert.is_active.is_(True), PriceAlert.triggered_at.is_(None))
            )).all()
        return [_AlertRow(*r) for r in rows]

    def _take_budget(self, today: date, calls: int) -> bool:
        if self._budget_day != today:
            self._budget_day, self._budget_used = today, 0
        limit = get_settings().alert_eval_daily_upstream_budget
        if self._budget_used + calls > limit:
            return False
        self._budget_used += calls
        return True

    async def _prices_for(self, alerts: list[_AlertRow], today: date) -> dict[str, float]:
        from app.services import indianapi_service
        from app.services.market_service import _BATCH_EXCLUDE
        from app.services.stock_service import bare_ticker

        tickers = sorted({a.ticker for a in alerts})
        batchable = sorted({
            a.ticker for a in alerts
            if a.verified and bare_ticker(a.ticker) not in _BATCH_EXCLUDE
            and (a.ticker.endswith(".NS") or a.ticker.endswith(".BO"))
        })
        prices: dict[str, float] = {}

        if batchable and get_settings().indianapi_enabled and not indianapi_service.indianapi_blocked():
            for exchange, suffix in (("NSE", ".NS"), ("BSE", ".BO")):
                group = [bare_ticker(t) for t in batchable if t.endswith(suffix)]
                if not group:
                    continue
                if not self._take_budget(today, math.ceil(len(group) / _BATCH_CHUNK)):
                    logger.info("AlertEvaluator: daily upstream budget spent — %s from cache only", exchange)
                    continue
                rows = await indianapi_service.batch_live_price(group, exchange=exchange, chunk_size=_BATCH_CHUNK)
                for sym, row in (rows or {}).items():
                    try:
                        ltp = float((row or {}).get("ltp") or 0)
                    except (TypeError, ValueError, AttributeError):
                        continue
                    if ltp > 0:
                        prices[f"{str(sym).upper()}{suffix}"] = ltp

        for t in tickers:
            if t not in prices and (p := _cached_price(t)) is not None:
                prices[t] = p
        return prices

    async def _mark_triggered(self, due: list[_AlertRow]) -> int:
        if not due:
            return 0
        fired = 0
        stamp = datetime.utcnow()   # naive UTC, matching the rest of the models
        async with AsyncSessionLocal() as db:
            for a in due:
                # Guarded on the state we evaluated: if the user edited the
                # target, paused, dismissed or deleted it meanwhile, skip.
                res = await db.execute(
                    update(PriceAlert)
                    .where(
                        PriceAlert.id == a.id,
                        PriceAlert.is_active.is_(True),
                        PriceAlert.triggered_at.is_(None),
                        PriceAlert.alert_type == a.alert_type,
                        PriceAlert.target_price == a.target_price,
                    )
                    .values(triggered_at=stamp)
                )
                fired += res.rowcount or 0
            await db.commit()
        return fired


# Module-level singleton started by main.py
alert_evaluator = AlertEvaluatorTask()
