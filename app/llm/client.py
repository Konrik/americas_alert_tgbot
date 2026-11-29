"""DeepSeek client (OpenAI-compatible API).

Verified against api-docs.deepseek.com (2026-11):
* model `deepseek-flash` (served by DeepSeek-V4.1-Flash);
* thinking is ON by default -> disabled with `extra_body={"thinking": {"type": "disabled"}}`;
* `response_format={"type": "json_object"}` is supported (prompt must contain the word "json");
  the API may return blank content -> treated as a retryable failure;
* usage: prompt_cache_hit_tokens / prompt_cache_miss_tokens / completion_tokens;
* peak hours 01:00-04:00 and 06:00-10:00 UTC Mon-Fri cost 2x the off-peak price.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from app.config import Settings
from app.db.repo import Repo

log = logging.getLogger(__name__)


class LLMUnavailable(Exception):
    pass


def is_peak(dt: datetime | None = None) -> bool:
    dt = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if dt.weekday() >= 5:
        return False
    return 1 <= dt.hour < 4 or 6 <= dt.hour < 10


def calc_cost(settings: Settings, hit: int, miss: int, out: int, dt: datetime | None = None) -> float:
    mult = settings.llm_peak_multiplier if is_peak(dt) else 1.0
    return mult * (hit * settings.llm_price_input_hit + miss * settings.llm_price_input_miss
                   + out * settings.llm_price_output) / 1_000_000


def parse_json(content: str | None) -> dict[str, Any] | None:
    if not content or not content.strip():
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


VALID_TYPES = {"RELEASE", "LAUNCHER", "LEAK", "IMPORTANT"}


def validate_filter(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    items = []
    for it in data.get("items") or []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("type", "")).upper().strip()
        text = str(it.get("text", "")).strip()
        if t in VALID_TYPES and text:
            items.append({"type": t, "text": text})
    relevant = bool(data.get("relevant")) and bool(items)
    return {"relevant": relevant, "items": items if relevant else []}


class DeepSeekClient:
    def __init__(self, settings: Settings, repo: Repo, client: Any | None = None) -> None:
        self.settings = settings
        self.repo = repo
        self.model = settings.deepseek_model
        self._client = client
        if self._client is None and settings.llm_enabled:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(api_key=settings.deepseek_api_key, base_url=settings.deepseek_base_url,
                                       timeout=settings.llm_timeout_sec, max_retries=0)
        self._down_until = 0.0
        self.last_error: str | None = None
        self.calls = 0
        self.failures = 0

    @property
    def configured(self) -> bool:
        return self._client is not None

    @property
    def available(self) -> bool:
        return self._client is not None and time.monotonic() >= self._down_until

    async def chat_json(self, system: str, user: str, *, purpose: str = "filter",
                        max_tokens: int | None = None) -> dict[str, Any]:
        if self._client is None:
            raise LLMUnavailable("DEEPSEEK_API_KEY is not set")
        last_exc: Exception | None = None
        for attempt in range(self.settings.llm_retries + 1):
            try:
                resp = await asyncio.wait_for(self._client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    temperature=self.settings.llm_temperature,
                    max_tokens=max_tokens or self.settings.llm_max_tokens,
                    response_format={"type": "json_object"},
                    extra_body={"thinking": {"type": "disabled"}},
                ), timeout=self.settings.llm_timeout_sec + 2)
                self.calls += 1
                await self._record_usage(resp, purpose)
                content = resp.choices[0].message.content if resp.choices else None
                data = parse_json(content)
                if data is None:
                    raise ValueError(f"non-JSON / blank LLM content: {content!r:.200}")
                self._down_until = 0.0
                self.last_error = None
                return data
            except Exception as e:  # noqa: BLE001
                last_exc = e
                log.warning("LLM call failed (attempt %d): %s", attempt + 1, e)
                if attempt < self.settings.llm_retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
        self.failures += 1
        self.last_error = str(last_exc)
        self._down_until = time.monotonic() + 60  # circuit breaker: fast-fail for a minute
        raise LLMUnavailable(str(last_exc))

    async def _record_usage(self, resp: Any, purpose: str) -> None:
        u = getattr(resp, "usage", None)
        if u is None:
            return
        extra = getattr(u, "model_extra", None) or {}
        prompt = int(getattr(u, "prompt_tokens", 0) or 0)
        hit = getattr(u, "prompt_cache_hit_tokens", None)
        if hit is None:
            hit = extra.get("prompt_cache_hit_tokens")
        if hit is None:
            details = getattr(u, "prompt_tokens_details", None)
            hit = getattr(details, "cached_tokens", 0) if details else 0
        hit = int(hit or 0)
        miss = max(prompt - hit, 0)
        out = int(getattr(u, "completion_tokens", 0) or 0)
        cost = calc_cost(self.settings, hit, miss, out)
        try:
            await self.repo.add_usage(self.model, prompt, hit, out, cost, purpose)
        except Exception:  # noqa: BLE001
            log.exception("failed to record LLM usage")

    async def filter(self, user_prompt: str) -> dict[str, Any]:
        from app.llm.prompts import FILTER_SYSTEM
        res = validate_filter(await self.chat_json(FILTER_SYSTEM, user_prompt, purpose="filter"))
        assert res is not None
        return res
