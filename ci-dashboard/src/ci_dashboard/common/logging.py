from __future__ import annotations

import json
import logging
import os
import sys


class _CloudFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "severity": record.levelname,
            "logger": record.name,
            "message": super().format(record),
        })


def configure_logging(level: str = "INFO") -> None:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_CloudFormatter())
        logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), handlers=[handler])
        return
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
