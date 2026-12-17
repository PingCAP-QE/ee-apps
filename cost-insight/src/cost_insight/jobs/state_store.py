from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

CURRENT_SOURCE_OWNER = '_resource_current_source_owner'


@dataclass(frozen=True)
class JobState:
    job_name: str
    watermark: dict[str, Any]
    last_started_at: datetime | None
    last_succeeded_at: datetime | None
    last_status: str
    last_error: str | None


_SELECT_JOB_STATE_EXISTS = text(
    """
    SELECT 1
    FROM cost_job_state
    WHERE job_name = :job_name
    """
)

_SELECT_JOB_STATE = text(
    """
    SELECT
      job_name,
      watermark_json,
      last_started_at,
      last_succeeded_at,
      last_status,
      last_error
    FROM cost_job_state
    WHERE job_name = :job_name
    """
)


def get_job_state(connection: Connection, job_name: str, *, for_update: bool = False) -> JobState | None:
    statement = _SELECT_JOB_STATE
    if for_update and connection.dialect.name != "sqlite":
        statement = text(_SELECT_JOB_STATE.text + " FOR UPDATE")
    row = connection.execute(statement, {"job_name": job_name}).mappings().first()
    if row is None:
        return None
    return JobState(
        job_name=row["job_name"],
        watermark=_parse_watermark(row["watermark_json"]),
        last_started_at=_coerce_datetime(row["last_started_at"]),
        last_succeeded_at=_coerce_datetime(row["last_succeeded_at"]),
        last_status=str(row["last_status"]),
        last_error=row["last_error"],
    )


def mark_job_started(connection: Connection, job_name: str, watermark: dict[str, Any]) -> None:
    _upsert_job_state(
        connection,
        job_name=job_name,
        watermark=watermark,
        status="running",
        set_started=True,
        error=None,
    )


def checkpoint_job_watermark(
    connection: Connection,
    job_name: str,
    watermark: dict[str, Any],
    *,
    _current_control: bool = False,
) -> None:
    if job_name.startswith('resource_current:') and not _current_control:
        raise ValueError('Current control checkpoint requires its locked protocol merge')
    if (hasattr(connection,'current_job_checkpoint')
            and not connection.current_job_checkpoint(job_name,watermark)):
        return
    if not _current_source_owner_matches(connection,job_name,watermark):
        return
    statement = (
        text(
            """
            UPDATE cost_job_state
            SET watermark_json = :watermark_json,
                updated_at = CURRENT_TIMESTAMP
            WHERE job_name = :job_name
            """
        )
        if connection.dialect.name == "sqlite"
        else text(
            """
            UPDATE cost_job_state
            SET watermark_json = CAST(:watermark_json AS JSON),
                updated_at = CURRENT_TIMESTAMP
            WHERE job_name = :job_name
            """
        )
    )
    result = connection.execute(
        statement,
        {
            "job_name": job_name,
            "watermark_json": json.dumps(watermark, sort_keys=True),
        },
    )
    if result.rowcount != 1 and connection.execute(
        _SELECT_JOB_STATE_EXISTS, {"job_name": job_name}
    ).scalar() != 1:
        raise ValueError(f"Cannot checkpoint missing job state: {job_name}")


def mark_job_succeeded(connection: Connection, job_name: str, watermark: dict[str, Any]) -> None:
    _upsert_job_state(
        connection,
        job_name=job_name,
        watermark=watermark,
        status="succeeded",
        set_succeeded=True,
        error=None,
    )


def mark_job_failed(
    connection: Connection,
    job_name: str,
    watermark: dict[str, Any],
    error: str,
) -> None:
    _upsert_job_state(
        connection,
        job_name=job_name,
        watermark=watermark,
        status="failed",
        error=error[:65535],
    )


def _parse_watermark(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return {}
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Unsupported watermark_json payload: {value!r}")


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed
    raise ValueError(f"Unsupported datetime value: {value!r}")


def _current_source_owner_matches(connection,job_name,watermark):
    # Non-current/old jobs keep their original semantics. The nonce also covers
    # a source fetch failing before its W manifest is known (no input token yet).
    owner=watermark.get(CURRENT_SOURCE_OWNER)
    if owner is None:
        return True
    from cost_insight.jobs import resource_current
    if not resource_current.enabled():
        return True
    previous=get_job_state(connection,job_name,for_update=True)
    return previous is None or previous.watermark.get(CURRENT_SOURCE_OWNER)==owner


def _upsert_job_state(
    connection: Connection,
    *,
    job_name: str,
    watermark: dict[str, Any],
    status: str,
    error: str | None,
    set_started: bool = False,
    set_succeeded: bool = False,
) -> None:
    if job_name.startswith('resource_current:'):
        raise ValueError('Current control rows must be merged under their W lock')
    if (hasattr(connection, 'current_job_status')
            and not connection.current_job_status(job_name,status,watermark)):
        return
    if not set_started and not _current_source_owner_matches(connection,job_name,watermark):
        return
    connection.execute(
        _build_upsert_statement(connection),
        {
            "job_name": job_name,
            "watermark_json": json.dumps(watermark, sort_keys=True),
            "last_status": status,
            "last_error": error,
            "set_started": 1 if set_started else 0,
            "set_succeeded": 1 if set_succeeded else 0,
        },
    )


def _build_upsert_statement(connection: Connection):
    if connection.dialect.name == "sqlite":
        return text(
            """
            INSERT INTO cost_job_state (
              job_name,
              watermark_json,
              last_started_at,
              last_succeeded_at,
              last_status,
              last_error,
              updated_at
            ) VALUES (
              :job_name,
              :watermark_json,
              CASE WHEN :set_started = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
              CASE WHEN :set_succeeded = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
              :last_status,
              :last_error,
              CURRENT_TIMESTAMP
            )
            ON CONFLICT(job_name) DO UPDATE SET
              watermark_json = excluded.watermark_json,
              last_started_at = CASE
                WHEN :set_started = 1 THEN CURRENT_TIMESTAMP
                ELSE cost_job_state.last_started_at
              END,
              last_succeeded_at = CASE
                WHEN :set_succeeded = 1 THEN CURRENT_TIMESTAMP
                ELSE cost_job_state.last_succeeded_at
              END,
              last_status = excluded.last_status,
              last_error = excluded.last_error,
              updated_at = CURRENT_TIMESTAMP
            """
        )
    return text(
        """
        INSERT INTO cost_job_state (
          job_name,
          watermark_json,
          last_started_at,
          last_succeeded_at,
          last_status,
          last_error
        ) VALUES (
          :job_name,
          CAST(:watermark_json AS JSON),
          CASE WHEN :set_started = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
          CASE WHEN :set_succeeded = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
          :last_status,
          :last_error
        )
        ON DUPLICATE KEY UPDATE
          watermark_json = CAST(:watermark_json AS JSON),
          last_started_at = CASE
            WHEN :set_started = 1 THEN CURRENT_TIMESTAMP
            ELSE last_started_at
          END,
          last_succeeded_at = CASE
            WHEN :set_succeeded = 1 THEN CURRENT_TIMESTAMP
            ELSE last_succeeded_at
          END,
          last_status = VALUES(last_status),
          last_error = VALUES(last_error),
          updated_at = CURRENT_TIMESTAMP
        """
    )
