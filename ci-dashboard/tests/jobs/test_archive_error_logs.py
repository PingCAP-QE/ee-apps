from __future__ import annotations

from dataclasses import replace

import httpx
import pytest
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from ci_dashboard.common.config import (
    ArchiveSettings,
    DatabaseSettings,
    JenkinsSettings,
    JobSettings,
    Settings,
)
from ci_dashboard.jobs.archive_error_logs import (
    build_archive_object_ref,
    parse_archive_timestamp,
    redact_console_log,
    run_archive_error_logs,
)
from ci_dashboard.jobs.jenkins_client import JenkinsClient


def _settings() -> Settings:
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
        jobs=JobSettings(batch_size=10),
        jenkins=JenkinsSettings(http_timeout_seconds=5),
        archive=ArchiveSettings(
            build_limit=20,
            log_tail_bytes=1024,
            gcs_bucket="ci-dashboard-test",
            gcs_prefix="",
        ),
        log_level="INFO",
    )


class _FakeFetcher:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[str, int]] = []

    def fetch_console_tail(self, build_url: str, *, max_bytes: int) -> str:
        self.calls.append((build_url, max_bytes))
        return self.text


class _FakeFetcherWithFailedNodes(_FakeFetcher):
    def __init__(self, text: str, failed_node_text: str) -> None:
        super().__init__(text)
        self.failed_node_text = failed_node_text
        self.failed_node_calls: list[str] = []

    def fetch_failed_node_logs(self, build_url: str) -> str:
        self.failed_node_calls.append(build_url)
        return self.failed_node_text


class _FakeFetcherWithSignalExcerpts(_FakeFetcher):
    def __init__(self, text: str, signal_text: str) -> None:
        super().__init__(text)
        self.signal_text = signal_text
        self.signal_calls: list[str] = []

    def fetch_console_signal_excerpts(self, build_url: str) -> str:
        self.signal_calls.append(build_url)
        return self.signal_text


class _FakeUploader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def upload_text(self, *, bucket: str, object_name: str, text: str, content_type: str = "text/plain; charset=utf-8") -> str:
        del content_type
        self.calls.append((bucket, object_name, text))
        return f"gcs://{bucket}/{object_name}"


def _insert_build(
    sqlite_engine,
    *,
    build_id: int,
    state: str = "failure",
    build_system: str = "JENKINS",
    log_gcs_uri: str | None = None,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO ci_l1_builds (
                  id, source_prow_row_id, source_prow_job_id, namespace, job_name, job_type, state,
                  optional, report, org, repo, repo_full_name, base_ref, pr_number, is_pr_build,
                  context, url, normalized_build_url, author, start_time, completion_time,
                  total_seconds, target_branch, cloud_phase, build_system, log_gcs_uri
                ) VALUES (
                  :id, NULL, NULL, NULL, 'ghpr_unit_test', NULL, :state,
                  0, 1, 'pingcap', 'tidb', 'pingcap/tidb', 'master', :pr_number, 1,
                  'unit',
                  :url,
                  :normalized_build_url,
                  'alice', '2026-04-24 10:00:00', '2026-04-24 10:20:00',
                  1200, 'master', 'GCP', :build_system, :log_gcs_uri
                )
                """
            ),
            {
                "id": build_id,
                "state": state,
                "pr_number": build_id,
                "url": f"https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/{build_id}/display/redirect",
                "normalized_build_url": (
                    f"https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/{build_id}/"
                ),
                "build_system": build_system,
                "log_gcs_uri": log_gcs_uri,
            },
        )


def test_redact_console_log_masks_common_secrets() -> None:
    raw = (
        "token=abc123\n"
        "Bearer ghp_123456\n"
        "contact alice@example.com\n"
        "hit 10.8.9.10\n"
        "workspace /home/alice/project\n"
        "url https://x.test/path?token=s3cr3t\n"
    )

    redacted = redact_console_log(raw)

    assert "abc123" not in redacted
    assert "ghp_123456" not in redacted
    assert "alice@example.com" not in redacted
    assert "10.8.9.10" not in redacted
    assert "/home/alice/" not in redacted
    assert "token=s3cr3t" not in redacted
    assert "[REDACTED]" in redacted
    assert "[EMAIL]" in redacted
    assert "[INTERNAL_IP]" in redacted
    assert "/home/[USER]/" in redacted


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("https://ci:fake!url!password@localhost/repo", "fake!url!password"),
        ("postgresql://ci:fake-db-password@localhost/database", "fake-db-password"),
        ("Authorization: Basic ZmFrZS1jcmVkZW50aWFs", "ZmFrZS1jcmVkZW50aWFs"),
        ("literal ghp_" + "a" * 36, "ghp_" + "a" * 36),
        ("literal github_pat_" + "b" * 82, "github_pat_" + "b" * 82),
        ("literal ghs_" + "c" * 36, "ghs_" + "c" * 36),
        ("literal AKIA" + "D" * 16, "AKIA" + "D" * 16),
        ("literal ASIA" + "E" * 16, "ASIA" + "E" * 16),
        ("literal eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.fake_signature-", "fake_signature-"),
        ("--password fake-flag-password", "fake-flag-password"),
        ("--access-token 'fake flag token'", "fake flag token"),
        ("-u ci:fake-basic-password", "fake-basic-password"),
        ("+ curl -uabc123def: https://api.github.com/repos/pingcap/tidb/pulls", "abc123def"),
        ("curl -uci:fake-attached-basic-password https://example.com", "fake-attached-basic-password"),
        ("docker login -p fake-docker-password -u ci registry.example.com", "fake-docker-password"),
        ("docker login -pfake-attached-docker-password registry.example.com", "fake-attached-docker-password"),
        ("--user=ci:fake-long-user-password", "fake-long-user-password"),
        ('{"password": "fake json password"}', "fake json password"),
        ("password='fake quoted password'", "fake quoted password"),
        ('password="fake \\"quote\\" escaped-password"', "escaped-password"),
        ('password="fake unterminated password', "unterminated password"),
        ('password="fake unterminated CRLF secret\r\n', "CRLF secret"),
        ('{"password":\n "fake next-line password"}', "fake next-line password"),
        ('{"password":\r\n "fake CRLF password"}', "fake CRLF password"),
        ('{"password":\n\n "fake blank-line password"}', "fake blank-line password"),
        ("AWS_SECRET_ACCESS_KEY=fake-aws-secret", "fake-aws-secret"),
        ("aws configure set aws_secret_access_key fake-aws-secret", "fake-aws-secret"),
        ("token fake-space-separated-token", "fake-space-separated-token"),
        ("token\t'fake tab-separated token'", "fake tab-separated token"),
        ("password=fake unquoted password", "unquoted password"),
        ('password=[REDACTED] leaked legacy suffix"', "leaked legacy suffix"),
    ],
)
def test_archive_upload_redacts_credential_formats(sqlite_engine, raw: str, secret: str) -> None:
    _insert_build(sqlite_engine, build_id=101)
    diagnostic = "FAIL: TestExample; Container [golang] terminated [OOMKilled]"
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        fetcher=_FakeFetcher(f"{raw}\n{diagnostic}\n"),
        uploader=uploader,
    )

    assert summary.builds_archived == 1
    archived = uploader.calls[0][2]
    assert secret not in archived
    assert "[REDACTED]" in archived
    assert diagnostic in archived
    assert redact_console_log(archived) == archived


@pytest.mark.parametrize("raw", ["token:\n", "token:\r\n", "token:\n\n", '{"password":\n'])
def test_archive_upload_preserves_diagnostics_after_empty_secret(sqlite_engine, raw: str) -> None:
    _insert_build(sqlite_engine, build_id=101)
    diagnostic = "FAIL: TestExample: assertion failed"
    log_text = f"{raw}{diagnostic}\n"
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine, _settings(), fetcher=_FakeFetcher(log_text), uploader=uploader,
    )

    assert summary.builds_archived == 1
    assert uploader.calls[0][2] == log_text
    assert redact_console_log(log_text) == log_text


@pytest.mark.parametrize(
    "kind",
    ["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "OPENSSH PRIVATE KEY", "ENCRYPTED PRIVATE KEY"],
)
@pytest.mark.parametrize("truncation", ["none", "head", "tail"])
def test_archive_upload_redacts_private_keys(sqlite_engine, kind: str, truncation: str) -> None:
    _insert_build(sqlite_engine, build_id=101)
    diagnostic = "FAIL: TestExample"
    body = "FAKE_PRIVATE_KEY_BODY\nSECOND_FAKE_KEY_LINE"
    begin, end = f"-----BEGIN {kind}-----", f"-----END {kind}-----"
    if truncation == "head":
        raw = f"{body}\n{end}\n{diagnostic}\n"
    elif truncation == "tail":
        raw = f"{diagnostic}\n{begin}\n{body}"
    else:
        raw = f"{diagnostic}\n{begin}\n{body}\n{end}\n"
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine, _settings(), fetcher=_FakeFetcher(raw), uploader=uploader,
    )

    assert summary.builds_archived == 1
    archived = uploader.calls[0][2]
    assert "FAKE_PRIVATE_KEY_BODY" not in archived
    assert "SECOND_FAKE_KEY_LINE" not in archived
    assert "[REDACTED]" in archived
    assert diagnostic in archived
    assert redact_console_log(archived) == archived


def test_parse_archive_timestamp_supports_space_before_timezone_offset() -> None:
    parsed = parse_archive_timestamp("2026-04-24 10:00:00 +00:00")

    assert parsed is not None
    assert parsed.isoformat() == "2026-04-24T10:00:00+00:00"


def test_run_archive_error_logs_archives_failed_jenkins_build(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=101)
    _insert_build(sqlite_engine, build_id=102, state="success")
    fetcher = _FakeFetcher("token=abc123\nfailure line\n")
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_scanned == 1
    assert summary.builds_archived == 1
    assert summary.builds_failed == 0
    assert fetcher.calls == [
        ("https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/101/", 1024)
    ]
    assert uploader.calls[0][0] == "ci-dashboard-test"
    assert uploader.calls[0][1] == "2604/101.log"
    assert "abc123" not in uploader.calls[0][2]

    with sqlite_engine.begin() as connection:
        row = connection.execute(
            text("SELECT log_gcs_uri FROM ci_l1_builds WHERE id = 101")
        ).mappings().one()

    assert row["log_gcs_uri"] == "gcs://ci-dashboard-test/2604/101.log"


@pytest.mark.parametrize("job,number", [("ghpr_build", 1201), ("ghpr_unit_test", 1193)])
def test_run_archive_error_logs_uses_tencent_controller_with_gcp_internal_base(
    sqlite_engine, job: str, number: int,
) -> None:
    _insert_build(sqlite_engine, build_id=number)
    build_url = f"https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/{job}/{number}/"
    with sqlite_engine.begin() as connection:
        connection.execute(
            text("UPDATE ci_l1_builds SET normalized_build_url = :url, job_name = :job, cloud_phase = 'TENCENT' WHERE id = :id"),
            {"url": build_url, "job": f"pingcap/tidb/{job}", "id": number},
        )

    settings = _settings()
    settings = replace(
        settings,
        jenkins=replace(settings.jenkins, internal_base_url="http://jenkins.jenkins.svc.cluster.local"),
    )
    seen_urls: list[httpx.URL] = []
    console = "token=secret\nContainer [golang] terminated [OOMKilled]\n"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(request.url)
        if request.url.host != "do.pingcap.net":
            return httpx.Response(404)
        if request.url.path.endswith("/logText/progressiveText"):
            start = int(request.url.params["start"])
            return httpx.Response(
                200,
                text=console[start:],
                headers={"X-Text-Size": str(len(console)), "X-More-Data": "false"},
            )
        if request.url.path.endswith("/wfapi/describe"):
            return httpx.Response(200, json={"stages": []})
        return httpx.Response(404)

    uploader = _FakeUploader()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        summary = run_archive_error_logs(
            sqlite_engine, settings, build_id=number,
            fetcher=JenkinsClient(settings.jenkins, client=http_client), uploader=uploader,
        )

    assert summary.builds_archived == 1
    assert summary.builds_failed == 0
    assert len(seen_urls) == 3  # Progressive probe, tail, and failed-stage discovery.
    assert all(url.host == "do.pingcap.net" for url in seen_urls)
    assert all(url.path.startswith(f"/jenkins/job/pingcap/job/tidb/job/{job}/{number}/") for url in seen_urls)
    assert uploader.calls[0][2] == "token=[REDACTED]\nContainer [golang] terminated [OOMKilled]\n"
    with sqlite_engine.begin() as connection:
        assert connection.scalar(text("SELECT log_gcs_uri FROM ci_l1_builds WHERE id = :id"), {"id": number}) == (
            f"gcs://ci-dashboard-test/2604/{number}.log"
        )


def test_run_archive_error_logs_appends_failed_pipeline_node_logs(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=151)
    fetcher = _FakeFetcherWithFailedNodes(
        "root tail with Connection reset by peer\n",
        (
            "===== Jenkins failed pipeline node log =====\n"
            "parameter: run_real_tikv_tests.sh bazel_importintotest\n"
            '{"password": "failed node secret"}\n'
            "INFO: Build completed, 1 test FAILED, 5247 total actions\n"
        ),
    )
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        build_id=151,
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_archived == 1
    assert fetcher.failed_node_calls == [
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/151/"
    ]
    assert "Connection reset by peer" in uploader.calls[0][2]
    assert "Build completed, 1 test FAILED" in uploader.calls[0][2]
    assert "failed node secret" not in uploader.calls[0][2]


def test_run_archive_error_logs_appends_live_signal_excerpts_for_remoting_tail(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=161)
    fetcher = _FakeFetcherWithSignalExcerpts(
        "hudson.remoting.ChannelClosedException\nTimeout waiting for agent to come back\n",
        (
            "===== Jenkins console signal excerpts =====\n"
            "----- lines 101-103 -----\n"
            "--password 'signal excerpt secret'\n"
            "Container [golang] terminated [OOMKilled]\n"
        ),
    )
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        build_id=161,
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_archived == 1
    assert fetcher.signal_calls == [
        "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/161/"
    ]
    assert "Timeout waiting for agent to come back" in uploader.calls[0][2]
    assert "Container [golang] terminated [OOMKilled]" in uploader.calls[0][2]
    assert "signal excerpt secret" not in uploader.calls[0][2]


def test_run_archive_error_logs_skips_existing_archive_without_force(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        build_id=201,
        log_gcs_uri="gcs://ci-dashboard-test/2604/201.log",
    )
    fetcher = _FakeFetcher("failure line\n")
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_scanned == 0
    assert summary.builds_archived == 0
    assert fetcher.calls == []
    assert uploader.calls == []


def test_run_archive_error_logs_force_overwrites_existing_path(sqlite_engine) -> None:
    existing_uri = "gcs://ci-dashboard-test/custom/path/build-301.log"
    _insert_build(
        sqlite_engine,
        build_id=301,
        log_gcs_uri=existing_uri,
    )
    fetcher = _FakeFetcher("password=very-secret\n")
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        build_id=301,
        force=True,
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_scanned == 1
    assert summary.builds_archived == 1
    assert uploader.calls[0][0] == "ci-dashboard-test"
    assert uploader.calls[0][1] == "custom/path/build-301.log"


def test_run_archive_error_logs_force_works_after_url_column_drop(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        build_id=302,
        log_gcs_uri="gcs://ci-dashboard-test/custom/path/build-302.log",
    )
    with sqlite_engine.begin() as connection:
        connection.execute(text("ALTER TABLE ci_l1_builds DROP COLUMN url"))

    fetcher = _FakeFetcher("password=very-secret\n")
    uploader = _FakeUploader()

    summary = run_archive_error_logs(
        sqlite_engine,
        _settings(),
        build_id=302,
        force=True,
        fetcher=fetcher,
        uploader=uploader,
    )

    assert summary.builds_scanned == 1
    assert summary.builds_archived == 1
    assert fetcher.calls == [
        ("https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/302/", 1024)
    ]
    assert uploader.calls[0][1] == "custom/path/build-302.log"


def test_build_archive_object_ref_reuses_existing_uri_on_force(sqlite_engine) -> None:
    _insert_build(
        sqlite_engine,
        build_id=401,
        log_gcs_uri="gcs://ci-dashboard-test/custom/path/build-401.log",
    )

    with sqlite_engine.begin() as connection:
        build = connection.execute(text("SELECT id, log_gcs_uri FROM ci_l1_builds WHERE id = 401")).mappings().one()

    assert build_archive_object_ref(build, _settings(), force=True) == (
        "ci-dashboard-test",
        "custom/path/build-401.log",
    )


def test_build_archive_object_ref_supports_optional_prefix(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=501)

    with sqlite_engine.begin() as connection:
        build = connection.execute(
            text("SELECT id, start_time, completion_time, log_gcs_uri FROM ci_l1_builds WHERE id = 501")
        ).mappings().one()

    settings = _settings()
    settings = Settings(
        database=settings.database,
        jobs=settings.jobs,
        jenkins=settings.jenkins,
        archive=ArchiveSettings(
            build_limit=settings.archive.build_limit,
            log_tail_bytes=settings.archive.log_tail_bytes,
            gcs_bucket=settings.archive.gcs_bucket,
            gcs_prefix="ci-dashboard/jenkins",
        ),
        log_level=settings.log_level,
    )

    assert build_archive_object_ref(build, settings, force=False) == (
        "ci-dashboard-test",
        "ci-dashboard/jenkins/2604/501.log",
    )


@pytest.mark.parametrize("force", [False, True])
def test_scan_selects_readable_organizations_before_limit(sqlite_engine, force: bool) -> None:
    _insert_build(sqlite_engine, build_id=801)
    _insert_build(sqlite_engine, build_id=802)
    with sqlite_engine.begin() as connection:
        connection.execute(text("UPDATE ci_l1_builds SET org = 'restricted' WHERE id = 802"))

    settings = _settings()
    settings = replace(settings, archive=replace(settings.archive, scan_orgs=("pingcap", "tikv")))
    fetcher = _FakeFetcher("console")
    summary = run_archive_error_logs(
        sqlite_engine, settings, limit=1, force=force, fetcher=fetcher, uploader=_FakeUploader(),
    )
    assert summary.builds_archived == summary.builds_scanned == 1
    assert len(fetcher.calls) == 1
    assert fetcher.calls[0][0].endswith("/801/")

    # The scan filter must not prevent targeted backfills with suitable credentials.
    single = run_archive_error_logs(
        sqlite_engine, settings, build_id=802, fetcher=fetcher, uploader=_FakeUploader(),
    )
    assert single.builds_archived == 1
    assert fetcher.calls[-1][0].endswith("/802/")


@pytest.mark.parametrize("status,archived", [(500, True), (404, True), (403, False)])
def test_archive_retains_tail_if_optional_workflow_api_is_unavailable(
    sqlite_engine, caplog, status: int, archived: bool,
) -> None:
    _insert_build(sqlite_engine, build_id=901)
    uploader = _FakeUploader()
    console = "build failed\ntoken=fake-secret\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logText/progressiveText"):
            return httpx.Response(200, text=console, headers={"X-Text-Size": str(len(console))})
        assert request.url.path.endswith("/wfapi/describe")
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        summary = run_archive_error_logs(
            sqlite_engine, _settings(), fetcher=JenkinsClient(_settings().jenkins, client),
            uploader=uploader,
        )
    assert summary.builds_archived == int(archived)
    assert summary.builds_failed == int(not archived)
    if archived:
        assert "build failed" in uploader.calls[0][2]
        assert "fake-secret" not in uploader.calls[0][2]
        assert f"HTTP {status}" in caplog.text
    else:
        assert not uploader.calls


@pytest.mark.parametrize("force", [False, True])
def test_scan_uses_jenkins_folder_and_skips_unstarted_builds_before_limit(
    sqlite_engine, force: bool,
) -> None:
    # Public PR metadata may refer to a job in a different Jenkins folder.
    root = "https://do.pingcap.net/jenkins/job/"
    urls = {
        901: root + "tikv/job/pd/job/build/20/",
        902: root + "private/job/pingcap/job/build/2/",
        903: root + "pingcap-private/job/tidb/job/build/4/",
        904: root + "pingcap/job/tidb/job/build/0/",
        905: "https://prow.tidb.net/jenkins/job/tikv/job/pd/job/build/0",
    }
    for build_id, url in urls.items():
        _insert_build(sqlite_engine, build_id=build_id)
        with sqlite_engine.begin() as connection:
            connection.execute(
                text("UPDATE ci_l1_builds SET normalized_build_url = :url WHERE id = :id"),
                {"url": url, "id": build_id},
            )
    settings = _settings()
    settings = replace(settings, archive=replace(settings.archive, scan_orgs=("pingcap", "tikv")))
    fetcher = _FakeFetcher("console")
    summary = run_archive_error_logs(
        sqlite_engine, settings, limit=1, force=force, fetcher=fetcher, uploader=_FakeUploader(),
    )
    assert summary.builds_archived == summary.builds_scanned == 1
    assert fetcher.calls == [(urls[901], settings.archive.log_tail_bytes)]


def test_unscoped_scan_keeps_other_jenkins_folders(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=999)
    with sqlite_engine.begin() as connection:
        connection.execute(text(
            "UPDATE ci_l1_builds SET org='private', normalized_build_url="
            "'https://prow.tidb.net/jenkins/job/private/job/build/1/' WHERE id=999"
        ))
    summary = run_archive_error_logs(
        sqlite_engine, _settings(), fetcher=_FakeFetcher("console"), uploader=_FakeUploader(),
    )
    assert summary.builds_archived == 1


@pytest.mark.parametrize("force", [False, True])
def test_scan_respects_jenkins_retention_but_build_id_remains_available(
    sqlite_engine, force: bool,
) -> None:
    from ci_dashboard.common.config import load_settings

    settings = load_settings({
        "CI_DASHBOARD_DB_URL": "sqlite+pysqlite:///:memory:",
        "CI_DASHBOARD_GCS_BUCKET": "test-bucket",
        "CI_DASHBOARD_ARCHIVE_SCAN_ORGS": "pingcap,tikv",
        "CI_DASHBOARD_ARCHIVE_SCAN_LOOKBACK_DAYS": "30",
    })
    for build_id in (801, 802):
        _insert_build(sqlite_engine, build_id=build_id)
    with sqlite_engine.begin() as connection:
        connection.execute(text(
            "UPDATE ci_l1_builds SET start_time = datetime('now', '-31 days') WHERE id = 801"
        ))
        connection.execute(text(
            "UPDATE ci_l1_builds SET start_time = datetime('now', '-29 days') WHERE id = 802"
        ))
    fetcher = _FakeFetcher("console")
    summary = run_archive_error_logs(
        sqlite_engine, settings, force=force, fetcher=fetcher, uploader=_FakeUploader(),
    )
    assert summary.builds_scanned == summary.builds_archived == 1
    assert fetcher.calls[0][0].endswith("/802/")
    targeted = run_archive_error_logs(
        sqlite_engine, settings, build_id=801, fetcher=fetcher, uploader=_FakeUploader(),
    )
    assert targeted.builds_archived == 1
    assert fetcher.calls[-1][0].endswith("/801/")


def test_archive_reconnects_before_fetch_and_upload(sqlite_engine) -> None:
    _insert_build(sqlite_engine, build_id=101)
    fetcher = _FakeFetcher("build failed")
    uploader = _FakeUploader()
    connections = []

    @event.listens_for(sqlite_engine, "before_execute")
    def disconnect_once(conn, clause, multiparams, params, options):
        statement = str(clause)
        if statement.lstrip().startswith("SELECT"):
            connections.append(conn)
            if len(connections) == 1:
                conn.invalidate()
                raise OperationalError(
                    statement, params, MySQLError(2013, "lost connection"),
                    connection_invalidated=True,
                )

    summary = run_archive_error_logs(sqlite_engine, _settings(), fetcher=fetcher, uploader=uploader)
    assert len(connections) == 2
    assert connections[0] is not connections[1]
    assert summary.builds_archived == len(fetcher.calls) == len(uploader.calls) == 1
