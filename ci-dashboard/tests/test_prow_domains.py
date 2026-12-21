"""Prow's public domain changes must not change persisted build identity."""
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from ci_dashboard.api.queries import flaky, runtime
from ci_dashboard.api.queries.base import CommonFilters
from ci_dashboard.common.config import JenkinsSettings
from ci_dashboard.jobs import refresh_build_derived, sync_pods
from ci_dashboard.jobs.build_url_matcher import (
    build_job_url,
    classify_build_system,
    classify_cloud_phase,
    normalize_build_url,
    normalized_job_path_from_key,
)
from ci_dashboard.jobs.jenkins_client import JenkinsClient, build_api_url


OLD = "https://prow.tidb.net"
NEW = "https://prow.pingcap.net"
PATHS = ["/jenkins/job/unit/42/", "/view/gs/bucket/logs/job/42/"]


@pytest.mark.parametrize("path,system", list(zip(PATHS, ["JENKINS", "PROW_NATIVE"])))
@pytest.mark.parametrize("host", [OLD, NEW])
def test_gcp_aliases_keep_historical_identity_and_classification(sqlite_engine, path, system, host):
    url = host + path
    assert normalize_build_url(url) == OLD + path
    assert classify_cloud_phase(url) == "GCP"
    assert classify_build_system(url) == system
    with sqlite_engine.connect() as connection:
        assert connection.execute(text("SELECT normalize_build_url(:url)"), {"url": url}).scalar_one() == OLD + path
    assert normalized_job_path_from_key(url) == OLD + path.removesuffix("42/")


@pytest.mark.parametrize("host", [OLD, NEW])
def test_both_domains_use_gcp_internal_controller(host):
    assert build_api_url(host + PATHS[0], "timings/", internal_base_url="http://jenkins.jenkins.svc.cluster.local") == (
        "http://jenkins.jenkins.svc.cluster.local" + PATHS[0] + "timings/"
    )
    assert sync_pods._normalize_jenkins_runtime_url(host + PATHS[0]) == OLD + PATHS[0]
    assert sync_pods._normalize_jenkins_runtime_url(host + PATHS[0], cloud_phase="TENCENT") is None


@pytest.mark.parametrize("host", [OLD, NEW, "https://PROW.TIDB.NET"])
def test_real_jenkins_client_requests_new_public_domain(host):
    requests = []

    def handle(request):
        requests.append(str(request.url))
        return httpx.Response(200, text="timings")

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = JenkinsClient(JenkinsSettings(), client=transport)
        assert client.fetch_timings_html(host + PATHS[0]) == "timings"
    assert requests == [NEW + PATHS[0] + "timings/"]


@pytest.mark.parametrize("host", [OLD, NEW])
@pytest.mark.parametrize("path", PATHS)
def test_historical_build_and_job_links_use_new_domain(host, path):
    assert build_job_url(host + path, "GCP") == NEW + path
    assert flaky._case_build_link(host + path, "GCP") == NEW + path
    assert runtime._error_build_item({"normalized_build_url": host + path})["build_url"] == NEW + path


@pytest.mark.parametrize("authority", [
    "prow.pingcap.net.invalid", "prow.tidb.net.invalid", "prow.tidb.net@other.test",
    "user@prow.pingcap.net", "unrelated.test", "prow.pingcap.net:443",
])
@pytest.mark.parametrize("path", PATHS)
def test_unrelated_absolute_urls_cannot_acquire_gcp_identity(authority, path):
    url = "https://" + authority + path
    assert normalize_build_url(url) is None
    assert classify_cloud_phase(url) != "GCP"
    assert classify_build_system(url) == "UNKNOWN"
    assert sync_pods._normalize_jenkins_runtime_url(url) is None
    assert build_api_url(url, "timings/", internal_base_url="http://internal.test").startswith(url)


def test_relative_internal_and_tencent_identity_stays_scoped():
    for url in [PATHS[0], "http://jenkins.jenkins.svc.cluster.local:8080/job/unit/42/"]:
        assert normalize_build_url(url) == OLD + PATHS[0]
        assert normalize_build_url(url, default_host="https://do.pingcap.net") == "https://do.pingcap.net" + PATHS[0]
    tencent = "https://do.pingcap.net/jenkins-staging/job/unit/42/"
    assert normalize_build_url(tencent) == tencent
    assert build_api_url(tencent, "timings/", internal_base_url="http://internal.test") == tencent + "timings/"
    assert normalize_build_url("https://github.com/org/repo/actions/runs/42/") is None


def test_mysql_expressions_recognize_both_aliases_without_changing_canonical_host():
    mysql = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    alias_pattern = r"^https?://prow\\.(tidb|pingcap)\\.net"
    for expression in [
        refresh_build_derived._mysql_normalized_build_url_sql("build_url"),
        flaky._normalize_case_build_key_expr(mysql, "build_url"),
    ]:
        assert f"REGEXP '{alias_pattern}/' THEN 'https://prow.tidb.net'" in expression
        assert f"REGEXP '{alias_pattern}/' THEN REGEXP_REPLACE(" in expression
        assert f", '{alias_pattern}', '')" in expression
        assert "THEN 'https://prow.tidb.net'" in expression
        assert "THEN 'https://prow.pingcap.net'" not in expression
    assert "https://prow.pingcap.net/%" in flaky._case_cloud_phase_expr("build_url")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("stored_key", [False, True])
@pytest.mark.parametrize("report_hosts", [(OLD,), (NEW,), (OLD, NEW)])
def test_flaky_new_reports_match_historical_builds(sqlite_engine, path, stored_key, report_hosts):
    from datetime import date

    with sqlite_engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO ci_l1_builds (repo_full_name, job_name, target_branch, state,
              start_time, normalized_build_url, cloud_phase)
            VALUES ('pingcap/tidb', 'unit', 'master', 'success', '2026-11-01 10:00:00', :url, 'GCP')
        """), {"url": OLD + path})
        for host in report_hosts:
            connection.execute(text("""
                INSERT INTO problem_case_runs (repo, branch, case_name, suite_name, flaky,
                  report_time, build_url, normalized_build_key, cloud_phase)
                VALUES ('pingcap/tidb', 'master', 'TestAlias', 'unit', 1,
                  '2026-11-01 11:00:00', :url, :key, NULL)
            """), {"url": host + path, "key": OLD + path if stored_key else None})
    filters = CommonFilters(repo="pingcap/tidb", branch="master", job_name="unit", cloud_phase="GCP",
                            start_date=date(2026, 11, 1), end_date=date(2026, 11, 1))
    row = flaky.get_flaky_top_cases(sqlite_engine, filters)["rows"][0]
    assert row["affected_build_count"] == 1
    assert row["builds"][0]["build_url"] == NEW + path
