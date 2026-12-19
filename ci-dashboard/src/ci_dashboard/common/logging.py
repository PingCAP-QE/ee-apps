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


def configure_uvicorn_logging() -> None:
    """Emit Uvicorn server logs with their original severity in Kubernetes."""
    if not os.environ.get("KUBERNETES_SERVICE_HOST"):
        return

    from uvicorn.logging import DefaultFormatter

    # Uvicorn bypasses the root logger. Its access logger has a separate handler.
    for handler in logging.getLogger("uvicorn").handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and handler.name == "default"
            and handler.stream is sys.stderr
            and isinstance(handler.formatter, DefaultFormatter)
        ):
            handler.setFormatter(_CloudFormatter())
            handler.setStream(sys.stdout)
