"""Optional (AUTO_VERIFY=true): stream a direct file link and compare its SHA256 with a known hash.

The file is hashed on the fly while streaming and is NEVER written to disk, opened or executed.
Only direct file URLs (path ends with a known extension) are fetched; file-host landing pages are skipped.
"""
from __future__ import annotations

import hashlib
import logging

import aiohttp

log = logging.getLogger(__name__)


async def sha256_of_url(session: aiohttp.ClientSession, url: str, max_bytes: int,
                        timeout: float = 600.0) -> str | None:
    h = hashlib.sha256()
    total = 0
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=True) as resp:
            if resp.status != 200:
                log.info("verify: %s -> HTTP %s", url, resp.status)
                return None
            async for chunk in resp.content.iter_chunked(1 << 16):
                total += len(chunk)
                if total > max_bytes:
                    log.info("verify: %s exceeds %d bytes, skipped", url, max_bytes)
                    return None
                h.update(chunk)
    except Exception as e:  # noqa: BLE001
        log.info("verify: %s failed: %s", url, e)
        return None
    return h.hexdigest()
