import json
import os


MAX_BROWSERS = 3
HOST = "0.0.0.0"
PORT = 8000
PER_DOMAIN_THROTTLE_SECONDS = 2.0
BROWSER_OP_TIMEOUT = 120

config_path = "config.json"
if os.path.exists(config_path):
    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        MAX_BROWSERS = data.get("MAX_BROWSERS", MAX_BROWSERS)
        HOST = data.get("HOST", HOST)
        PORT = data.get("PORT", PORT)
        PER_DOMAIN_THROTTLE_SECONDS = data.get("PER_DOMAIN_THROTTLE_SECONDS", PER_DOMAIN_THROTTLE_SECONDS)
        BROWSER_OP_TIMEOUT = data.get("BROWSER_OP_TIMEOUT", BROWSER_OP_TIMEOUT)