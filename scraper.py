"""
scraper.py — Core scraping logic (Botasaurus v4 API).

Public coroutines:
  download_file(url, timeout)      → (bytes, mime_type, filename)
  get_json(url, timeout)           → dict | list
  screenshot_to_pdf(url, timeout)  → bytes  (PDF)

Strategy
--------
- httpx fast-path (no browser) tried first for downloads, JSON, and PDF files.
- Browser fallback for Cloudflare-protected or session-gated resources.
- PDF URLs (*.pdf) are fetched directly — never passed to the page renderer,
  which would produce a black Chrome PDF-viewer screenshot.
"""

import base64
import json
import logging
import mimetypes
import os
import random
import re
import shutil
import tempfile
import time
from typing import Tuple
from urllib.parse import urlparse

import httpx

try:
    from curl_cffi.requests import AsyncSession  # Chrome TLS + HTTP/2 fingerprint
    _CURL_AVAILABLE = True
except ImportError:
    _CURL_AVAILABLE = False

from botasaurus_driver import cdp

from browser_pool import BrowserPool
from rate_limiter import domain_throttler
from utils import detect_mime_type, extract_filename

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Chrome 124 / Windows headers
# ---------------------------------------------------------------------------
_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_BROWSER_HEADERS = {
    "User-Agent": _CHROME_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_A4_WIDTH_IN = 8.27  # ~210 mm
_MARGIN_IN   = 0.4   # uniform PDF margin

# curl_cffi impersonation target — matches TLS/H2 fingerprint of this Chrome build
_IMPERSONATE = "chrome124"


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def _get_domain(url: str) -> str:
    return urlparse(url).netloc


def _strip_fragment(url: str) -> str:
    """Remove #fragment — never sent to the server but breaks httpx."""
    return url.split("#")[0]


def _is_pdf_url(url: str) -> bool:
    """True when the URL path ends with .pdf (S3/CDN PDF links, etc.)."""
    return urlparse(_strip_fragment(url)).path.lower().endswith(".pdf")


# ---------------------------------------------------------------------------
# Synchronous browser tasks
# ---------------------------------------------------------------------------

# JS injected into every browser task to hide automation signals.
_STEALTH_JS = """
    // Remove the primary bot-detection flag
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    // Ensure plugins array is non-empty (headless Chrome has 0 plugins)
    if (navigator.plugins.length === 0) {
        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3]});
    }
"""


def _task_download_to_dir(
    driver, url: str, download_dir: str, dl_timeout: int = 60
) -> Tuple[bytes, str, str]:
    """
    CDP-based browser download to an isolated dir.
    Snapshots existing files first so only the newly created file is returned,
    preventing cross-browser mix-ups when multiple browsers run concurrently.
    """
    existing: set[str] = set(os.listdir(download_dir))

    driver.run_cdp_command(
        cdp.browser.set_download_behavior(
            behavior="allow",
            download_path=download_dir,
            events_enabled=True,
        )
    )

    try:
        driver.get(url, bypass_cloudflare=False)
    except Exception as exc:
        logger.debug("Navigation ended early (direct-download URL): %s", exc)

    deadline = time.monotonic() + dl_timeout
    while time.monotonic() < deadline:
        new_files = [
            f for f in os.listdir(download_dir)
            if f not in existing
            and not f.endswith(".crdownload")
            and not f.endswith(".tmp")
        ]
        if new_files:
            break
        time.sleep(0.5)
    else:
        raise TimeoutError(f"Download did not complete within {dl_timeout}s: {url}")

    filename = new_files[0]
    with open(os.path.join(download_dir, filename), "rb") as fh:
        content = fh.read()

    mime, _ = mimetypes.guess_type(filename)
    return content, mime or "application/octet-stream", filename


def _task_screenshot_pdf(driver, url: str, timeout: int = 60) -> bytes:
    """
    Render a *web page* as a full-height PDF.
    Do NOT call this for PDF URLs — Chrome would open its PDF viewer and
    Page.printToPDF would capture the black viewer UI, not the document.
    """
    driver.get(url, bypass_cloudflare=True, timeout=timeout)
    driver.run_js(_STEALTH_JS)
    time.sleep(random.uniform(2.0, 3.5))  # randomised settle time

    driver.run_js("""
        document.documentElement.style.height = 'auto';
        document.documentElement.style.overflow = 'visible';
        document.body.style.height = 'auto';
        document.body.style.overflow = 'visible';
        document.querySelectorAll('*').forEach(el => {
            const s = getComputedStyle(el);
            if (s.overflow === 'hidden' || s.overflowY === 'hidden')
                el.style.overflow = 'visible';
        });
    """)
    time.sleep(0.3)

    driver.run_js("window.scrollTo(0, document.body.scrollHeight);")
    time.sleep(random.uniform(0.8, 1.5))
    driver.run_js("window.scrollTo(0, 0);")
    time.sleep(0.4)

    px = driver.run_js(
        "return Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);"
    ) or 0
    paper_h = max(float(px) / 96.0, 1.0)
    logger.debug("[pdf] %.0f px → %.2f in", px, paper_h)

    data_b64, _ = driver.run_cdp_command(
        cdp.page.print_to_pdf(
            print_background=True,
            paper_width=_A4_WIDTH_IN,
            paper_height=paper_h,
            margin_top=_MARGIN_IN,
            margin_bottom=_MARGIN_IN,
            margin_left=_MARGIN_IN,
            margin_right=_MARGIN_IN,
            scale=1.0,
            prefer_css_page_size=False,
        )
    )
    return base64.b64decode(data_b64)


def _task_get_page_content(driver, url: str, timeout: int = 60) -> dict:
    """Single browser pass returning html + innerText for JSON parsing."""
    driver.get(url, bypass_cloudflare=True, timeout=timeout)
    driver.run_js(_STEALTH_JS)
    time.sleep(random.uniform(0.8, 1.8))
    return {
        "html": driver.page_html or "",
        "text": driver.run_js("return document.body.innerText") or "",
    }


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------

class Scraper:
    def __init__(self):
        self.pool = BrowserPool()

    def close(self):
        self.pool.close()

    # ------------------------------------------------------------------
    # Shared httpx helper
    # ------------------------------------------------------------------

    async def _fetch(
        self, url: str, timeout: int, *, accept: str = "*/*"
    ) -> Tuple[bytes, str, str]:
        """
        Fetch *url* and return (bytes, mime, filename). Fragment stripped automatically.
        Uses curl_cffi (Chrome TLS/H2 fingerprint) when installed; falls back to httpx.
        """
        clean = _strip_fragment(url)
        hdrs = {**_BROWSER_HEADERS, "Accept": accept}

        if _CURL_AVAILABLE:
            async with AsyncSession(impersonate=_IMPERSONATE) as session:
                resp = await session.get(clean, headers=hdrs, timeout=timeout,
                                         allow_redirects=True)
                resp.raise_for_status()
                content = resp.content
                ct = resp.headers.get("content-type", "")
        else:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(timeout),
                http2=True,
                headers=hdrs,
            ) as client:
                resp = await client.get(clean)
                resp.raise_for_status()
                content = resp.content
                ct = resp.headers.get("content-type", "")

        mime = detect_mime_type(content, clean, ct)
        filename = extract_filename(clean, dict(resp.headers))
        return content, mime, filename

    # ------------------------------------------------------------------
    # POST /download
    # ------------------------------------------------------------------

    async def download_file(self, url: str, timeout: int = 60) -> Tuple[bytes, str, str]:
        """
        Fast-path: httpx — works for S3 pre-signed URLs, CDN links, public files.
                           Fragment (#...) is stripped automatically.
        Slow-path: browser CDP download — for session-protected resources.

        *timeout* applies to both the HTTP fast-path and the browser operation.
        """
        await domain_throttler.throttle(_get_domain(url))

        try:
            logger.info("[download] fast-path: %s", url)
            result = await self._fetch(url, timeout)
            logger.info("[download] OK  %d bytes  %s  %s", len(result[0]), result[1], result[2])
            return result
        except Exception as exc:
            logger.warning("[download] fast-path failed (%s), using browser", exc)

        tmpdir = tempfile.mkdtemp(prefix="bota_dl_")
        try:
            logger.info("[download] browser: %s", url)
            result = await self.pool.run(_task_download_to_dir, url, tmpdir, timeout)
            logger.info("[download] browser OK  %d bytes  %s  %s", len(result[0]), result[1], result[2])
            return result
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # POST /json
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_json_from_page(page: dict) -> dict | list:
        """Extract JSON from a browser page dict (html + text). Raises ValueError on failure."""
        # Browsers wrap raw JSON responses in a <pre> tag.
        src = page["html"]
        m = re.search(r"<pre[^>]*>(.*?)</pre>", src, re.S | re.I)
        raw = m.group(1) if m else src
        for esc, ch in [("&quot;", '"'), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&#39;", "'")]:
            raw = raw.replace(esc, ch)
        try:
            return json.loads(raw.strip())
        except json.JSONDecodeError:
            pass
        try:
            return json.loads(page["text"].strip())
        except Exception:
            raise ValueError("Cannot parse JSON from page content.")

    async def get_json(self, url: str, timeout: int = 60) -> dict | list:
        """
        httpx/curl_cffi fast-path; single-pass browser fallback.

        *timeout* applies to both the HTTP fast-path and the browser operation.
        """
        await domain_throttler.throttle(_get_domain(url))

        try:
            logger.info("[json] fast-path: %s", url)
            hdrs = {**_BROWSER_HEADERS, "Accept": "application/json, */*;q=0.9"}
            if _CURL_AVAILABLE:
                async with AsyncSession(impersonate=_IMPERSONATE) as s:
                    resp = await s.get(_strip_fragment(url), headers=hdrs, timeout=timeout,
                                       allow_redirects=True)
                    resp.raise_for_status()
            else:
                async with httpx.AsyncClient(
                    follow_redirects=True, timeout=httpx.Timeout(timeout),
                    http2=True, headers=hdrs,
                ) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
            if "text/html" in resp.headers.get("content-type", ""):
                raise ValueError("HTML response — need browser")
            return resp.json()
        except ValueError:
            raise  # re-raise our own ValueError so it goes to browser path
        except Exception as exc:
            logger.warning("[json] fast-path failed (%s), using browser", exc)

        logger.info("[json] browser: %s", url)
        return self._parse_json_from_page(
            await self.pool.run(_task_get_page_content, url, timeout)
        )

    # ------------------------------------------------------------------
    # POST /screenshot-pdf
    # ------------------------------------------------------------------

    async def screenshot_to_pdf(self, url: str, timeout: int = 60) -> bytes:
        """
        PDF URL  → fetch bytes directly via download_file (httpx → browser fallback).
        Web page → render via browser and export with Page.printToPDF.

        PDF URLs are never rendered — Chrome's PDF viewer produces a black printout.
        *timeout* applies to both the HTTP fast-path and the browser rendering.
        """
        await domain_throttler.throttle(_get_domain(url))

        if _is_pdf_url(url):
            logger.info("[pdf] direct fetch: %s", url)
            content, _, filename = await self.download_file(url, timeout)
            logger.info("[pdf] fetched %d bytes (%s)", len(content), filename)
            return content
        logger.info("[pdf] rendering: %s", url)
        pdf = await self.pool.run(_task_screenshot_pdf, url, timeout)
        logger.info("[pdf] done %d bytes", len(pdf))
        return pdf
