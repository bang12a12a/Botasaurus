"""
browser_pool.py — On-demand browser pool with concurrency cap and operation timeout.

Design
------
- Browsers are created on demand (lazy), destroyed immediately after use.
- A semaphore limits the number of browsers running simultaneously.
- Each browser runs in its own thread (Selenium/botasaurus is not thread-safe).
- If a browser hangs past *op_timeout* seconds, the semaphore slot is force-released
  so new requests can proceed. The stuck thread continues in the background until
  Chrome exits naturally; spare thread capacity (max_workers = max*2) absorbs this.

Configuration
-------------
MAX_BROWSERS : int  – hard cap on simultaneous browser instances (default 3).
                      Override via env var MAX_BROWSERS.
OP_TIMEOUT   : int  – max seconds a single browser task may run (default 120).
                      Override via env var BROWSER_OP_TIMEOUT.
"""

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable
from config import MAX_BROWSERS, BROWSER_OP_TIMEOUT

logger = logging.getLogger(__name__)

class BrowserPool:
    def __init__(self, max_browsers: int = MAX_BROWSERS, op_timeout: int = BROWSER_OP_TIMEOUT):
        self._max = max_browsers
        self._op_timeout = op_timeout
        self._semaphore = asyncio.Semaphore(max_browsers)
        # max_workers = max*2 so timed-out (still-running) threads don't block new ones.
        self._executor = ThreadPoolExecutor(
            max_workers=max_browsers * 2,
            thread_name_prefix="botasaurus-browser",
        )
        logger.info(
            "BrowserPool ready — max=%d  op_timeout=%ds", max_browsers, op_timeout
        )

    def close(self) -> None:
        self._executor.shutdown(wait=False)
        logger.info("BrowserPool shut down.")

    @staticmethod
    def _create_driver():
        from botasaurus.browser import Driver
        return Driver(headless=True, block_images=False)

    @staticmethod
    def _destroy_driver(driver) -> None:
        try:
            driver.close()
        except Exception as exc:
            logger.warning("Error closing driver: %s", exc)

    async def run(self, func: Callable, *args, timeout: int | None = None) -> Any:
        """
        Acquire a browser slot, run func(driver, *args) in a thread, release slot.

        Parameters
        ----------
        func     : callable that accepts (driver, *args) — runs in a thread.
        *args    : positional arguments forwarded to func (after driver).
        timeout  : per-call time limit in seconds.  Overrides the pool's
                   op_timeout when provided; falls back to op_timeout otherwise.

        Behaviour
        ---------
        - Logs accurately: only says "queuing" when all slots are actually busy.
        - If the operation exceeds the timeout, the semaphore slot is released
          immediately so other requests are not blocked. The hung thread continues
          in the background and is absorbed by the spare thread pool capacity.
        """
        effective_timeout = timeout if timeout is not None else self._op_timeout
        loop = asyncio.get_running_loop()
        free = self._semaphore._value

        if free == 0:
            logger.warning("All %d browser slots busy — request queuing …", self._max)
        else:
            logger.info("Acquiring browser slot [free=%d / max=%d]", free, self._max)

        async with self._semaphore:
            logger.info("Browser slot acquired (timeout=%ds).", effective_timeout)

            def _run_in_thread():
                driver = self._create_driver()
                try:
                    return func(driver, *args)
                finally:
                    self._destroy_driver(driver)

            # shield() keeps the thread running even if wait_for cancels the awaitable,
            # so Chrome shuts down gracefully instead of being abandoned mid-task.
            future = asyncio.shield(loop.run_in_executor(self._executor, _run_in_thread))
            try:
                result = await asyncio.wait_for(future, timeout=effective_timeout)
                logger.info("Browser slot released (success).")
                return result
            except asyncio.TimeoutError:
                logger.error(
                    "Browser timed out after %ds — slot force-released; "
                    "background thread will finish when Chrome exits.",
                    effective_timeout,
                )
                raise TimeoutError(
                    f"Browser operation exceeded {effective_timeout}s time limit."
                )
            except Exception as exc:
                logger.error("Browser operation failed: %s", exc, exc_info=True)
                logger.info("Browser slot released (error).")
                raise
