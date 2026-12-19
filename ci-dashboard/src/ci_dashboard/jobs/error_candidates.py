"""Read the input to the log archive and error analysis jobs."""

from __future__ import annotations

import logging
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
            or not (exc.statement or "").lstrip().upper().startswith("SELECT ")
        ):
            raise
        LOG.warning("Retrying error candidate scan after MySQL disconnect (errno=%s)", code)

    time.sleep(0.25)
    return read_once()
