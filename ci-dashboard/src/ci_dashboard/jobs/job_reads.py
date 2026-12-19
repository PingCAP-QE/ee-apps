"""Recover interrupted reads before handing job data to a writer."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

LOG = logging.getLogger(__name__)
_T = TypeVar("_T")


def read_job_snapshot(engine: Engine, load: Callable[[Connection], _T]) -> _T:
    """Read a complete snapshot and close the transaction before returning it."""
    with read_job_batch(engine, load) as (_, result):
        return result


@contextmanager
def read_job_batch(engine: Engine, load: Callable[[Connection], _T]) -> Iterator[tuple[Connection, _T]]:
    """Retry only the initial read of a batch, keeping its transaction for the caller.

    Materialize all rows inside load, without writes or other side effects. Only
    the load call is inside the handler. Processing, writes and commit run once.
    """
    with engine.begin() as connection:
        try:
            result = load(connection)
        except OperationalError as exc:
            code = exc.orig.args[0] if exc.orig and exc.orig.args else None
            if (
                not exc.connection_invalidated
                or code not in (2006, 2013)
                or not re.match(r"\s*SELECT\s", exc.statement or "", re.IGNORECASE)
            ):
                raise
            connection.rollback()
            LOG.warning("Retrying job read after MySQL disconnect (errno=%s)", code)
        else:
            yield connection, result
            return

    time.sleep(0.25)
    with engine.begin() as connection:
        yield connection, load(connection)
