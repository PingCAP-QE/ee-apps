"""Read candidates for log archival, error analysis and flaky issue sync."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

LOG = logging.getLogger(__name__)
_T = TypeVar("_T")


def read_error_candidates(engine: Engine, load: Callable[[Connection], _T]) -> _T:
    """Repeat the read-only snapshot once if MySQL disconnects during a SELECT.

    Materialize all rows inside load. Fetching logs, classification, uploads and
    writes must happen after this returns. Connection setup has its own budget.
    """
    def read_once() -> _T:
        with engine.begin() as connection:
            return load(connection)

    try:
        return read_once()
    except OperationalError as exc:
        code = exc.orig.args[0] if exc.orig and exc.orig.args else None
        if (
            not exc.connection_invalidated
            or code not in (2006, 2013)
            or not re.match(r"\s*SELECT\s", exc.statement or "", re.IGNORECASE)
        ):
            raise
        LOG.warning("Retrying error candidate scan after MySQL disconnect (errno=%s)", code)

    time.sleep(0.25)
    return read_once()
