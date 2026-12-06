"""Price-alert evaluator (services/alert_service.py): alerts actually fire.

IndianAPI is never reached: batch_live_price is replaced with a recorder, and
the quote cache is the real Redis test db.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.cache import cache
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.models import PriceAlert
from app.services import indianapi_service
from app.services.alert_service import AlertEvaluatorTask, is_crossed

IST = ZoneInfo("Asia/Kolkata")
# Wed 2026-12-09 — an ordinary trading day.
IN_HOURS = datetime(2026, 12, 9, 11, 0, tzinfo=IST)


@pytest.fixture
def live_prices(monkeypatch):
    """Turn IndianAPI 'on' and serve batch prices from a dict; records calls."""
    settings = get_settings()
    monkeypatch.setattr(settings, "indianapi_enabled", True)
    monkeypatch.setattr(settings, "alert_eval_daily_upstream_budget", 60)
    feed: dict[str, float] = {}
    calls: list[tuple[str, list[str]]] = []

    async def fake_batch(symbols, exchange="NSE", chunk_size=40):
        calls.append((exchange, list(symbols)))
        return {s: {"ltp": feed[s]} for s in symbols if s in feed}

    monkeypatch.setattr(indianapi_service, "batch_live_price", fake_batch)
    return feed, calls


@pytest_asyncio.fixture
async def make_alert(user_a):
    async def _make(ticker="ITC.NS", alert_type="above", target=500.0, *,
                    company_name="ITC Ltd", is_active=True, triggered_at=None):
        async with AsyncSessionLocal() as s:
            a = PriceAlert(user_id=user_a.id, ticker=ticker, company_name=company_name,
                           alert_type=alert_type, target_price=target,
                           is_active=is_active, triggered_at=triggered_at)
            s.add(a)
            await s.commit()
            await s.refresh(a)
            return a.id
    return _make


async def _get(alert_id: int) -> PriceAlert:
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(PriceAlert).where(PriceAlert.id == alert_id))).scalar_one()


# ── Crossing rule ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind,price,target,expected", [
    ("above", 501, 500, True), ("above", 500, 500, True), ("above", 499.9, 500, False),
    ("below", 499, 500, True), ("below", 500, 500, True), ("below", 500.1, 500, False),
    ("above", None, 500, False), ("above", 0, 0, False), ("sideways", 1e9, 1, False),
])
def test_is_crossed(kind, price, target, expected):
    assert is_crossed(kind, price, target) is expected


# ── Firing ────────────────────────────────────────────────────────────────────

async def test_crossed_alerts_fire_and_others_do_not(live_prices, make_alert, client, user_a, bearer):
    feed, calls = live_prices
    feed.update({"ITC": 510.0, "TCS": 3900.0})
    up = await make_alert("ITC.NS", "above", 500)
    down = await make_alert("TCS.NS", "below", 4000, company_name="TCS")
    not_yet = await make_alert("ITC.NS", "above", 600)

    fired = await AlertEvaluatorTask().run_pass(IN_HOURS)

    assert fired == 2
    assert (await _get(up)).triggered_at is not None
    assert (await _get(down)).triggered_at is not None
    assert (await _get(not_yet)).triggered_at is None
    # Firing leaves is_active alone: the UI's "Triggered" bucket until dismissed.
    assert (await _get(up)).is_active is True
    # One batch request for the distinct tickers, not one per alert.
    assert calls == [("NSE", ["ITC", "TCS"])]

    r = await client.get("/api/alerts", headers=bearer(user_a.id))
    by_id = {a["id"]: a for a in r.json()["alerts"]}
    assert by_id[up]["triggered_at"] and not by_id[not_yet]["triggered_at"]


async def test_bse_tickers_use_bse_batch(live_prices, make_alert):
    feed, calls = live_prices
    feed["500325"] = 3000.0
    a = await make_alert("500325.BO", "above", 2900, company_name="Reliance")
    assert await AlertEvaluatorTask().run_pass(IN_HOURS) == 1
    assert calls == [("BSE", ["500325"])]
    assert (await _get(a)).triggered_at is not None


async def test_triggered_paused_and_dismissed_alerts_are_skipped(live_prices, make_alert):
    feed, calls = live_prices
    feed["ITC"] = 999.0
    earlier = datetime(2026, 12, 1, 5, 0)
    already = await make_alert(triggered_at=earlier)
    await make_alert(is_active=False)

    assert await AlertEvaluatorTask().run_pass(IN_HOURS) == 0
    assert calls == []   # nothing pending → no upstream call at all
    assert (await _get(already)).triggered_at == earlier


async def test_falls_back_to_quote_cache_when_indianapi_off(make_alert, monkeypatch):
    monkeypatch.setattr(get_settings(), "indianapi_enabled", False)

    async def boom(*a, **k):
        raise AssertionError("must not call IndianAPI when disabled")
    monkeypatch.setattr(indianapi_service, "batch_live_price", boom)

    cache.set("quote:INFY.NS", {"ticker": "INFY.NS", "current_price": 1400.0}, "prices")
    hit = await make_alert("INFY.NS", "below", 1500, company_name="Infosys")
    miss = await make_alert("WIPRO.NS", "below", 1500, company_name="Wipro")

    assert await AlertEvaluatorTask().run_pass(IN_HOURS) == 1
    assert (await _get(hit)).triggered_at is not None
    assert (await _get(miss)).triggered_at is None


async def test_unverified_and_excluded_symbols_stay_out_of_the_batch(live_prices, make_alert):
    """One bad symbol fails a whole batch chunk, so alerts whose quote lookup
    failed at creation (company_name == ticker) are priced from cache only."""
    feed, calls = live_prices
    feed["ITC"] = 510.0
    await make_alert("ITC.NS", "above", 500)
    bogus = await make_alert("NOTREAL.NS", "above", 1, company_name="NOTREAL.NS")
    await make_alert("IRCTC.NS", "above", 1, company_name="IRCTC")   # _BATCH_EXCLUDE
    cache.set("quote:NOTREAL.NS", {"current_price": 5.0}, "prices")

    assert await AlertEvaluatorTask().run_pass(IN_HOURS) == 2
    assert calls == [("NSE", ["ITC"])]
    assert (await _get(bogus)).triggered_at is not None


async def test_daily_upstream_budget_is_a_hard_cap(live_prices, make_alert, monkeypatch):
    feed, calls = live_prices
    monkeypatch.setattr(get_settings(), "alert_eval_daily_upstream_budget", 2)
    await make_alert("ITC.NS", "above", 10_000)
    task = AlertEvaluatorTask()

    for _ in range(5):
        await task.run_pass(IN_HOURS)
    assert len(calls) == 2

    # Budget resets on the next IST day.
    await task.run_pass(IN_HOURS.replace(day=10))
    assert len(calls) == 3


async def test_user_edit_between_read_and_write_wins(live_prices, make_alert):
    """A PATCH that changes the target after the evaluator read the row must not
    be overwritten by a trigger computed against the old target."""
    from app.services.alert_service import _AlertRow

    a = await make_alert("ITC.NS", "above", 500)
    stale = _AlertRow(id=a, ticker="ITC.NS", company_name="ITC Ltd", alert_type="above", target_price=500)
    async with AsyncSessionLocal() as s:
        row = await s.get(PriceAlert, a)
        row.target_price = 700
        await s.commit()

    assert await AlertEvaluatorTask()._mark_triggered([stale]) == 0
    assert (await _get(a)).triggered_at is None


async def test_patch_rearms_a_fired_alert(live_prices, make_alert, client, user_a, bearer):
    feed, _ = live_prices
    feed["ITC"] = 510.0
    a = await make_alert("ITC.NS", "above", 500)
    task = AlertEvaluatorTask()
    assert await task.run_pass(IN_HOURS) == 1

    r = await client.patch(f"/api/alerts/{a}", json={"target_price": 520}, headers=bearer(user_a.id))
    assert r.status_code == 200 and r.json()["triggered_at"] is None
    assert await task.run_pass(IN_HOURS) == 0
    feed["ITC"] = 525.0
    assert await task.run_pass(IN_HOURS) == 1


# ── Schedule ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("when,runs", [
    (datetime(2026, 12, 9, 11, 0, tzinfo=IST), True),    # Wed, market open
    (datetime(2026, 12, 9, 8, 0, tzinfo=IST), False),    # Wed, pre-open
    (datetime(2026, 12, 12, 11, 0, tzinfo=IST), False),  # Saturday
    (datetime(2026, 1, 26, 11, 0, tzinfo=IST), False),   # Republic Day
])
async def test_runs_only_in_market_hours(when, runs, monkeypatch):
    task = AlertEvaluatorTask()
    seen = []

    async def fake_pass(now):
        seen.append(now)
        return 0
    monkeypatch.setattr(task, "run_pass", fake_pass)
    await task.maybe_run(when)
    assert bool(seen) is runs


async def test_one_pass_after_close_per_trading_day(monkeypatch):
    task = AlertEvaluatorTask()
    seen = []

    async def fake_pass(now):
        seen.append(now)
        return 0
    monkeypatch.setattr(task, "run_pass", fake_pass)

    await task.maybe_run(datetime(2026, 12, 9, 15, 45, tzinfo=IST))
    await task.maybe_run(datetime(2026, 12, 9, 16, 0, tzinfo=IST))
    await task.maybe_run(datetime(2026, 12, 9, 22, 0, tzinfo=IST))
    assert len(seen) == 1
    await task.maybe_run(datetime(2026, 12, 12, 16, 0, tzinfo=IST))   # Saturday
    assert len(seen) == 1
    await task.maybe_run(datetime(2026, 12, 10, 15, 45, tzinfo=IST))  # next day
    assert len(seen) == 2


async def test_disabled_setting_means_no_task(monkeypatch):
    monkeypatch.setattr(get_settings(), "alert_eval_enabled", False)
    task = AlertEvaluatorTask()
    task.start()
    assert task._task is None
