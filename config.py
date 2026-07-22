import json
import os


MAX_BROWSERS = 3
HOST = "0.0.0.0"
PORT = 8000
PER_DOMAIN_THROTTLE_SECONDS = 2.0
BROWSER_OP_TIMEOUT = 120
LOG_DIR = "logs"
# Office Online viewer for office docs the browser can't display natively.
# {url} = the encoded file URL. Alternative: https://docs.google.com/gview?embedded=true&url={url}
OFFICE_VIEWER = "https://view.officeapps.live.com/op/embed.aspx?src={url}"

# Viewer registry — for ANY link the browser can't display natively, decides which
# online viewer to wrap it in before rendering to a paginated A4 PDF. First match wins.
#   match : "ext:a,b,c" | "mime:x,y" | "domain:d1,d2" | "*" (wildcard, last resort)
#   url   : viewer template; "{url}" = open the raw link directly (no external viewer)
# Override the whole list via "VIEWERS" in config.json.
VIEWERS = None  # populated below — explicit config.json list, or the default built here

config_path = "config.json"
if os.path.exists(config_path):
    # Tolerant load: a malformed config.json (e.g. single backslash in a Windows path)
    # must NOT crash the service — warn and fall back to the defaults above.
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        MAX_BROWSERS = data.get("MAX_BROWSERS", MAX_BROWSERS)
        HOST = data.get("HOST", HOST)
        PORT = data.get("PORT", PORT)
        PER_DOMAIN_THROTTLE_SECONDS = data.get("PER_DOMAIN_THROTTLE_SECONDS", PER_DOMAIN_THROTTLE_SECONDS)
        BROWSER_OP_TIMEOUT = data.get("BROWSER_OP_TIMEOUT", BROWSER_OP_TIMEOUT)
        LOG_DIR = data.get("LOG_DIR", LOG_DIR)
        OFFICE_VIEWER = data.get("OFFICE_VIEWER", OFFICE_VIEWER)
        VIEWERS = data.get("VIEWERS", None)
    except (ValueError, OSError) as exc:
        print(f"[config] WARNING: invalid {config_path} ({exc}) -- using default settings")

if not VIEWERS:
    # Built-in default registry. The office ext/mime knowledge that used to live in
    # scraper.py (_OFFICE_RE / _OFFICE_MIMES) now lives here so viewers are config-driven.
    VIEWERS = [
        {"match": "ext:doc,docx,xls,xlsx,ppt,pptx,odt,ods,odp,rtf", "url": OFFICE_VIEWER},
        {"match": "mime:msword,wordprocessingml,ms-excel,spreadsheetml,ms-powerpoint,presentationml,opendocument,application/rtf", "url": OFFICE_VIEWER},
        {"match": "ext:pdf,png,jpg,jpeg,webp,gif,bmp,svg,txt,htm,html", "url": "{url}"},
        {"match": "mime:application/pdf,image/", "url": "{url}"},
        {"match": "*", "url": "https://docs.google.com/gview?embedded=true&url={url}"},
    ]