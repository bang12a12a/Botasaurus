"""
scraper.py — Core scraping logic (Botasaurus v4 API).

Public coroutines:
  download_file(url, timeout)      → (bytes, mime_type, filename)
  get_json(url, timeout)           → dict | list

Strategy
--------
- httpx fast-path (no browser) tried first for downloads and JSON.
- Browser fallback for Cloudflare-protected or session-gated resources.
"""

import asyncio
import base64
import io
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
from urllib.parse import urlparse, quote

import httpx
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

try:
    from curl_cffi.requests import AsyncSession  # Chrome TLS + HTTP/2 fingerprint
    _CURL_AVAILABLE = True
except ImportError:
    _CURL_AVAILABLE = False

from botasaurus_driver import cdp

from browser_pool import BrowserPool
from rate_limiter import domain_throttler
from utils import detect_mime_type, extract_filename, is_html_content
from config import VIEWERS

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

_A4_WIDTH_IN  = 8.27   # ~210 mm
_A4_HEIGHT_IN = 11.69  # ~297 mm — fixed A4 height so Chrome paginates into real pages
_MARGIN_IN    = 0.4    # uniform PDF margin

# Unicode TTF (Vietnamese-capable) for the lightweight docx→text PDF. Windows ships arial;
# on Linux/Docker change these to a Unicode font family present on that host.
_PDF_FONT = r"C:\Windows\Fonts\arial.ttf"
_PDF_FONT_BOLD = r"C:\Windows\Fonts\arialbd.ttf"
_PDF_FONT_ITALIC = r"C:\Windows\Fonts\ariali.ttf"
_PDF_FONT_BOLD_ITALIC = r"C:\Windows\Fonts\arialbi.ttf"

# curl_cffi impersonation target — matches TLS/H2 fingerprint of this Chrome build
_IMPERSONATE = "chrome124"

# Document-URL detection on rendered viewer pages
_PDF_RE = re.compile(r"\.pdf(\?|$)", re.I)
_IMG_RE = re.compile(r"\.(jpe?g|png|webp)(\?|$)", re.I)

# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def _get_domain(url: str) -> str:
    return urlparse(url).netloc


def _strip_fragment(url: str) -> str:
    """Remove #fragment — never sent to the server but breaks httpx."""
    return url.split("#")[0]


def _url_ext(url: str) -> str:
    """Lower-case file extension from a URL path (no dot; '' when there is none)."""
    path = urlparse(_strip_fragment(url)).path
    if "." not in path:
        return ""
    return path.rsplit(".", 1)[-1].lower()


# Share-link providers whose "view" URL is a JS web app (renders blank/garbage in
# headless). We rewrite these to a direct file / export URL so the real document flows
# through the normal download → (convert) path instead of a useless page screenshot.
_SHARE_DOWNLOAD_HOSTS = ("onedrive.live.com", "1drv.ms", "sharepoint.com")

# Google Docs / Sheets / Slides editor or view links → server-side PDF export (keeps
# images + layout, no login needed when the doc is shared "anyone with link"). The
# (?!e/) skips published /d/e/<id>/pub links, which use a different scheme.
_GDOCS_RE = re.compile(
    r"^https?://docs\.google\.com/(document|spreadsheets|presentation)/d/(?!e/)([^/?#]+)",
    re.I,
)
# Google Drive direct file link → direct-download endpoint.
_GDRIVE_FILE_RE = re.compile(r"^https?://drive\.google\.com/file/d/([^/?#]+)", re.I)


def _normalize_share_url(url: str) -> str:
    """Rewrite a known share-page link to its direct-download / export form so we get
    the real file. Returns the URL unchanged for everything else."""
    m = _GDOCS_RE.match(url)
    if m:
        kind, doc_id = m.group(1).lower(), m.group(2)
        if kind == "presentation":
            return f"https://docs.google.com/presentation/d/{doc_id}/export/pdf"
        return f"https://docs.google.com/{kind}/d/{doc_id}/export?format=pdf"

    m = _GDRIVE_FILE_RE.match(url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"

    host = _get_domain(url).lower()
    is_onedrive = any(host == h or host.endswith("." + h) for h in _SHARE_DOWNLOAD_HOSTS)
    if is_onedrive and not re.search(r"[?&]download=1(?:&|$)", url):
        return url + ("&" if "?" in url else "?") + "download=1"

    return url


def _is_gdocs_export(url: str) -> bool:
    """True for a Google Docs/Sheets/Slides PDF-export URL (produced by
    _normalize_share_url). These often carry trailing blank pages worth trimming."""
    return "docs.google.com" in url and ("export?format=pdf" in url or "/export/pdf" in url)


# ---------------------------------------------------------------------------
# Viewer registry — pick an online viewer for ANY link the browser can't show
# natively, then render it to PDF. Rules come from config (VIEWERS); first match
# wins. A "{url}" template means "open the raw link directly" (no external viewer).
# ---------------------------------------------------------------------------

def _viewer_matches(rule: str, url: str, mime: str = "") -> bool:
    """Match one viewer rule against a URL / detected mime.

    rule forms: "ext:a,b,c" | "mime:x,y" | "domain:d1,d2" | "*" | bare substring."""
    rule = (rule or "*").strip()
    if rule == "*":
        return True
    if rule.startswith("ext:"):
        wanted = {e.strip().lstrip(".").lower() for e in rule[4:].split(",") if e.strip()}
        return _url_ext(url) in wanted
    if rule.startswith("mime:"):
        m = (mime or "").split(";")[0].strip().lower()
        if not m:
            return False
        return any(part.strip().lower() in m for part in rule[5:].split(",") if part.strip())
    if rule.startswith("domain:"):
        host = _get_domain(url).lower()
        return any(d.strip().lower() in host for d in rule[7:].split(",") if d.strip())
    return rule.lower() in url.lower()


def _is_direct_viewer(template: str) -> bool:
    """A '{url}' template = open the raw link directly, no external viewer wrapper."""
    return (template or "").strip() == "{url}"


def _select_viewer(url: str, mime: str = "") -> str:
    """First matching viewer template for this url/mime ('{url}' if nothing matches)."""
    for entry in VIEWERS:
        if _viewer_matches(entry.get("match", "*"), url, mime):
            return entry.get("url", "{url}")
    return "{url}"


def _needs_viewer(url: str, mime: str = "") -> bool:
    """True when the link must be wrapped in a viewer and rendered (the browser can't
    display the type natively). The first matching NON-wildcard rule decides: a
    non-direct viewer ⇒ render; a direct ('{url}') rule ⇒ natively viewable, no render.
    Types that only hit the '*' wildcard are NOT force-rendered (downloaded as-is)."""
    for entry in VIEWERS:
        rule = (entry.get("match", "*") or "*").strip()
        if rule == "*":
            continue
        if _viewer_matches(rule, url, mime):
            return not _is_direct_viewer(entry.get("url", "{url}"))
    return False


def _build_viewer_url(file_url: str, template: str) -> str:
    """Wrap a file URL in a viewer template; a '{url}' template returns it unchanged."""
    if _is_direct_viewer(template):
        return file_url
    return template.format(url=quote(file_url, safe=""))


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

# Force the whole document to lay out at full height so print_to_pdf captures everything.
_EXPAND_JS = """
    document.documentElement.style.height = 'auto';
    document.documentElement.style.overflow = 'visible';
    document.body.style.height = 'auto';
    document.body.style.overflow = 'visible';
    document.querySelectorAll('*').forEach(el => {
        const s = getComputedStyle(el);
        if (s.overflow === 'hidden' || s.overflowY === 'hidden')
            el.style.overflow = 'visible';
    });
"""

# Print rules to stop page breaks from cutting THROUGH a table row / list item — the
# common cause of "page 2 is shifted / left column empty" on table-based CV templates.
# Chrome moves the whole row/item to the next page instead of splitting it.
_PRINT_CSS_JS = """
    const css = `
        tr, td, th, li, img, figure, .row, .item {
            break-inside: avoid !important;
            page-break-inside: avoid !important;
        }
        thead { display: table-header-group; }
        h1, h2, h3, h4 {
            break-after: avoid !important;
            page-break-after: avoid !important;
        }
    `;
    const style = document.createElement('style');
    style.setAttribute('media', 'print');
    style.textContent = css;
    document.head.appendChild(style);
"""

# Collect every URL a JS-driven viewer may have loaded the real document from:
#   - embeds  : intentional document holders (iframe/embed/object src, download anchors,
#               PDF.js url) — safe to treat images here as the document.
#   - resources: all network requests the page made — used for PDFs only (a page rarely
#               fetches an unrelated .pdf), never images (would catch logos/banners).
_COLLECT_CANDIDATES_JS = """
    const abs = (s) => { try { return new URL(s, location.href).href; } catch (e) { return null; } };
    const embeds = [];
    document.querySelectorAll('iframe,embed,object').forEach(el => {
        const s = abs(el.src || el.getAttribute('data'));
        if (s) embeds.push(s);
    });
    document.querySelectorAll('a[href]').forEach(a => {
        if (a.hasAttribute('download') || /\\.pdf(\\?|$)/i.test(a.href)) {
            const s = abs(a.href);
            if (s) embeds.push(s);
        }
    });
    try {
        const u = window.PDFViewerApplication && window.PDFViewerApplication.url;
        if (u) { const s = abs(u); if (s) embeds.push(s); }
    } catch (e) {}
    const resources = [];
    try { performance.getEntriesByType('resource').forEach(r => resources.push(r.name)); } catch (e) {}
    return { embeds: embeds, resources: resources };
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


def _task_get_page_content(driver, url: str, timeout: int = 60) -> dict:
    """Single browser pass returning html + innerText for JSON parsing."""
    driver.get(url, bypass_cloudflare=True, timeout=timeout)
    driver.run_js(_STEALTH_JS)
    time.sleep(random.uniform(0.8, 1.8))
    return {
        "html": driver.page_html or "",
        "text": driver.run_js("return document.body.innerText") or "",
    }


def _print_page_to_pdf_a4(driver) -> str:
    """Expand the page, then print to multi-page A4 — Chrome auto-paginates into real
    pages (vs one giant page). Returns base64-encoded PDF."""
    driver.run_js(_EXPAND_JS)
    driver.run_js(_PRINT_CSS_JS)
    time.sleep(0.3)
    driver.run_js("window.scrollTo(0, document.body.scrollHeight);")
    time.sleep(random.uniform(0.6, 1.2))
    driver.run_js("window.scrollTo(0, 0);")
    time.sleep(0.3)

    data_b64, _ = driver.run_cdp_command(
        cdp.page.print_to_pdf(
            print_background=True,
            paper_width=_A4_WIDTH_IN,
            paper_height=_A4_HEIGHT_IN,
            margin_top=_MARGIN_IN,
            margin_bottom=_MARGIN_IN,
            margin_left=_MARGIN_IN,
            margin_right=_MARGIN_IN,
            scale=1.0,
            prefer_css_page_size=False,
        )
    )
    return data_b64


def _rank_candidates(found: dict) -> list:
    """Pick fetchable document URLs from the rendered page: PDFs first (from embeds or
    network resources), then images — but images ONLY from intentional embeds
    (iframe/embed/object/anchor), never page resources, to avoid grabbing logos/banners.
    blob:/data: URLs are skipped (cannot be fetched over HTTP)."""
    embeds = (found or {}).get("embeds") or []
    resources = (found or {}).get("resources") or []
    seen, pdfs, imgs = set(), [], []

    def add(bucket, u):
        if not u or u.startswith(("blob:", "data:")) or u in seen:
            return
        seen.add(u)
        bucket.append(u)

    for u in embeds + resources:
        if u and _PDF_RE.search(u):
            add(pdfs, u)
    for u in embeds:
        if u and _IMG_RE.search(u):
            add(imgs, u)
    return pdfs + imgs


def _strip_trailing_blank_pages(pdf_bytes: bytes) -> bytes:
    """Remove blank pages at the END of a rendered PDF.

    Page.printToPDF often appends 1-2 empty pages when the page's laid-out height
    slightly overflows a page multiple (worsened by forced overflow:visible and
    scroll-to-bottom). Best-effort: returns the input unchanged if pypdf is missing,
    parsing fails, or there are no trailing blanks (so pages with real footer/banner
    content are NOT removed — those need the original-PDF route, not trimming)."""
    try:
        import io
        from pypdf import PdfReader, PdfWriter
    except Exception:
        return pdf_bytes

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total = len(reader.pages)
        last = total - 1
        while last > 0:
            page = reader.pages[last]
            has_text = bool((page.extract_text() or "").strip())
            has_images = bool(getattr(page, "images", []))
            if has_text or has_images:
                break
            last -= 1

        if last == total - 1:
            return pdf_bytes  # nothing trailing-blank to trim

        writer = PdfWriter()
        for i in range(last + 1):
            writer.add_page(reader.pages[i])
        out = io.BytesIO()
        writer.write(out)
        logger.info("[download] trimmed %d trailing blank page(s)", total - (last + 1))
        return out.getvalue()
    except Exception as exc:
        logger.debug("[download] blank-page trim skipped: %s", exc)
        return pdf_bytes


def _task_render_to_pdf(driver, url: str, timeout: int = 60) -> str:
    """Render an arbitrary page (e.g. an office-viewer URL) to a paginated A4 PDF.
    Returns base64-encoded PDF."""
    driver.get(url, bypass_cloudflare=True, timeout=timeout)
    driver.run_js(_STEALTH_JS)
    time.sleep(random.uniform(5.0, 7.0))  # office viewers (esp. Office Online) are slow to render + load images
    return _print_page_to_pdf_a4(driver)


def _docx_extract_text(content: bytes) -> str:
    """Extract text from a .docx in document order (paragraphs + table cells) using only
    the stdlib (zipfile + XML) — no heavy parser, no subprocess."""
    import io
    import zipfile
    from xml.etree import ElementTree as ET

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        xml = zf.read("word/document.xml")
    root = ET.fromstring(xml)

    lines = []
    for para in root.iter(f"{ns}p"):
        runs = [t.text for t in para.iter(f"{ns}t") if t.text]
        line = "".join(runs).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _text_to_pdf(text: str) -> bytes:
    """Render plain text to a simple A4 PDF with a Unicode (Vietnamese-capable) font.
    Ugly but carries a real text layer — perfect for Gemini OCR and very cheap to make.
    Fallback renderer, used only when the structured (python-docx) path in _docx_to_pdf
    fails — e.g. a malformed .docx that the stricter python-docx parser rejects but the
    tolerant raw-XML _docx_extract_text can still read."""
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.add_font("cv", "", _PDF_FONT)
    pdf.set_font("cv", size=11)
    width = pdf.epw  # effective page width (inside margins)
    for line in text.split("\n"):
        if line.strip():
            pdf.multi_cell(width, 6, line, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.ln(6)
    return bytes(pdf.output())


def _paragraph_to_markdown(para) -> str:
    """A docx paragraph's runs, wrapped in fpdf2 markdown markers (**bold**, __italic__) so
    _blocks_to_pdf can render inline emphasis without per-run font switching.

    Consecutive runs that share the same bold/italic state are merged into one span BEFORE
    wrapping, then wrapped once. Wrapping each run separately would place a closing marker
    immediately next to the following run's opening marker (`**a****b**`) — fpdf2's markdown
    parser doesn't treat that as two adjacent bold spans, so it prints literal asterisks."""
    groups = []  # (bold, italic, text)
    for run in para.runs:
        if not run.text:
            continue
        style = (bool(run.bold), bool(run.italic))
        if groups and groups[-1][:2] == style:
            bold, italic, prev_text = groups[-1]
            groups[-1] = (bold, italic, prev_text + run.text)
        else:
            groups.append((style[0], style[1], run.text))

    parts = []
    for bold, italic, text in groups:
        if italic:
            text = f"__{text}__"
        if bold:
            text = f"**{text}**"
        parts.append(text)
    return "".join(parts).strip()


def _docx_extract_blocks(content: bytes) -> list:
    """Extract a .docx in document order as a list of blocks:
      ("p", markdown_text)      — a paragraph, bold/italic runs wrapped in markdown markers
      ("tbl", rows)             — rows: list[list[str]], one real table (CV templates are
                                  usually table-based layout, not flowing paragraphs)

    Uses python-docx (structure-aware) instead of raw XML so bold/italic emphasis and table
    grids survive — the old flat-text extraction reads the same text but flattens tables
    into disconnected lines and drops all emphasis."""
    doc = Document(io.BytesIO(content))
    blocks = []
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            para = Paragraph(child, doc)
            text = _paragraph_to_markdown(para)
            if text:
                blocks.append(("p", text))
        elif child.tag == qn("w:tbl"):
            table = Table(child, doc)
            rows = []
            for row in table.rows:
                cells, prev_tc = [], None
                for cell in row.cells:
                    if cell._tc is prev_tc:
                        cells.append("")
                    else:
                        cells.append(cell.text.strip())
                    prev_tc = cell._tc
                if any(cells):
                    rows.append(cells)
            if rows:
                blocks.append(("tbl", rows))
    return blocks


def _blocks_to_pdf(blocks: list) -> bytes:
    """Render extracted docx blocks to an A4 PDF: paragraphs as wrapped text (with
    bold/italic preserved via markdown), tables as real grids (fpdf2 Table) instead of
    flattened lines. Still no images — that's the one thing this route can't recover."""
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.add_font("cv", "", _PDF_FONT)
    pdf.add_font("cv", "B", _PDF_FONT_BOLD)
    pdf.add_font("cv", "I", _PDF_FONT_ITALIC)
    pdf.add_font("cv", "BI", _PDF_FONT_BOLD_ITALIC)
    pdf.set_font("cv", size=11)
    width = pdf.epw
    for kind, value in blocks:
        if kind == "p":
            pdf.multi_cell(width, 6, value, new_x="LMARGIN", new_y="NEXT", markdown=True)
        else:
            with pdf.table(text_align="LEFT", first_row_as_headings=False) as table:
                for row_cells in value:
                    row = table.row()
                    for cell_text in row_cells:
                        row.cell(cell_text)
            pdf.ln(2)
    return bytes(pdf.output())


def _docx_to_pdf(content: bytes) -> bytes:
    try:
        blocks = _docx_extract_blocks(content)
        if blocks:
            return _blocks_to_pdf(blocks)
    except Exception as exc:
        logger.warning("[download] structured docx extraction failed (%s) — flat-text fallback", exc)

    text = _docx_extract_text(content)
    if not text.strip():
        raise ValueError("no text extracted from docx")
    return _text_to_pdf(text)


def _task_capture_document(driver, url: str, timeout: int = 60) -> dict:
    """
    Render a (JS-driven) viewer page, then return both:
      - candidates : ranked document URLs the page loaded, so the caller can fetch the
                     ORIGINAL file (best quality / OCR-friendly), and
      - pdf_b64    : a paginated A4 PDF of the page, used as a fallback when no
                     fetchable document URL is found.
    """
    driver.get(url, bypass_cloudflare=True, timeout=timeout)
    driver.run_js(_STEALTH_JS)
    time.sleep(random.uniform(1.0, 2.0))

    # Viewer pages fetch the real document via JS after load — poll until a PDF shows up
    # (bounded, so images-only / no-document pages don't wait the full window).
    deadline = time.monotonic() + min(timeout, 20)
    while time.monotonic() < deadline:
        found = driver.run_js(_COLLECT_CANDIDATES_JS) or {}
        urls = (found.get("embeds") or []) + (found.get("resources") or [])
        if any(u and _PDF_RE.search(u) for u in urls):
            break
        time.sleep(0.6)

    found = driver.run_js(_COLLECT_CANDIDATES_JS) or {}
    return {
        "candidates": _rank_candidates(found),
        "pdf_b64": _print_page_to_pdf_a4(driver),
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
        Always yields a real file (PDF/image/doc) — never an HTML viewer page — so the
        result is OCR-ready.

          0. viewer-required type (per the VIEWERS registry — office docs and anything
             mapped to a non-direct viewer) → render to a paginated A4 PDF.
          1. httpx/curl_cffi fast-path — S3 pre-signed, CDN, public files.
               • real file        → return as-is.
               • HTML viewer page → render in a browser and capture (step 3).
          2. fast-path network error → CDP file download, then page capture.
          3. browser capture: fetch the original document the viewer loaded
             (best quality); if none is found, render the page to a paginated A4 PDF.

        Fragment (#...) is stripped automatically. *timeout* applies to the HTTP
        fast-path and each browser operation.
        """
        # Share pages (OneDrive/SharePoint) render blank in headless — rewrite to the
        # direct-download URL so we fetch the real file and convert it instead.
        url = _normalize_share_url(url)

        await domain_throttler.throttle(_get_domain(url))

        # Viewer-required types (office docs, or anything mapped to a non-direct viewer
        # in the VIEWERS registry) → render to PDF instead of returning raw bytes.
        if _needs_viewer(url):
            logger.info("[download] viewer-required type — rendering to PDF: %s", url)
            return await self._render_document(url, timeout)

        try:
            logger.info("[download] fast-path: %s", url)
            content, mime, filename = await self._fetch(url, timeout)
            if _needs_viewer(url, mime):
                logger.info("[download] viewer-required type (by content-type) — rendering to PDF")
                return await self._render_document(url, timeout, content, mime, filename)
            if not is_html_content(content, mime):
                # Google Docs PDF export often appends trailing blank pages — trim them
                # (layout of content pages is untouched; only empty END pages drop).
                if mime == "application/pdf" and _is_gdocs_export(url):
                    content = _strip_trailing_blank_pages(content)
                logger.info("[download] OK  %d bytes  %s  %s", len(content), mime, filename)
                return content, mime, filename
            logger.info("[download] fast-path returned an HTML page — capturing via browser")
            return await self._browser_capture_document(url, timeout)
        except Exception as exc:
            logger.warning("[download] fast-path failed (%s), using browser", exc)

        try:
            return await self._browser_cdp_download(url, timeout)
        except Exception as exc:
            logger.warning("[download] CDP file-download failed (%s), capturing page instead", exc)
            return await self._browser_capture_document(url, timeout)

    async def _browser_cdp_download(self, url: str, timeout: int) -> Tuple[bytes, str, str]:
        """Browser CDP download to an isolated dir — for session/Cloudflare-gated direct files."""
        tmpdir = tempfile.mkdtemp(prefix="bota_dl_")
        try:
            logger.info("[download] browser CDP download: %s", url)
            result = await self.pool.run(_task_download_to_dir, url, tmpdir, timeout)
            logger.info("[download] browser OK  %d bytes  %s  %s", len(result[0]), result[1], result[2])
            return result
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    async def _render_document(self, file_url: str, timeout: int,
                               content: bytes = None, mime: str = None, filename: str = None
                               ) -> Tuple[bytes, str, str]:
        """Render a viewer-required document to PDF.

        .docx → a lightweight TEXT-ONLY PDF (pure Python: stdlib XML + fpdf2). Ugly (no
        images/layout) but cheap and concurrency-safe — handles hundreds of CVs at once
        without spawning heavy processes, and keeps a text layer for Gemini OCR.
        Everything else is rendered through its matching viewer (see the VIEWERS registry).

        Pass pre-fetched (content, mime, filename) to avoid downloading the file twice."""
        name = (filename or "").lower()
        looks_docx = (
            name.endswith(".docx")
            or _url_ext(file_url) == "docx"
            or (mime and "wordprocessingml" in (mime or ""))
        )
        if looks_docx:
            if content is None:
                try:
                    content, mime, filename = await self._fetch(file_url, timeout)
                except Exception as exc:
                    logger.warning("[download] docx fetch failed (%s) — viewer fallback", exc)
                    return await self._render_via_viewer(file_url, timeout, mime or "")
            try:
                pdf = await asyncio.to_thread(_docx_to_pdf, content)
                logger.info("[download] docx → text PDF (lightweight, %d bytes)", len(pdf))
                return pdf, "application/pdf", "document.pdf"
            except Exception as exc:
                logger.warning("[download] lightweight docx→PDF failed (%s) — viewer fallback", exc)

        return await self._render_via_viewer(file_url, timeout, mime or "")

    async def _render_via_viewer(self, file_url: str, timeout: int, mime: str = "") -> Tuple[bytes, str, str]:
        """Render a link through its matching viewer (VIEWERS registry) and print to A4.
        A '{url}' viewer opens the raw link directly. Lower fidelity than the original
        file (a viewer may drop images) and needs a publicly reachable URL."""
        template = _select_viewer(file_url, mime)
        viewer_url = _build_viewer_url(file_url, template)
        logger.info("[download] rendering via viewer [%s]: %s", template, viewer_url)
        b64 = await self.pool.run(_task_render_to_pdf, viewer_url, timeout)
        pdf = _strip_trailing_blank_pages(base64.b64decode(b64))
        logger.info("[download] rendered to PDF via viewer (%d bytes)", len(pdf))
        return pdf, "application/pdf", "document.pdf"

    async def _browser_capture_document(self, url: str, timeout: int) -> Tuple[bytes, str, str]:
        """Render a viewer page, fetch the original document it loaded (PDF/image);
        fall back to a paginated A4 PDF of the page."""
        result = await self.pool.run(_task_capture_document, url, timeout)

        for cand in result.get("candidates", []):
            try:
                content, mime, filename = await self._fetch(cand, timeout)
                if not is_html_content(content, mime) and (
                    mime == "application/pdf" or mime.startswith("image/")
                ):
                    logger.info("[download] extracted embedded document: %s (%s, %d bytes)",
                                cand, mime, len(content))
                    return content, mime, filename
            except Exception as exc:
                logger.debug("[download] candidate fetch failed %s: %s", cand, exc)

        pdf = _strip_trailing_blank_pages(base64.b64decode(result["pdf_b64"]))
        logger.info("[download] no embedded document found — returning rendered A4 PDF (%d bytes)", len(pdf))
        return pdf, "application/pdf", "page.pdf"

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
