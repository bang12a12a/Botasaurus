import asyncio
import time
from collections import defaultdict
from config import PER_DOMAIN_THROTTLE_SECONDS


class DomainThrottler:
    """
    Per-domain rate limiter.

    Each domain gets its own asyncio.Lock so throttling one domain does NOT
    block requests to other domains — concurrent calls to different domains
    proceed in parallel.

    Default: 1 request every 2 seconds per domain.
    """

    def __init__(self, min_interval: float = 2.0):
        self.min_interval = min_interval
        self._last: dict[str, float] = defaultdict(float)
        self._locks: dict[str, asyncio.Lock] = {}
        self._meta_lock = asyncio.Lock()  # guards creation of per-domain locks only

    async def _get_lock(self, domain: str) -> asyncio.Lock:
        async with self._meta_lock:
            if domain not in self._locks:
                self._locks[domain] = asyncio.Lock()
            return self._locks[domain]

    async def throttle(self, domain: str) -> None:
        lock = await self._get_lock(domain)
        async with lock:
            now = time.monotonic()
            wait = self.min_interval - (now - self._last[domain])
            if wait > 0:
                await asyncio.sleep(wait)
            self._last[domain] = time.monotonic()


# Singleton used across the app
domain_throttler = DomainThrottler(min_interval=PER_DOMAIN_THROTTLE_SECONDS)
