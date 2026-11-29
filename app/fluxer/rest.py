"""Fluxer HTTP API client.

Per fluxer_docs (topics/rate-limits.md, authentication.md):
* `Authorization: Bot <token>` for bots, the raw session token for user accounts;
* 429 body: {"code": "RATE_LIMITED", "global": bool, "retry_after": float seconds};
  headers X-RateLimit-Remaining / -Reset-After / -Bucket / -Global, Retry-After (whole seconds);
* global bucket: 50 req/s per caller -> we stay under it with a local token bucket;
* 503 SERVICE_UNAVAILABLE with Retry-After: 1.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

USER_AGENT = "FluxerTGMonitor/1.0 (+aiohttp)"


class FluxerHTTPError(Exception):
    def __init__(self, status: int, code: str | None, message: str, path: str) -> None:
        super().__init__(f"{status} {code or ''} {message} ({path})")
        self.status = status
        self.code = code
        self.path = path


class FluxerAuthError(FluxerHTTPError):
    """401: the token is invalid/revoked. Retrying makes things worse (IP bans)."""


def auth_header(token: str, mode: str) -> str:
    return f"Bot {token}" if mode == "bot" else token


class _Bucket:
    __slots__ = ("lock", "blocked_until")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.blocked_until = 0.0


class FluxerREST:
    def __init__(self, session: aiohttp.ClientSession, base_url: str, token: str, auth_mode: str = "bot",
                 *, global_rate: float = 40.0, max_retries: int = 5) -> None:
        self.session = session
        self.base = base_url.rstrip("/")
        self._auth = auth_header(token, auth_mode)
        self.max_retries = max_retries
        self._buckets: dict[str, _Bucket] = {}
        self._global_until = 0.0
        self._interval = 1.0 / global_rate
        self._next_slot = 0.0
        self._slot_lock = asyncio.Lock()
        self.on_auth_error: Any = None  # async callback(exc)

    # ------------------------------------------------------------------ core
    async def _global_slot(self) -> None:
        async with self._slot_lock:
            now = time.monotonic()
            t = max(self._next_slot, self._global_until)
            if t > now:
                await asyncio.sleep(t - now)
                now = time.monotonic()
            self._next_slot = now + self._interval

    async def request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                      json: Any = None, route: str | None = None) -> Any:
        """`route` groups requests that share a Fluxer bucket (e.g. 'messages:{channel_id}')."""
        route = route or f"{method}:{path}"
        bucket = self._buckets.setdefault(route, _Bucket())
        params = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.base + path
        headers = {"Authorization": self._auth, "User-Agent": USER_AGENT}
        attempt = 0
        while True:
            async with bucket.lock:
                wait = bucket.blocked_until - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                await self._global_slot()
                try:
                    async with self.session.request(method, url, params=params, json=json, headers=headers,
                                                    timeout=aiohttp.ClientTimeout(total=30)) as resp:
                        self._update_bucket(bucket, resp.headers)
                        if resp.status == 429:
                            delay, is_global = await self._retry_after(resp)
                            if is_global:
                                self._global_until = time.monotonic() + delay
                            bucket.blocked_until = time.monotonic() + delay
                            log.warning("Fluxer 429 on %s (global=%s), waiting %.2fs", route, is_global, delay)
                            err: Exception | None = FluxerHTTPError(429, "RATE_LIMITED", "rate limited", path)
                        elif resp.status in (502, 503, 504):
                            delay = float(resp.headers.get("Retry-After") or 1)
                            bucket.blocked_until = time.monotonic() + delay
                            err = FluxerHTTPError(resp.status, None, "unavailable", path)
                        elif resp.status >= 400:
                            body = await self._json(resp)
                            code = body.get("code") if isinstance(body, dict) else None
                            msg = body.get("message", "") if isinstance(body, dict) else str(body)[:200]
                            cls = FluxerAuthError if resp.status == 401 else FluxerHTTPError
                            exc = cls(resp.status, code, msg, path)
                            if resp.status == 401 and self.on_auth_error:
                                asyncio.get_running_loop().create_task(self.on_auth_error(exc))
                            raise exc
                        else:
                            if resp.status == 204:
                                return None
                            return await self._json(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    err = e
            attempt += 1
            if attempt > self.max_retries:
                raise err  # type: ignore[misc]
            if not isinstance(err, FluxerHTTPError):
                await asyncio.sleep(min(2 ** attempt, 30))

    @staticmethod
    async def _json(resp: aiohttp.ClientResponse) -> Any:
        try:
            return await resp.json(content_type=None)
        except Exception:  # noqa: BLE001
            return {"message": (await resp.text())[:300]}

    @staticmethod
    async def _retry_after(resp: aiohttp.ClientResponse) -> tuple[float, bool]:
        body: Any = {}
        try:
            body = await resp.json(content_type=None)
        except Exception:  # noqa: BLE001
            pass
        delay = None
        is_global = resp.headers.get("X-RateLimit-Global", "").lower() == "true"
        if isinstance(body, dict):
            if body.get("retry_after") is not None:
                delay = float(body["retry_after"])
            is_global = is_global or bool(body.get("global"))
        if delay is None:
            delay = float(resp.headers.get("Retry-After") or 1)
        return max(delay, 0.05), is_global

    @staticmethod
    def _update_bucket(bucket: _Bucket, headers: Any) -> None:
        remaining = headers.get("X-RateLimit-Remaining")
        reset_after = headers.get("X-RateLimit-Reset-After")
        if remaining is not None and reset_after is not None:
            try:
                if int(float(remaining)) <= 0:
                    bucket.blocked_until = time.monotonic() + float(reset_after)
            except ValueError:
                pass

    # ------------------------------------------------------------------ endpoints
    async def get_me(self) -> dict:
        return await self.request("GET", "/users/@me", route="users:@me")

    async def get_guilds(self) -> list[dict]:
        """GET /users/@me/guilds, paginated by `after` (ascending ID order, limit <= 200)."""
        out: list[dict] = []
        after = None
        while True:
            page = await self.request("GET", "/users/@me/guilds", params={"limit": 200, "after": after},
                                      route="users:@me:guilds")
            if not page:
                break
            out.extend(page)
            if len(page) < 200:
                break
            after = page[-1]["id"]
        return out

    async def get_guild_channels(self, guild_id: str) -> list[dict]:
        return await self.request("GET", f"/guilds/{guild_id}/channels", route=f"guild:channels:{guild_id}")

    async def get_messages(self, channel_id: str, *, limit: int = 50, before: str | None = None,
                           after: str | None = None, around: str | None = None) -> list[dict]:
        """Newest first (http-api/messages.mdx#list-channel-messages). limit 1-100."""
        return await self.request("GET", f"/channels/{channel_id}/messages",
                                  params={"limit": limit, "before": before, "after": after, "around": around},
                                  route=f"channel:messages:{channel_id}")

    async def get_message(self, channel_id: str, message_id: str) -> dict:
        return await self.request("GET", f"/channels/{channel_id}/messages/{message_id}",
                                  route=f"channel:message:{channel_id}")
