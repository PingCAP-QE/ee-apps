from __future__ import annotations

import json
from datetime import datetime

import pytest
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from ci_dashboard.common.config import DatabaseSettings, JobSettings, Settings
from ci_dashboard.jobs.state_store import get_job_state
from ci_dashboard.jobs.sync_pr_events import (
    _extract_branch_metadata,
    _hash_key,
    _parse_timeline,
    run_sync_pr_events,
    run_sync_pr_events_for_time_window,
)


def _settings(batch_size: int = 100) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url="sqlite+pysqlite:///:memory:",
            host=None,
            port=None,
            user=None,
            password=None,
            database=None,
            ssl_ca=None,
        ),
        jobs=JobSettings(batch_size=batch_size),
        log_level="INFO",
    )


def _insert_build(
    sqlite_engine,
    *,
    source_prow_row_id: int | None = 1,
    source_prow_job_id: str = "prow-job-1",
    repo_full_name: str = "pingcap/tidb",
    pr_number: int = 101,
) -> None:
    org, repo = repo_full_name.split("/", 1)
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_builds (
                  source_prow_row_id, source_prow_job_id, namespace, job_name, job_type, state,
                  optional, report, org, repo, repo_full_name, base_ref, pr_number, is_pr_build,
                  context, url, normalized_build_url, author, retest, event_guid, build_id,
                  pod_name, pending_time, start_time, completion_time, queue_wait_seconds,
                  run_seconds, total_seconds, head_sha, target_branch, cloud_phase, is_flaky,
                  is_retry_loop, has_flaky_case_match, failure_category, failure_subcategory
                ) VALUES (
                  :source_prow_row_id, :source_prow_job_id, 'prow', 'unit-test', 'presubmit', 'failure',
                  0, 1, :org, :repo, :repo_full_name, 'master', :pr_number, 1,
                  'unit-test', 'https://prow.tidb.net/jenkins/job/x/1/display/redirect',
                  'https://prow.tidb.net/jenkins/job/x/1/', 'alice', 0, 'guid', '1', NULL, NULL, '2026-04-13 10:00:00',
                  '2026-04-13 10:10:00', 10, 600, 610, 'abc123', NULL, 'GCP', 0, 0, 0, NULL, NULL
                )
                """
            ),
            {
                "source_prow_row_id": source_prow_row_id,
                "source_prow_job_id": source_prow_job_id,
                "org": org,
                "repo": repo,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
            },
        )


def _insert_ticket(
    sqlite_engine,
    *,
    repo: str = "pingcap/tidb",
    number: int = 101,
    created_at: str = "2026-04-13 08:00:00",
    updated_at: str = "2026-04-13 11:00:00",
    timeline: list[dict] | None = None,
    branches: dict | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO github_tickets (
                  type, repo, number, created_at, updated_at, timeline, branches
                ) VALUES (
                  'pull', :repo, :number, :created_at, :updated_at, :timeline, :branches
                )
                """
            ),
            {
                "repo": repo,
                "number": number,
                "created_at": created_at,
                "updated_at": updated_at,
                "timeline": json.dumps(timeline or []),
                "branches": json.dumps(branches or {}),
            },
        )


def test_sync_pr_events_end_to_end(sqlite_engine) -> None:
    _insert_build(sqlite_engine)
    _insert_ticket(
        sqlite_engine,
        timeline=[
            {
                "event": "committed",
                "sha": "deadbeef",
                "author": {"name": "alice", "date": "2026-04-13T09:00:00Z"},
            },
            {
                "event": "commented",
                "id": 55,
                "body": "/retest",
                "created_at": "2026-04-13T09:05:00Z",
                "user": {"login": "bob"},
            },
            {
                "event": "commented",
                "id": 56,
                "body": "say /retest to rerun",
                "created_at": "2026-04-13T09:06:00Z",
                "user": {"login": "bot"},
            },
        ],
        branches={
            "base": {"ref": "release-8.5"},
            "head": {"ref": "feature-x", "sha": "deadbeef"},
        },
    )

    summary = run_sync_pr_events(sqlite_engine, _settings())

    assert summary.candidate_prs == 1
    assert summary.ticket_rows_fetched == 1
    assert summary.events_written == 3
    assert summary.last_build_source_prow_row_id_seen == 1
    assert summary.last_ticket_updated_at == "2026-04-13 11:00:00"

    with sqlite_engine.begin() as connection:
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT event_type, event_key, retest_event, actor_login, commit_sha, target_branch, head_ref, head_sha
                    FROM ci_l1_pr_events
                    ORDER BY event_time, id
                    """
                )
            ).mappings()
        )
        state = get_job_state(connection, "ci-sync-pr-events")

    assert {row["event_type"] for row in rows} == {
        "pr_snapshot",
        "committed",
        "retest_comment",
    }
    row_by_type = {row["event_type"]: row for row in rows}
    assert row_by_type["pr_snapshot"]["event_key"] == "pr_snapshot"
    assert row_by_type["pr_snapshot"]["target_branch"] == "release-8.5"
    assert row_by_type["pr_snapshot"]["head_ref"] == "feature-x"
    assert row_by_type["committed"]["commit_sha"] == "deadbeef"
    assert row_by_type["retest_comment"]["retest_event"] == 1
    assert row_by_type["retest_comment"]["actor_login"] == "bob"
    assert state is not None
    assert state.last_status == "succeeded"
    assert state.watermark == {
        "last_build_source_prow_row_id_seen": 1,
        "last_ticket_updated_at": "2026-04-13 11:00:00",
    }


def test_sync_pr_events_refreshes_tracked_prs_when_ticket_changes(sqlite_engine) -> None:
    _insert_build(sqlite_engine, source_prow_row_id=10, source_prow_job_id="prow-job-10")
    _insert_ticket(
        sqlite_engine,
        updated_at="2026-04-13 11:00:00",
        branches={"base": {"ref": "master"}, "head": {"ref": "feature-a", "sha": "aaa"}},
    )

    first_summary = run_sync_pr_events(sqlite_engine, _settings())
    assert first_summary.events_written == 1

    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE github_tickets
                SET updated_at = '2026-04-13 12:00:00',
                    branches = :branches
                WHERE repo = 'pingcap/tidb' AND number = 101
                """
            ),
            {"branches": json.dumps({"base": {"ref": "release-8.6"}, "head": {"ref": "feature-a", "sha": "aaa"}})},
        )

    second_summary = run_sync_pr_events(sqlite_engine, _settings())
    assert second_summary.candidate_prs == 1
    assert second_summary.events_written == 1
    assert second_summary.last_ticket_updated_at == "2026-04-13 12:00:00"

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT target_branch
                FROM ci_l1_pr_events
                WHERE repo = 'pingcap/tidb' AND pr_number = 101 AND event_key = 'pr_snapshot'
                """
            )
        ).fetchone()

    assert row is not None
    assert row[0] == "release-8.6"


@pytest.mark.parametrize("source_prow_row_id", [1, None], ids=["prow", "jenkins-only"])
@pytest.mark.parametrize(
    "ticket_updated_at",
    [
        "2026-04-14 11:00:00",
        "2026-04-14 11:00:00.400",
        "2026-04-14 11:00:00.600",
        "2026-04-14T19:00:00.400+08:00",
        "2026-04-14 06:00:00.600-05:00",
    ],
    ids=["seconds", "fraction-low", "fraction-high", "positive-offset", "negative-offset"],
)
def test_sync_pr_events_refreshes_late_update_behind_global_watermark(
    sqlite_engine,
    source_prow_row_id: int | None,
    ticket_updated_at: str,
) -> None:
    _insert_build(sqlite_engine, source_prow_row_id=source_prow_row_id)
    _insert_ticket(
        sqlite_engine,
        updated_at="2026-04-14 10:59:59",
        branches={"base": {"ref": "master"}, "head": {"sha": "old"}},
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=10,
        source_prow_job_id="newer-ticket-build",
        repo_full_name="pingcap/tiflash",
    )
    _insert_ticket(sqlite_engine, repo="pingcap/tiflash", updated_at="2026-04-15 11:00:00")
    first_summary = run_sync_pr_events(sqlite_engine, _settings())
    assert first_summary.last_ticket_updated_at == "2026-04-15 11:00:00"

    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE github_tickets
                SET updated_at = :updated_at,
                    branches = :branches,
                    timeline = :timeline
                WHERE repo = 'pingcap/tidb' AND number = 101
                """
            ),
            {
                "updated_at": ticket_updated_at,
                "branches": json.dumps({"base": {"ref": "release-8.5"}, "head": {"sha": "new"}}),
                "timeline": json.dumps([
                    {"event": "committed", "sha": "new", "committer": {"date": "2026-04-14T09:00:00Z"}},
                    {"event": "commented", "id": 55, "body": "/retest", "created_at": "2026-04-14T09:05:00Z"},
                ]),
            },
        )

    second_summary = run_sync_pr_events(sqlite_engine, _settings(batch_size=1))
    repeat_summary = run_sync_pr_events(sqlite_engine, _settings())

    assert second_summary.candidate_prs == 1
    assert second_summary.ticket_rows_fetched == 1
    assert second_summary.events_written == 3
    assert second_summary.last_ticket_updated_at == "2026-04-15 11:00:00"
    assert second_summary.last_build_source_prow_row_id_seen == 10
    assert repeat_summary.candidate_prs == 0
    assert repeat_summary.events_written == 0
    with sqlite_engine.begin() as connection:
        snapshot = connection.execute(
            text(
                """
                SELECT event_time, target_branch, head_sha
                FROM ci_l1_pr_events
                WHERE repo = 'pingcap/tidb' AND pr_number = 101 AND event_key = 'pr_snapshot'
                """
            )
        ).one()
        assert snapshot == ("2026-04-14 11:00:00", "release-8.5", "new")
        assert set(connection.execute(
            text(
                """
                SELECT event_key FROM ci_l1_pr_events
                WHERE repo = 'pingcap/tidb' AND pr_number = 101
                """
            )
        ).scalars()) == {"pr_snapshot", "committed:new:2026-04-14T09:00:00", "retest_comment:55"}


@pytest.mark.parametrize("source_prow_row_id", [1, None], ids=["prow", "jenkins-only"])
@pytest.mark.parametrize("ticket_updated_at", ["2026-04-13 11:00:00", "2026-04-15 11:00:00"])
def test_sync_pr_events_recovers_late_ticket_without_new_build(
    sqlite_engine,
    source_prow_row_id: int | None,
    ticket_updated_at: str,
) -> None:
    _insert_build(sqlite_engine, source_prow_row_id=source_prow_row_id)
    _insert_build(
        sqlite_engine,
        source_prow_row_id=10,
        source_prow_job_id="tracked-build",
        repo_full_name="pingcap/tiflash",
    )
    _insert_ticket(
        sqlite_engine,
        repo="pingcap/tiflash",
        updated_at="2026-04-14 11:00:00",
        branches={"base": {"ref": "master"}},
    )

    first_summary = run_sync_pr_events(sqlite_engine, _settings())

    assert first_summary.ticket_rows_fetched == 1
    assert first_summary.events_written == 1
    assert first_summary.last_build_source_prow_row_id_seen == 10
    assert first_summary.last_ticket_updated_at == "2026-04-14 11:00:00"
    with sqlite_engine.begin() as connection:
        assert connection.execute(
            text("SELECT repo, pr_number FROM ci_l1_pr_events")
        ).all() == [("pingcap/tiflash", 101)]

    # Another repository already has ticket 101. Wait for this repository's
    # pull request without issuing an empty batch on every run.
    waiting = run_sync_pr_events(sqlite_engine, _settings())
    assert waiting.candidate_prs == waiting.batches_processed == 0
    assert waiting.last_build_source_prow_row_id_seen == 10
    assert waiting.last_ticket_updated_at == first_summary.last_ticket_updated_at

    _insert_ticket(
        sqlite_engine,
        updated_at=ticket_updated_at,
        timeline=[
            {
                "event": "commented",
                "id": 55,
                "body": "/retest",
                "created_at": "2026-04-13T09:05:00Z",
            },
        ],
        branches={"base": {"ref": "release-8.5"}},
    )

    second_summary = run_sync_pr_events(sqlite_engine, _settings(batch_size=1))
    repeat_summary = run_sync_pr_events(sqlite_engine, _settings())

    assert second_summary.candidate_prs == 1
    assert second_summary.ticket_rows_fetched == 1
    assert second_summary.events_written == 2
    assert second_summary.last_build_source_prow_row_id_seen == 10
    assert second_summary.last_ticket_updated_at == max(
        "2026-04-14 11:00:00", ticket_updated_at
    )
    assert repeat_summary.candidate_prs == 0
    assert repeat_summary.events_written == 0
    with sqlite_engine.begin() as connection:
        rows = connection.execute(
            text(
                """
                SELECT repo, pr_number, event_key, target_branch
                FROM ci_l1_pr_events
                ORDER BY repo, event_key
                """
            )
        ).all()
        state = get_job_state(connection, "ci-sync-pr-events")

    assert rows == [
        ("pingcap/tidb", 101, "pr_snapshot", "release-8.5"),
        ("pingcap/tidb", 101, "retest_comment:55", "release-8.5"),
        ("pingcap/tiflash", 101, "pr_snapshot", "master"),
    ]
    assert state is not None
    assert state.watermark == {
        "last_build_source_prow_row_id_seen": 10,
        "last_ticket_updated_at": max("2026-04-14 11:00:00", ticket_updated_at),
    }


def test_sync_pr_events_retries_until_snapshot_exists(sqlite_engine) -> None:
    _insert_build(sqlite_engine)
    _insert_ticket(sqlite_engine)
    run_sync_pr_events(sqlite_engine, _settings())
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE ci_l1_pr_events
                SET event_key = 'committed:old', event_type = 'committed'
                """
            )
        )

    summary = run_sync_pr_events(sqlite_engine, _settings())

    assert summary.candidate_prs == 1
    assert summary.events_written == 1
    with sqlite_engine.begin() as connection:
        assert connection.execute(
            text("SELECT event_key FROM ci_l1_pr_events ORDER BY event_key")
        ).scalars().all() == ["committed:old", "pr_snapshot"]


def test_extract_branch_metadata_and_timeline_helpers() -> None:
    branch_meta = _extract_branch_metadata(
        {
            "branches": {
                "base": {"ref": "master"},
                "head": {"ref": "feature-z", "sha": "cafebabe"},
            }
        }
    )

    events = _parse_timeline(
        [
            {
                "event": "committed",
                "sha": "cafebabe",
                "author": {"login": "alice", "date": "2026-04-13T09:00:00Z"},
            },
            {
                "event": "commented",
                "id": 8,
                "body": "/retest-required",
                "created_at": "2026-04-13T09:05:00Z",
                "user": {"login": "bob"},
            },
        ],
        "pingcap/tidb",
        10,
        branch_meta,
    )

    assert branch_meta == {
        "target_branch": "master",
        "head_ref": "feature-z",
        "head_sha": "cafebabe",
    }
    assert [event["event_type"] for event in events] == ["committed", "retest_comment"]
    assert _hash_key("a", "b") == _hash_key("a", "b")
    assert _hash_key("a", "b") != _hash_key("a", "c")


def test_sync_pr_events_time_window_is_repeatable(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        source_prow_row_id=1,
        source_prow_job_id="prow-job-before",
        pr_number=99,
    )
    _insert_build(
        sqlite_engine,
        source_prow_row_id=2,
        source_prow_job_id="prow-job-window",
        pr_number=101,
    )
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE ci_l1_builds
                SET start_time = :start_time
                WHERE source_prow_job_id = :source_prow_job_id
                """
            ),
            [
                {
                    "source_prow_job_id": "prow-job-before",
                    "start_time": "2026-04-12 23:59:59",
                },
                {
                    "source_prow_job_id": "prow-job-window",
                    "start_time": "2026-04-13 10:00:00",
                },
            ],
        )
    _insert_ticket(
        sqlite_engine,
        repo="pingcap/tidb",
        number=101,
        timeline=[
            {
                "event": "committed",
                "sha": "deadbeef",
                "author": {"name": "alice", "date": "2026-04-13T09:00:00Z"},
            },
            {
                "event": "commented",
                "id": 55,
                "body": "/retest",
                "created_at": "2026-04-13T09:05:00Z",
                "user": {"login": "bob"},
            },
        ],
        branches={
            "base": {"ref": "release-8.5"},
            "head": {"ref": "feature-x", "sha": "deadbeef"},
        },
    )

    first_summary = run_sync_pr_events_for_time_window(
        sqlite_engine,
        _settings(),
        start_time_from=datetime(2026, 4, 13, 0, 0, 0),
        start_time_to=datetime(2026, 4, 14, 0, 0, 0),
    )
    second_summary = run_sync_pr_events_for_time_window(
        sqlite_engine,
        _settings(),
        start_time_from=datetime(2026, 4, 13, 0, 0, 0),
        start_time_to=datetime(2026, 4, 14, 0, 0, 0),
    )

    assert first_summary.candidate_prs == 1
    assert second_summary.candidate_prs == 1

    with sqlite_engine.begin() as connection:
        count = connection.execute(
            text("SELECT COUNT(*) FROM ci_l1_pr_events")
        ).scalar_one()
        state = get_job_state(connection, "ci-sync-pr-events")

    assert count == 3
    assert state is None


def test_new_builds_still_trigger_one_fetch_but_non_pull_tickets_do_not_trigger_backfill(sqlite_engine):
    _insert_build(sqlite_engine)
    _insert_build(sqlite_engine, source_prow_row_id=2, source_prow_job_id="second")
    _insert_ticket(sqlite_engine)
    with sqlite_engine.begin() as connection:
        connection.execute(text("UPDATE github_tickets SET type = 'issue'"))
    _insert_ticket(sqlite_engine, number=102)

    first = run_sync_pr_events(sqlite_engine, _settings(batch_size=1))
    assert first.candidate_prs == first.batches_processed == 1
    assert first.ticket_rows_fetched == first.events_written == 0
    assert first.last_build_source_prow_row_id_seen == 2

    waiting = run_sync_pr_events(sqlite_engine, _settings())
    assert waiting.candidate_prs == waiting.batches_processed == 0

    _insert_build(sqlite_engine, source_prow_row_id=3, source_prow_job_id="third")
    latest = run_sync_pr_events(sqlite_engine, _settings())
    assert latest.candidate_prs == latest.batches_processed == 1
    assert latest.last_build_source_prow_row_id_seen == 3


@pytest.mark.parametrize("fail_at", ["builds", "tracked", "progress", "ticket", "persistent", "write"])
def test_pr_sync_restarts_only_the_interrupted_read(sqlite_engine, fail_at):
    _insert_build(sqlite_engine)
    _insert_ticket(sqlite_engine)
    steps = {
        "builds": "SELECT b.repo_full_name",
        "tracked": "SELECT g.repo, g.number",
        "progress": "SELECT COALESCE(MAX(source_prow_row_id)",
        "ticket": "SELECT repo, number, created_at",
        "write": "INSERT INTO ci_l1_pr_events",
    }
    seen = {key: [] for key in steps}

    @event.listens_for(sqlite_engine, "before_execute")
    def disconnect(conn, clause, multiparams, params, options):
        sql = str(clause).lstrip()
        for key, prefix in steps.items():
            if not sql.startswith(prefix):
                continue
            seen[key].append(conn)
            if (key == fail_at and len(seen[key]) == 1) or (fail_at == "persistent" and key == "progress"):
                conn.invalidate()
                raise OperationalError(
                    sql, params, MySQLError(2013, "read timed out"), connection_invalidated=True,
                )

    if fail_at in {"persistent", "write"}:
        with pytest.raises(OperationalError):
            run_sync_pr_events(sqlite_engine, _settings())
        assert len(seen["builds"]) == (2 if fail_at == "persistent" else 1)
        assert len(seen["write"]) == (0 if fail_at == "persistent" else 1)
        with sqlite_engine.connect() as conn:
            state = get_job_state(conn, "ci-sync-pr-events")
            assert state.last_status == "failed"
            assert state.watermark["last_build_source_prow_row_id_seen"] == 0
            assert conn.scalar(text("SELECT count(*) FROM ci_l1_pr_events")) == 0
        return

    summary = run_sync_pr_events(sqlite_engine, _settings())
    assert summary.events_written == summary.batches_processed == len(seen["write"]) == 1
    assert len(seen[fail_at]) == 2
    assert seen[fail_at][0] is not seen[fail_at][1]
    assert len(seen["builds"]) == (1 if fail_at == "ticket" else 2)
    assert seen["builds"][-1] is seen["tracked"][-1] is seen["progress"][-1]
    assert seen["ticket"][-1] is seen["write"][0]
    with sqlite_engine.connect() as conn:
        state = get_job_state(conn, "ci-sync-pr-events")
        assert state.last_status == "succeeded"
        assert state.watermark["last_build_source_prow_row_id_seen"] == 1
