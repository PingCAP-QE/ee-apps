import pytest

from ci_dashboard.jobs.build_url_matcher import (
    build_job_url,
    canonicalize_job_name,
    classify_build_system,
    classify_cloud_phase,
    full_job_name_to_normalized_jenkins_job_path,
    normalize_build_url,
    normalize_github_actions_build_url,
    normalized_job_path_from_key,
)


@pytest.mark.parametrize("raw,expected", [
    (None, None),
    ("   ", None),
    ("https://github.com/Org/Repo/actions/runs/123", "https://github.com/org/repo/actions/runs/123/"),
    (" https://github.com/Org/Repo/actions/runs/123/attempts/2/ ", "https://github.com/org/repo/actions/runs/123/"),
    ("https://github.com/org/repo/actions/runs/123/", "https://github.com/org/repo/actions/runs/123/"),
    ("http://github.com/org/repo/actions/runs/123", None),
    ("https://github.com.evil.test/org/repo/actions/runs/123", None),
    ("https://user@github.com/org/repo/actions/runs/123", None),
    ("https://github.com/org/../actions/runs/123", None),
    ("https://github.com/org/repo/actions/runs/0", None),
    ("https://github.com/org/repo/actions/runs/123/attempts/0", None),
    ("https://github.com/org/repo/actions/runs/123?next=evil", None),
])
def test_normalize_github_actions_run_identity(raw, expected) -> None:
    assert normalize_github_actions_build_url(raw) == expected
    assert normalize_build_url(raw) is None  # Case-only identity does not relax ingest.


def test_normalize_build_url_strips_known_prefix_and_redirect() -> None:
    raw = "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/display/redirect"
    assert normalize_build_url(raw) == "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/"


def test_normalize_build_url_preserves_public_host() -> None:
    raw = "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/display/redirect"
    assert normalize_build_url(raw) == "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/"


def test_normalize_build_url_preserves_tencent_staging_path() -> None:
    raw = "https://do.pingcap.net/jenkins-staging/job/pingcap/job/tidb/job/ghpr_unit_test/299/display/redirect"
    assert normalize_build_url(raw) == "https://do.pingcap.net/jenkins-staging/job/pingcap/job/tidb/job/ghpr_unit_test/299/"


def test_normalize_build_url_handles_none_and_blank() -> None:
    assert normalize_build_url(None) is None
    assert normalize_build_url("   ") is None


def test_normalize_build_url_supports_relative_paths_and_internal_jenkins_host() -> None:
    assert (
        normalize_build_url("/job/pingcap/job/tidb/job/ghpr_unit_test/299/display/redirect")
        == "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/"
    )
    assert (
        normalize_build_url(
            "http://jenkins.jenkins.svc.cluster.local/job/pingcap/job/tidb/job/ghpr_unit_test/299/"
        )
        == "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/299/"
    )
    assert normalize_build_url("https://example.test/not-a-build") is None


def test_scoped_default_only_changes_internal_and_relative_hosts() -> None:
    relative = "job/pingcap/job/tidb/job/test/123/"
    for raw in (relative, "http://jenkins.jenkins.svc.cluster.local:8080/jenkins/" + relative):
        assert normalize_build_url(raw) == "https://prow.tidb.net/jenkins/" + relative
        assert normalize_build_url(raw, default_host="https://do.pingcap.net") == "https://do.pingcap.net/jenkins/" + relative
    for host in ("https://prow.tidb.net", "https://do.pingcap.net"):
        raw = host + "/jenkins/" + relative
        assert normalize_build_url(raw, default_host="https://do.pingcap.net") == raw


def test_classify_cloud_phase_uses_host_prefix() -> None:
    assert classify_cloud_phase("https://prow.tidb.net/jenkins/job/example") == "GCP"
    assert classify_cloud_phase("https://prow.tidb.net/view/gs/prow-tidb-logs/job/example") == "GCP"
    assert classify_cloud_phase("https://do.pingcap.net/jenkins-staging/job/example") == "TENCENT"
    assert classify_cloud_phase("https://do.pingcap.net/job/example") == "TENCENT"


def test_classify_build_system_distinguishes_jenkins_and_prow_native() -> None:
    assert classify_build_system("https://prow.tidb.net/jenkins/job/example") == "JENKINS"
    assert classify_build_system("https://prow.tidb.net/view/gs/prow-tidb-logs/job/example") == "PROW_NATIVE"
    assert classify_build_system("https://do.pingcap.net/job/example") == "JENKINS"
    assert classify_build_system("https://example.test/job/example") == "UNKNOWN"


def test_build_job_url_uses_cloud_phase_host() -> None:
    assert (
        build_job_url("/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test", "GCP")
        == "https://prow.pingcap.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test"
    )
    assert (
        build_job_url("/jenkins/job/pingcap/job/tidb/job/nightly", "TENCENT")
        == "https://do.pingcap.net/jenkins/job/pingcap/job/tidb/job/nightly"
    )
    assert build_job_url("https://prow.tidb.net/jenkins/job/example", "GCP") == "https://prow.pingcap.net/jenkins/job/example/"
    assert build_job_url("   ", "GCP") is None
    assert build_job_url(None, "GCP") is None


def test_classify_build_system_handles_missing_url() -> None:
    assert classify_build_system(None) == "UNKNOWN"
    assert classify_build_system("") == "UNKNOWN"


def test_normalized_job_path_from_key_strips_only_numeric_build_suffix() -> None:
    assert (
        normalized_job_path_from_key("https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/1061/")
        == "https://prow.tidb.net/jenkins/job/pingcap/job/tidb/job/ghpr_unit_test/"
    )
    assert normalized_job_path_from_key("https://prow.tidb.net/jenkins/job/job-4/") == "https://prow.tidb.net/jenkins/job/job-4/"
    assert normalized_job_path_from_key(None) is None
    assert normalized_job_path_from_key("https://example.test/not-a-build") is None


def test_canonicalize_job_name_prefixes_short_names_with_repo() -> None:
    assert canonicalize_job_name("pull-check-deps", repo_full_name="pingcap/tidb") == "pingcap/tidb/pull-check-deps"
    assert canonicalize_job_name("pingcap/tidb/pull-check-deps", repo_full_name="pingcap/tidb") == "pingcap/tidb/pull-check-deps"
    assert canonicalize_job_name("  ", repo_full_name="pingcap/tidb") is None


def test_full_job_name_to_normalized_jenkins_job_path_builds_nested_job_path() -> None:
    assert (
        full_job_name_to_normalized_jenkins_job_path("pingcap/tidb/pull_br_integration_test")
        == "/jenkins/job/pingcap/job/tidb/job/pull_br_integration_test/"
    )
    assert (
        full_job_name_to_normalized_jenkins_job_path("pingcap/tidb/folder/pull_br_integration_test")
        == "/jenkins/job/pingcap/job/tidb/job/folder/job/pull_br_integration_test/"
    )
    assert full_job_name_to_normalized_jenkins_job_path("pull-check-deps") is None
