"""
log_setup.py — application logging.

Writes to one file per hour named  logs-YYYYMMDDHH.txt  inside the configured
log directory (same scheme as the HRM ProgramLogs), plus a console mirror.
The active file is switched automatically when the local hour changes.
"""

import logging
import os
from datetime import datetime

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class HourlyFileHandler(logging.Handler):
    """Append log records to logs-YYYYMMDDHH.txt, rolling to a new file each hour."""

    def __init__(self, log_dir: str):
        super().__init__()
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self._hour_key = None
        self._stream = None

    def _ensure_stream(self):
        hour_key = datetime.now().strftime("%Y%m%d%H")
        # Reopen on hour change OR if the stream was closed — uvicorn's logging setup
        # calls logging.shutdown() at startup, which closes our (still-attached) handler.
        if self._stream is None or self._stream.closed or hour_key != self._hour_key:
            if self._stream is not None and not self._stream.closed:
                try:
                    self._stream.close()
                except Exception:
                    pass
            path = os.path.join(self.log_dir, f"logs-{hour_key}.txt")
            self._stream = open(path, "a", encoding="utf-8")
            self._hour_key = hour_key
        return self._stream

    def emit(self, record):
        try:
            stream = self._ensure_stream()
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:
            self.handleError(record)

    def close(self):
        if self._stream:
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._hour_key = None
        super().close()


def setup_logging(log_dir: str, level: int = logging.INFO) -> logging.Logger:
    """Configure the root logger with a console handler and an hourly file handler.

    Falls back to console-only if the log directory cannot be created."""
    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    try:
        file_handler = HourlyFileHandler(log_dir)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
        root.info("Logging to hourly files in: %s", os.path.abspath(log_dir))
    except Exception as exc:
        root.error("Could not initialise file logging in %s (%s) — console only", log_dir, exc)

    return root
