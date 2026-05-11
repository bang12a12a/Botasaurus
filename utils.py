import mimetypes
import re
from urllib.parse import urlparse, unquote

import filetype


def detect_mime_type(content: bytes, url: str = "", declared_type: str = "") -> str:
    """Detect MIME type using magic bytes first, then fallback chain."""
    kind = filetype.guess(content[:8192])
    if kind:
        return kind.mime

    if declared_type and "text/html" not in declared_type:
        return declared_type.split(";")[0].strip()

    path = urlparse(url).path
    mime, _ = mimetypes.guess_type(path)
    if mime:
        return mime

    return "application/octet-stream"


def extract_filename(url: str, headers: dict = None) -> str:
    """Extract filename from Content-Disposition header or URL path."""
    headers = headers or {}

    cd = headers.get("content-disposition", "")
    if cd:
        match = re.search(r'filename[^;=\n]*=([\'"]?)([^\'";\n]+)\1', cd, re.I)
        if match:
            return unquote(match.group(2).strip().strip('"').strip("'"))

    path = urlparse(url).path.split("?")[0]
    filename = path.split("/")[-1]
    if filename and "." in filename:
        return unquote(filename)

    return "download"


def is_html_content(content: bytes, content_type: str = "") -> bool:
    """Return True if the content appears to be an HTML page."""
    if "text/html" in content_type.lower():
        return True
    try:
        sample = content[:512].decode("utf-8", errors="ignore").strip().lower()
        return sample.startswith("<!doctype html") or "<html" in sample[:200]
    except Exception:
        return False
