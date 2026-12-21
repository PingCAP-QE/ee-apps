from __future__ import annotations

from datetime import datetime

import pytest
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from ci_dashboard.common.config import DatabaseSettings, JobSettings, Settings
from ci_dashboard.jobs import refresh_build_derived
from ci_dashboard.jobs.refresh_build_derived import (
    ImpactedBuildSelection,
    _build_success_watermark,
    _execute_statement_in_batches,
    _fetch_group_builds_for_groups,
    _load_watermark,
    _resolve_refresh_group_chunk_size,
    run_refresh_flaky_signals_for_time_window,
    run_refresh_build_derived,
    run_refresh_build_derived_for_time_window,
)
from ci_dashboard.jobs.state_store import get_job_state, mark_job_succeeded


def _settings(*, batch_size: int = 100, refresh_build_limit: int = 5000) -> Settings:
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
        jobs=JobSettings(
            batch_size=batch_size,
            refresh_build_limit=refresh_build_limit,
        ),
        log_level="INFO",
    )


def _insert_build(
    sqlite_engine,
    *,
    source_prow_job_id: str,
    repo_full_name: str = "pingcap/tidb",
    pr_number: int = 101,
    job_name: str = "unit-test",
    state: str = "failure",
    head_sha: str = "sha-1",
    normalized_build_url: str | None = None,
    start_time: str = "2026-04-13 10:00:00",
    target_branch: str | None = None,
) -> int:
    org, repo = repo_full_name.split("/", 1)
    with sqlite_engine.begin() as connection:
        result = connection.execute(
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
                  :source_prow_row_id, :source_prow_job_id, 'prow', :job_name, 'presubmit', :state,
                  0, 1, :org, :repo, :repo_full_name, 'master', :pr_number, 1,
                  'unit-test', 'https://prow.tidb.net/jenkins/job/x/1/display/redirect',
                  :normalized_build_url, 'alice', 0, 'guid', '1', NULL, NULL, :start_time,
                  :start_time, 0, 0, 0, :head_sha, :target_branch, 'GCP', 0, 0, 0, NULL, NULL
                )
                """
            ),
            {
                "source_prow_row_id": int(source_prow_job_id.split("-")[-1]),
                "source_prow_job_id": source_prow_job_id,
                "job_name": job_name,
                "state": state,
                "org": org,
                "repo": repo,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "normalized_build_url": normalized_build_url or f"https://prow.tidb.net/jenkins/job/{source_prow_job_id}/",
                "head_sha": head_sha,
                "start_time": start_time,
                "target_branch": target_branch,
            },
        )
        return int(result.lastrowid)


def _insert_pr_snapshot(
    sqlite_engine,
    *,
    repo: str = "pingcap/tidb",
    pr_number: int = 101,
    target_branch: str = "release-8.5",
    updated_at: str = "2026-04-13 11:00:00",
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_pr_events (
                  repo, pr_number, event_key, event_time, event_type, actor_login, comment_id,
                  comment_body, retest_event, commit_sha, target_branch, head_ref, head_sha,
                  created_at, updated_at
                ) VALUES (
                  :repo, :pr_number, 'pr_snapshot', :updated_at, 'pr_snapshot', NULL, NULL,
                  NULL, 0, NULL, :target_branch, 'feature-x', 'sha-1', :updated_at, :updated_at
                )
                """
            ),
            {
                "repo": repo,
                "pr_number": pr_number,
                "target_branch": target_branch,
                "updated_at": updated_at,
            },
        )


def _insert_problem_case_run(
    sqlite_engine,
    *,
    repo: str = "pingcap/tidb",
    build_url: str,
    report_time: str,
    flaky: int = 1,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO problem_case_runs (
                  repo, branch, suite_name, case_name, flaky, timecost_ms, report_time, build_url, reason
                ) VALUES (
                  :repo, 'master', 'unit', 'case-a', :flaky, 10, :report_time, :build_url, 'flake'
                )
                """
            ),
            {
                "repo": repo,
                "flaky": flaky,
                "report_time": report_time,
                "build_url": build_url,
            },
        )


def _capture_refresh_slices(monkeypatch) -> list[list[int]]:
    selected_slices = []
    apply_refresh_phases = refresh_build_derived._apply_refresh_phases

    def record_refresh_phases(engine, impacted_build_ids, summary, **kwargs):
        selected_slices.append(list(impacted_build_ids))
        apply_refresh_phases(engine, impacted_build_ids, summary, **kwargs)

    monkeypatch.setattr(refresh_build_derived, "_apply_refresh_phases", record_refresh_phases)
    return selected_slices


def test_load_watermark_defaults(sqlite_engine) -> None:
    with sqlite_engine.begin() as connection:
        assert _load_watermark(connection) == {
            "last_processed_build_id": 0,
            "last_processed_pr_event_updated_at": None,
            "last_processed_case_report_time": None,
            "last_processed_case_run_derived_id": 0,
            "pending_refresh": False,
            "pending_after_build_id": None,
            "pending_target_build_id": None,
            "pending_target_pr_event_updated_at": None,
            "pending_target_case_report_time": None,
        }


def test_success_watermark_does_not_regress_completed_build_hwm_on_empty_selection() -> None:
    watermark = {
        "last_processed_build_id": 10,
        "last_processed_pr_event_updated_at": "2026-04-13 09:00:00",
        "last_processed_case_report_time": None,
        "pending_refresh": True,
        "pending_after_build_id": 2,
    }
    target_watermarks = {
        "last_processed_build_id": 5,
        "last_processed_pr_event_updated_at": "2026-04-13 10:00:00",
        "last_processed_case_report_time": "2026-04-13 10:05:00",
    }
    assert _build_success_watermark(
        watermark,
        target_watermarks,
        ImpactedBuildSelection(build_ids=[], has_more=False),
        case_run_derived_watermark=7,
    ) == {
        "last_processed_build_id": 10,
        "last_processed_pr_event_updated_at": "2026-04-13 10:00:00",
        "last_processed_case_report_time": "2026-04-13 10:05:00",
        "last_processed_case_run_derived_id": 7,
        "pending_refresh": False,
        "pending_after_build_id": None,
        "pending_target_build_id": None,
        "pending_target_pr_event_updated_at": None,
        "pending_target_case_report_time": None,
    }


def test_execute_statement_in_batches_splits_large_payload() -> None:
    class FakeConnection:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, int]]] = []

        def execute(self, statement, payload) -> None:
            self.calls.append(list(payload))

    connection = FakeConnection()
    statement = text("UPDATE ci_l1_builds SET is_flaky = :is_flaky WHERE id = :id")
    payload = [{"id": index, "is_flaky": 0} for index in range(5)]

    _execute_statement_in_batches(connection, statement, payload, batch_size=2)

    assert [len(call) for call in connection.calls] == [2, 2, 1]


def test_refresh_group_chunk_size_caps_flaky_group_transactions() -> None:
    assert _resolve_refresh_group_chunk_size(_settings(batch_size=200)) == 25
    assert _resolve_refresh_group_chunk_size(_settings(batch_size=20)) == 20


def test_fetch_group_builds_for_groups_batches_and_buckets_rows(sqlite_engine) -> None:
    first_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-100",
        pr_number=101,
        job_name="unit-test",
        head_sha="sha-100",
        start_time="2026-04-13 10:00:00",
    )
    second_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-101",
        pr_number=101,
        job_name="unit-test",
        head_sha="sha-101",
        start_time="2026-04-13 10:05:00",
    )
    third_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-102",
        pr_number=102,
        job_name="integration-test",
        head_sha="sha-102",
        start_time="2026-04-13 11:00:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-103",
        pr_number=102,
        job_name="integration-test",
        head_sha="",
        start_time="2026-04-13 11:05:00",
    )

    with sqlite_engine.begin() as connection:
        builds_by_group = _fetch_group_builds_for_groups(
            connection,
            [
                {"repo_full_name": "pingcap/tidb", "pr_number": 101, "job_name": "unit-test"},
                {"repo_full_name": "pingcap/tidb", "pr_number": 102, "job_name": "integration-test"},
            ],
        )

    assert sorted(builds_by_group) == [
        ("pingcap/tidb", 101, "unit-test"),
        ("pingcap/tidb", 102, "integration-test"),
    ]
    assert [int(row["id"]) for row in builds_by_group[("pingcap/tidb", 101, "unit-test")]] == [
        first_id,
        second_id,
    ]
    assert [
        int(row["id"]) for row in builds_by_group[("pingcap/tidb", 102, "integration-test")]
    ] == [third_id]


@pytest.mark.parametrize("host", ["https://prow.tidb.net", "https://prow.pingcap.net"])
def test_refresh_build_derived_enriches_problem_case_run_derived_columns(sqlite_engine, host) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO problem_case_runs (
                  repo, branch, suite_name, case_name, flaky, timecost_ms, report_time, build_url, reason
                ) VALUES (
                  'pingcap/tidb', 'master', 'unit', 'case-a', 1, 10, '2026-04-13 10:15:00',
                  :build_url,
                  'flake'
                )
                """
            ),
            {"build_url": host + "/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/123/display/redirect"},
        )
        connection.execute(
            text(
                """
                UPDATE problem_case_runs
                SET normalized_build_key = 'https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/123/',
                    cloud_phase = 'IDC'
                WHERE case_name = 'case-a'
                """
            )
        )

    summary = run_refresh_build_derived(sqlite_engine, _settings(batch_size=5))

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT normalized_build_key, cloud_phase
                FROM problem_case_runs
                WHERE case_name = 'case-a'
                """
            )
        ).mappings().one()
        state = get_job_state(connection, "ci-refresh-build-derived")

    assert summary.impacted_builds == 0
    assert row["normalized_build_key"] == "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/123/"
    assert row["cloud_phase"] == "GCP"
    assert state is not None
    assert int(state.watermark["last_processed_case_run_derived_id"]) > 0


def test_refresh_build_derived_end_to_end(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-1",
        head_sha="sha-1",
        state="failure",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-1/",
        start_time="2026-04-13 10:00:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-2",
        head_sha="sha-1",
        state="failure",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-2/",
        start_time="2026-04-13 10:05:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-3",
        head_sha="sha-1",
        state="success",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-3/",
        start_time="2026-04-13 10:10:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-4",
        pr_number=102,
        head_sha="sha-retry-1",
        state="failure",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-4/",
        start_time="2026-04-13 11:00:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-5",
        pr_number=102,
        head_sha="sha-retry-1",
        state="failure",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-5/",
        start_time="2026-04-13 11:05:00",
    )
    next_sha = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-6",
        pr_number=102,
        head_sha="sha-retry-2",
        state="failure",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-6/",
        start_time="2026-04-13 11:10:00",
    )

    _insert_pr_snapshot(sqlite_engine, pr_number=101, target_branch="release-8.5")
    _insert_pr_snapshot(sqlite_engine, pr_number=102, target_branch="release-8.6")
    _insert_problem_case_run(
        sqlite_engine,
        build_url="https://prow.tidb.net/jenkins/job/prow-job-1/display/redirect",
        report_time="2026-04-13 10:15:00",
    )

    summary = run_refresh_build_derived(sqlite_engine, _settings(batch_size=2))

    assert summary.impacted_builds == 6
    assert summary.groups_recomputed == 2
    assert summary.branch_rows_updated == 6
    assert summary.flaky_rows_updated == 6
    assert summary.case_match_rows_updated == 1
    assert summary.failure_category_rows_updated == 6

    with sqlite_engine.begin() as connection:
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT id, pr_number, target_branch, is_flaky, is_retry_loop, has_flaky_case_match, failure_category
                    FROM ci_l1_builds
                    ORDER BY id
                    """
                )
            ).mappings()
        )
        state = get_job_state(connection, "ci-refresh-build-derived")

    assert rows[0]["target_branch"] == "release-8.5"
    assert rows[1]["target_branch"] == "release-8.5"
    assert rows[0]["is_flaky"] == 1
    assert rows[1]["is_flaky"] == 1
    assert rows[2]["is_flaky"] == 0
    assert rows[0]["has_flaky_case_match"] == 1
    assert rows[0]["failure_category"] == "FLAKY_TEST"
    assert rows[1]["failure_category"] == "FLAKY_TEST"
    assert rows[2]["failure_category"] is None
    assert rows[3]["is_retry_loop"] == 0
    assert rows[4]["is_retry_loop"] == 1
    assert rows[4]["failure_category"] == "FLAKY_TEST"
    assert rows[5]["is_retry_loop"] == 0
    assert state is not None
    assert state.last_status == "succeeded"
    assert state.watermark["last_processed_build_id"] == next_sha


def test_refresh_build_derived_slices_large_backlog_and_freezes_selection_window(sqlite_engine) -> None:
    first_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-200",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-200/",
        start_time="2026-04-13 09:00:00",
    )
    second_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-201",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-201/",
        start_time="2026-04-13 09:05:00",
    )
    third_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-202",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-202/",
        start_time="2026-04-13 09:10:00",
    )
    _insert_pr_snapshot(
        sqlite_engine,
        pr_number=101,
        target_branch="master",
        updated_at="2026-04-13 09:30:00",
    )

    settings = _settings(batch_size=10, refresh_build_limit=2)

    first_summary = run_refresh_build_derived(sqlite_engine, settings)
    assert first_summary.impacted_builds == 2

    fourth_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-203",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-203/",
        start_time="2026-04-13 09:15:00",
    )

    second_summary = run_refresh_build_derived(sqlite_engine, settings)
    assert second_summary.impacted_builds == 1

    with sqlite_engine.begin() as connection:
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT id, target_branch
                    FROM ci_l1_builds
                    WHERE id IN (:first_id, :second_id, :third_id, :fourth_id)
                    ORDER BY id
                    """
                ),
                {
                    "first_id": first_id,
                    "second_id": second_id,
                    "third_id": third_id,
                    "fourth_id": fourth_id,
                },
            ).mappings()
        )
        state_after_second_run = get_job_state(connection, "ci-refresh-build-derived")

    assert [row["target_branch"] for row in rows[:3]] == ["master", "master", "master"]
    assert rows[3]["target_branch"] is None
    assert state_after_second_run is not None
    assert state_after_second_run.watermark["pending_refresh"] is False
    assert state_after_second_run.watermark["last_processed_build_id"] == third_id

    third_summary = run_refresh_build_derived(sqlite_engine, settings)
    assert third_summary.impacted_builds == 1

    with sqlite_engine.begin() as connection:
        final_row = connection.execute(
            text(
                """
                SELECT target_branch
                FROM ci_l1_builds
                WHERE id = :id
                """
            ),
            {"id": fourth_id},
        ).mappings().one()
        final_state = get_job_state(connection, "ci-refresh-build-derived")

    assert final_row["target_branch"] == "master"
    assert final_state is not None
    assert final_state.watermark["last_processed_build_id"] == fourth_id


@pytest.mark.parametrize("impact_source", ["pr", "case"])
@pytest.mark.parametrize("new_build_count", [0, 3])
def test_refresh_build_derived_historical_slices_do_not_rescan_completed_builds(
    sqlite_engine, monkeypatch, impact_source: str, new_build_count: int
) -> None:
    build_ids = [
        _insert_build(
            sqlite_engine,
            source_prow_job_id=f"prow-job-{index}",
            pr_number=101 if index <= 3 else 102,
        )
        for index in range(1, 11)
    ]
    run_refresh_build_derived(sqlite_engine, _settings())

    if impact_source == "pr":
        _insert_pr_snapshot(sqlite_engine, updated_at="2026-04-13 10:30:00")
    else:
        for index in range(1, 4):
            _insert_problem_case_run(
                sqlite_engine,
                build_url=f"https://prow.tidb.net/jenkins/job/prow-job-{index}/display/redirect",
                report_time="2026-04-13 10:30:00",
            )
    new_build_ids = [
        _insert_build(
            sqlite_engine,
            source_prow_job_id=f"prow-job-{index}",
            pr_number=102,
        )
        for index in range(11, 11 + new_build_count)
    ]

    selected_slices = _capture_refresh_slices(monkeypatch)
    completed_build_ids = [build_ids[-1]]
    first_pending_watermark = None
    for _ in range(10):
        summary = run_refresh_build_derived(sqlite_engine, _settings(refresh_build_limit=2))
        completed_build_ids.append(summary.last_processed_build_id)
        with sqlite_engine.begin() as connection:
            state = get_job_state(connection, "ci-refresh-build-derived")
        assert state is not None
        if len(completed_build_ids) == 2:
            first_pending_watermark = state.watermark
        if not state.watermark["pending_refresh"]:
            break
    else:
        pytest.fail("historical refresh did not finish")

    target_build_id = new_build_ids[-1] if new_build_ids else build_ids[-1]
    target_pr_time = "2026-04-13 10:30:00" if impact_source == "pr" else None
    target_case_time = "2026-04-13 10:30:00" if impact_source == "case" else None
    case_run_derived_id = 3 if impact_source == "case" else 0
    assert first_pending_watermark == {
        "last_processed_build_id": build_ids[-1],
        "last_processed_pr_event_updated_at": None,
        "last_processed_case_report_time": None,
        "last_processed_case_run_derived_id": case_run_derived_id,
        "pending_refresh": True,
        "pending_after_build_id": build_ids[1],
        "pending_target_build_id": target_build_id,
        "pending_target_pr_event_updated_at": target_pr_time,
        "pending_target_case_report_time": target_case_time,
    }
    assert state.watermark == {
        "last_processed_build_id": target_build_id,
        "last_processed_pr_event_updated_at": target_pr_time,
        "last_processed_case_report_time": target_case_time,
        "last_processed_case_run_derived_id": case_run_derived_id,
        "pending_refresh": False,
        "pending_after_build_id": None,
        "pending_target_build_id": None,
        "pending_target_pr_event_updated_at": None,
        "pending_target_case_report_time": None,
    }
    expected_ids = build_ids[:3] + new_build_ids
    assert selected_slices == [expected_ids[index:index + 2] for index in range(0, len(expected_ids), 2)]
    assert completed_build_ids == sorted(completed_build_ids)
    assert completed_build_ids[-1] == target_build_id
    assert run_refresh_build_derived(sqlite_engine, _settings(refresh_build_limit=2)).impacted_builds == 0


def test_refresh_build_derived_defers_arrivals_until_frozen_sweep_finishes(
    sqlite_engine, monkeypatch
) -> None:
    build_ids = [
        _insert_build(
            sqlite_engine,
            source_prow_job_id=f"prow-job-{index}",
            pr_number=101 if index <= 3 else 102,
        )
        for index in range(1, 11)
    ]
    run_refresh_build_derived(sqlite_engine, _settings())
    _insert_pr_snapshot(sqlite_engine, updated_at="2026-04-13 10:30:00")
    for index in range(1, 4):
        _insert_problem_case_run(
            sqlite_engine,
            build_url=f"https://prow.tidb.net/jenkins/job/prow-job-{index}/display/redirect",
            report_time="2026-04-13 10:35:00",
        )

    selected_slices = _capture_refresh_slices(monkeypatch)
    settings = _settings(refresh_build_limit=2)
    run_refresh_build_derived(sqlite_engine, settings)

    new_build_id = _insert_build(sqlite_engine, source_prow_job_id="prow-job-11", pr_number=102)
    _insert_pr_snapshot(sqlite_engine, pr_number=102, updated_at="2026-04-13 11:00:00")
    _insert_problem_case_run(
        sqlite_engine,
        build_url="https://prow.tidb.net/jenkins/job/prow-job-1/display/redirect",
        report_time="2026-04-13 11:05:00",
    )

    summary = run_refresh_build_derived(sqlite_engine, settings)
    assert selected_slices == [build_ids[:2], build_ids[2:3]]
    assert summary.last_processed_build_id == build_ids[-1]
    assert summary.last_processed_pr_event_updated_at == "2026-04-13 10:30:00"
    assert summary.last_processed_case_report_time == "2026-04-13 10:35:00"
    with sqlite_engine.begin() as connection:
        state = get_job_state(connection, "ci-refresh-build-derived")
    assert state is not None
    assert state.watermark["pending_refresh"] is False

    summary = run_refresh_build_derived(sqlite_engine, _settings())
    assert selected_slices[-1] == [build_ids[0], *build_ids[3:], new_build_id]
    assert summary.last_processed_build_id == new_build_id
    assert summary.last_processed_pr_event_updated_at == "2026-04-13 11:00:00"
    assert summary.last_processed_case_report_time == "2026-04-13 11:05:00"
    assert run_refresh_build_derived(sqlite_engine, settings).impacted_builds == 0


def test_refresh_build_derived_finishes_legacy_pending_sweep_without_skipping_builds(
    sqlite_engine, monkeypatch
) -> None:
    build_ids = [
        _insert_build(
            sqlite_engine,
            source_prow_job_id=f"prow-job-{index}",
            pr_number=101 if index <= 3 else 102,
        )
        for index in range(1, 11)
    ]
    _insert_pr_snapshot(sqlite_engine, updated_at="2026-04-13 10:30:00")
    with sqlite_engine.begin() as connection:
        mark_job_succeeded(connection, "ci-refresh-build-derived", {
            "last_processed_build_id": build_ids[1],
            "last_processed_pr_event_updated_at": None,
            "last_processed_case_report_time": None,
            "pending_refresh": True,
            "pending_target_build_id": build_ids[-1],
            "pending_target_pr_event_updated_at": "2026-04-13 10:30:00",
            "pending_target_case_report_time": None,
        })

    selected_slices = _capture_refresh_slices(monkeypatch)
    settings = _settings(refresh_build_limit=2)
    for _ in range(4):
        run_refresh_build_derived(sqlite_engine, settings)
    assert selected_slices == [build_ids[2:4], build_ids[4:6], build_ids[6:8], build_ids[8:10]]
    with sqlite_engine.begin() as connection:
        state = get_job_state(connection, "ci-refresh-build-derived")
    assert state is not None
    assert state.watermark == {
        "last_processed_build_id": build_ids[-1],
        "last_processed_pr_event_updated_at": "2026-04-13 10:30:00",
        "last_processed_case_report_time": None,
        "last_processed_case_run_derived_id": 0,
        "pending_refresh": False,
        "pending_after_build_id": None,
        "pending_target_build_id": None,
        "pending_target_pr_event_updated_at": None,
        "pending_target_case_report_time": None,
    }
    assert run_refresh_build_derived(sqlite_engine, settings).impacted_builds == 0


def test_refresh_build_derived_updates_stale_target_branch(sqlite_engine) -> None:
    build_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-250",
        start_time="2026-04-13 09:00:00",
        target_branch="release-7.5",
    )
    _insert_pr_snapshot(
        sqlite_engine,
        pr_number=101,
        target_branch="master",
        updated_at="2026-04-13 09:30:00",
    )

    summary = run_refresh_build_derived(sqlite_engine, _settings(batch_size=10))

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT target_branch
                FROM ci_l1_builds
                WHERE id = :id
                """
            ),
            {"id": build_id},
        ).mappings().one()

    assert summary.branch_rows_updated == 1
    assert row["target_branch"] == "master"


def test_refresh_build_derived_clears_pending_refresh_when_slice_is_empty(sqlite_engine) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_job_state (
                  job_name, watermark_json, last_status
                ) VALUES (
                  :job_name, :watermark_json, 'succeeded'
                )
                """
            ),
            {
                "job_name": "ci-refresh-build-derived",
                "watermark_json": """
                {
                  "last_processed_build_id": 2,
                  "last_processed_pr_event_updated_at": "2026-04-13 09:00:00",
                  "last_processed_case_report_time": "2026-04-13 09:05:00",
                  "pending_refresh": true,
                  "pending_target_build_id": 5,
                  "pending_target_pr_event_updated_at": "2026-04-13 10:00:00",
                  "pending_target_case_report_time": "2026-04-13 10:05:00"
                }
                """,
            },
        )

    summary = run_refresh_build_derived(sqlite_engine, _settings(refresh_build_limit=2))

    assert summary.impacted_builds == 0
    assert summary.last_processed_build_id == 5
    assert summary.last_processed_pr_event_updated_at == "2026-04-13 10:00:00"
    assert summary.last_processed_case_report_time == "2026-04-13 10:05:00"

    with sqlite_engine.begin() as connection:
        state = get_job_state(connection, "ci-refresh-build-derived")

    assert state is not None
    assert state.last_status == "succeeded"
    assert state.watermark["pending_refresh"] is False
    assert state.watermark["last_processed_build_id"] == 5
    assert state.watermark["last_processed_pr_event_updated_at"] == "2026-04-13 10:00:00"
    assert state.watermark["last_processed_case_report_time"] == "2026-04-13 10:05:00"


def test_refresh_build_derived_rejects_corrupted_watermark(sqlite_engine) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_job_state (
                  job_name, watermark_json, last_status
                ) VALUES (
                  :job_name, :watermark_json, 'succeeded'
                )
                """
            ),
            {
                "job_name": "ci-refresh-build-derived",
                "watermark_json": '{"last_processed_build_id": "oops"}',
            },
        )

    with pytest.raises(
        ValueError,
        match=r"Invalid ci-refresh-build-derived watermark",
    ):
        run_refresh_build_derived(sqlite_engine, _settings())


def test_refresh_build_derived_picks_up_new_case_rows_incrementally(sqlite_engine) -> None:
    build_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-20",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-20/",
        start_time="2026-04-13 13:00:00",
    )
    _insert_pr_snapshot(sqlite_engine, pr_number=101, target_branch="master", updated_at="2026-04-13 13:30:00")

    first_summary = run_refresh_build_derived(sqlite_engine, _settings())
    assert first_summary.case_match_rows_updated == 0

    _insert_problem_case_run(
        sqlite_engine,
        build_url="https://prow.tidb.net/jenkins/job/prow-job-20/display/redirect",
        report_time="2026-04-13 13:20:00",
    )

    second_summary = run_refresh_build_derived(sqlite_engine, _settings())
    assert second_summary.impacted_builds == 1
    assert second_summary.case_match_rows_updated == 1

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT has_flaky_case_match
                FROM ci_l1_builds
                WHERE id = :id
                """
            ),
            {"id": build_id},
        ).fetchone()

    assert row is not None
    assert row[0] == 1


def test_refresh_build_derived_time_window_is_repeatable(sqlite_engine) -> None:
    in_window_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-30",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-30/",
        start_time="2026-04-13 10:00:00",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-31",
        pr_number=202,
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-31/",
        start_time="2026-04-12 23:59:59",
    )
    _insert_pr_snapshot(sqlite_engine, pr_number=101, target_branch="master", updated_at="2026-04-13 11:00:00")
    _insert_problem_case_run(
        sqlite_engine,
        build_url="https://prow.tidb.net/jenkins/job/prow-job-30/display/redirect",
        report_time="2026-04-13 10:15:00",
    )

    first_summary = run_refresh_build_derived_for_time_window(
        sqlite_engine,
        _settings(),
        start_time_from=datetime(2026, 4, 13, 0, 0, 0),
        start_time_to=datetime(2026, 4, 14, 0, 0, 0),
    )
    second_summary = run_refresh_build_derived_for_time_window(
        sqlite_engine,
        _settings(),
        start_time_from=datetime(2026, 4, 13, 0, 0, 0),
        start_time_to=datetime(2026, 4, 14, 0, 0, 0),
    )

    assert first_summary.impacted_builds == 1
    assert second_summary.impacted_builds == 1

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT target_branch, has_flaky_case_match, failure_category
                FROM ci_l1_builds
                WHERE id = :id
                """
            ),
            {"id": in_window_id},
        ).mappings().one()
        state = get_job_state(connection, "ci-refresh-build-derived")

    assert row["target_branch"] == "master"
    assert row["has_flaky_case_match"] == 1
    assert row["failure_category"] is None
    assert state is None


def test_refresh_flaky_signals_time_window_skips_branch_and_case_phases(sqlite_engine) -> None:
    first_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-40",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-40/",
        start_time="2026-04-13 10:00:00",
        state="failure",
    )
    second_id = _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-41",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-41/",
        start_time="2026-04-13 10:05:00",
        state="failure",
    )
    _insert_build(
        sqlite_engine,
        source_prow_job_id="prow-job-42",
        normalized_build_url="https://prow.tidb.net/jenkins/job/prow-job-42/",
        start_time="2026-04-13 10:10:00",
        state="success",
    )
    _insert_pr_snapshot(sqlite_engine, pr_number=101, target_branch="release-8.5")
    _insert_problem_case_run(
        sqlite_engine,
        build_url="https://prow.tidb.net/jenkins/job/prow-job-40/display/redirect",
        report_time="2026-04-13 10:15:00",
    )

    summary = run_refresh_flaky_signals_for_time_window(
        sqlite_engine,
        _settings(batch_size=50),
        start_time_from=datetime(2026, 4, 13, 0, 0, 0),
        start_time_to=datetime(2026, 4, 14, 0, 0, 0),
    )

    assert summary.impacted_builds == 3
    assert summary.groups_recomputed == 1
    assert summary.branch_rows_updated == 0
    assert summary.case_match_rows_updated == 0
    assert summary.failure_category_rows_updated == 3

    with sqlite_engine.begin() as connection:
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT id, target_branch, is_flaky, has_flaky_case_match, failure_category
                    FROM ci_l1_builds
                    WHERE id IN (:first_id, :second_id)
                    ORDER BY id
                    """
                ),
                {"first_id": first_id, "second_id": second_id},
            ).mappings()
        )

    assert rows[0]["target_branch"] is None
    assert rows[0]["is_flaky"] == 1
    assert rows[0]["has_flaky_case_match"] == 0
    assert rows[0]["failure_category"] == "FLAKY_TEST"
    assert rows[1]["target_branch"] is None
    assert rows[1]["is_flaky"] == 1


def test_impacted_group_read_recovers_only_interrupted_chunk(sqlite_engine):
    ids = [_insert_build(sqlite_engine, source_prow_job_id=f"test-{n}", pr_number=n) for n in (1, 2)]
    reads = []

    @event.listens_for(sqlite_engine, "before_execute")
    def disconnect(conn, clause, multiparams, params, options):
        if "SELECT DISTINCT repo_full_name, pr_number, job_name" in str(clause):
            reads.append(conn)
            if len(reads) == 2:
                conn.invalidate()
                raise OperationalError(
                    str(clause), params, MySQLError(2013, "disconnected"), connection_invalidated=True,
                )

    groups = refresh_build_derived._collect_impacted_groups(sqlite_engine, ids, chunk_size=1)
    assert [g["pr_number"] for g in groups] == [1, 2]
    assert len(reads) == 3
    assert reads[1] is not reads[2]


def test_derived_writes_group_equal_values_within_the_batch_limit(sqlite_engine):
    ids = [
        _insert_build(sqlite_engine, source_prow_job_id=f"job-{n}", state="success")
        for n in range(1, 8)
    ]
    outside = _insert_build(sqlite_engine, source_prow_job_id="job-8", pr_number=102)
    _insert_pr_snapshot(sqlite_engine, target_branch="test/with'quote")
    for n in (1, 7):
        _insert_problem_case_run(
            sqlite_engine,
            build_url=f"https://prow.tidb.net/jenkins/job/job-{n}/display/redirect",
            report_time="2026-04-13 10:15:00",
        )

    statements = []

    def count_updates(sql):
        if sql.lstrip().startswith("UPDATE ci_l1_builds"):
            statements.append(sql)

    with sqlite_engine.begin() as conn:
        conn.execute(text("UPDATE ci_l1_builds SET is_flaky=1, is_retry_loop=1, has_flaky_case_match=1"))
        raw = conn.connection.driver_connection
        raw.set_trace_callback(count_updates)
        try:
            branches = refresh_build_derived._phase_a_branch_enrichment(conn, ids, write_batch_size=3)
            flags = refresh_build_derived._phase_b_flaky_flags_for_groups(
                conn,
                [{"repo_full_name": "pingcap/tidb", "pr_number": 101, "job_name": "unit-test"}],
                write_batch_size=3,
            )
            matches = refresh_build_derived._phase_c_case_evidence(conn, ids, write_batch_size=3)
        finally:
            raw.set_trace_callback(None)
        rows = conn.execute(text("""
            SELECT id, target_branch, is_flaky, is_retry_loop, has_flaky_case_match
            FROM ci_l1_builds ORDER BY id
        """)).all()

    assert branches == flags["rows_updated"] == 7
    assert flags["updated_build_ids"] == ids
    assert matches == 2
    assert rows[:-1] == [(n, "test/with'quote", 0, 0, int(n in (ids[0], ids[-1]))) for n in ids]
    assert rows[-1] == (outside, None, 1, 1, 1)
    # Three bounded chunks each for branch, flags and reset, then one for matches.
    assert len(statements) == 3 * 3 + 1


def test_derived_batch_disconnect_rolls_back_without_replay(sqlite_engine):
    ids = [_insert_build(sqlite_engine, source_prow_job_id=f"job-{n}") for n in range(1, 5)]
    _insert_pr_snapshot(sqlite_engine)
    writes = []

    @event.listens_for(sqlite_engine, "before_execute")
    def fail_second_update(conn, clause, multiparams, params, options):
        if str(clause).lstrip().startswith("UPDATE ci_l1_builds"):
            writes.append(conn)
            if len(writes) == 2:
                conn.invalidate()
                raise OperationalError(
                    str(clause), params, MySQLError(2013, "disconnected"), connection_invalidated=True,
                )

    with pytest.raises(OperationalError), sqlite_engine.begin() as conn:
        refresh_build_derived._phase_a_branch_enrichment(conn, ids, write_batch_size=2)

    assert len(writes) == 2
    with sqlite_engine.connect() as conn:
        assert conn.scalar(text("SELECT count(target_branch) FROM ci_l1_builds")) == 0
