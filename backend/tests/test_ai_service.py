"""OpenRouter-only AI call path and prompt caching.

_call_openrouter is mocked at its call boundary. No test here may reach a
real provider.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel

from app.services import ai_service


class _Schema(BaseModel):
    answer: str


GOOD = {"answer": "ok"}


@pytest.fixture(autouse=True)
def _reset_ai_state():
    ai_service._prompt_cache._store.clear()
    yield
    ai_service._prompt_cache._store.clear()


def _record(calls: list, *, result=None, exc: Exception | None = None):
    async def _fn(system, user, max_tokens, temperature=None):
        calls.append(temperature)
        if exc:
            raise exc
        return dict(result if result is not None else GOOD)
    return _fn


def _http_error(status: int) -> Exception:
    req = httpx.Request("POST", "https://openrouter.ai")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(status, request=req))


# ── Single provider, no fallback ──────────────────────────────────────────────

async def test_openrouter_serves_the_call(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls))
    result = await ai_service._chat_json("sys", "user", use_cache=False)
    assert result["answer"] == "ok"
    assert result["_provider"] == f"openrouter/{ai_service.settings.openrouter_model}"
    assert len(calls) == 1


@pytest.mark.parametrize("exc", [
    _http_error(429), _http_error(500), asyncio.TimeoutError(),
    json.JSONDecodeError("bad", "", 0), RuntimeError("boom"),
])
async def test_a_failure_is_not_retried_and_returns_a_clean_error(monkeypatch, exc):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls, exc=exc))
    result = await ai_service._chat_json("sys", "user", use_cache=False)
    assert "temporarily unavailable" in result["error"].lower()
    assert len(calls) == 1, f"{type(exc).__name__} was retried: {len(calls)} calls"


async def test_failure_never_leaks_provider_internals_to_the_user(monkeypatch):
    secret = "sk-or-v1-abcdef123456"
    monkeypatch.setattr(ai_service, "_call_openrouter",
                        _record([], exc=RuntimeError(f"401 unauthorized key={secret}")))
    blob = json.dumps(await ai_service._chat_json("sys", "user", use_cache=False))
    assert secret not in blob
    assert "401" not in blob and "unauthorized" not in blob.lower()


async def test_missing_key_returns_a_clean_error(monkeypatch):
    monkeypatch.setattr(ai_service.settings, "openrouter_api_key", "")
    result = await ai_service._chat_json("sys", "user", use_cache=False)
    assert "error" in result


# ── Schema validation and repair ──────────────────────────────────────────────

async def test_invalid_schema_triggers_exactly_one_repair_retry(monkeypatch):
    attempts: list = []

    async def _fn(system, user, max_tokens, temperature=None):
        attempts.append(temperature)
        return {"wrong_field": 1} if len(attempts) == 1 else dict(GOOD)

    monkeypatch.setattr(ai_service, "_call_openrouter", _fn)
    result = await ai_service._chat_json("sys", "user", use_cache=False, schema=_Schema)
    assert result["answer"] == "ok"
    assert attempts == [ai_service._TEMP_STRUCTURED, 0.0]


async def test_a_failed_repair_returns_an_error(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls, result={"wrong_field": 1}))
    result = await ai_service._chat_json("sys", "user", use_cache=False, schema=_Schema)
    assert "error" in result
    assert len(calls) == 2


async def test_empty_response_fails_schema_validation(monkeypatch):
    monkeypatch.setattr(ai_service, "_call_openrouter", _record([], result={}))
    result = await ai_service._chat_json("sys", "user", use_cache=False, schema=_Schema)
    assert "error" in result


# ── Prompt cache ──────────────────────────────────────────────────────────────

async def test_identical_prompts_skip_the_provider(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls))
    await ai_service._chat_json("sys", "same", use_cache=True)
    await ai_service._chat_json("sys", "same", use_cache=True)
    assert len(calls) == 1


async def test_a_different_prompt_is_not_served_from_cache(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls))
    await ai_service._chat_json("sys", "first", use_cache=True)
    await ai_service._chat_json("sys", "second", use_cache=True)
    assert len(calls) == 2


async def test_use_cache_false_always_calls_the_provider(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ai_service, "_call_openrouter", _record(calls))
    await ai_service._chat_json("sys", "same", use_cache=False)
    await ai_service._chat_json("sys", "same", use_cache=False)
    assert len(calls) == 2


async def test_failures_are_never_cached(monkeypatch):
    state = {"fail": True}

    async def _fn(system, user, max_tokens, temperature=None):
        if state["fail"]:
            raise RuntimeError("down")
        return dict(GOOD)

    monkeypatch.setattr(ai_service, "_call_openrouter", _fn)
    assert "error" in await ai_service._chat_json("sys", "u", use_cache=True)
    state["fail"] = False
    second = await ai_service._chat_json("sys", "u", use_cache=True)
    assert second.get("answer") == "ok", "an error response was cached and replayed"


async def test_prompt_cache_is_bounded(monkeypatch):
    """Anonymous, unbounded-length prompts reach this cache (/api/ai/ask,
    /api/chat), so distinct prompts must not accumulate without bound."""
    monkeypatch.setattr(ai_service, "_call_openrouter", _record([]))
    for i in range(2000):
        await ai_service._chat_json("sys", f"unique-question-{i}", use_cache=True)
    assert len(ai_service._prompt_cache._store) <= 1000
