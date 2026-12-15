from __future__ import annotations

import pytest

from ci_dashboard.jobs.rule_engine import RuleEngine


# Minimized archived failed-node excerpt from ci_l1_builds.id=51031022.
PIP_DOWNLOAD_TIMEOUT = (
    "===== Jenkins failed pipeline node log =====\n"
    "stage: Test (149)\n"
    "node: prepare python orm deps (156)\n"
    "----- log -----\n"
    "Collecting pytest\n"
    "  Downloading pytest-8.4.2-py3-none-any.whl (365 kB)\n"
    "ERROR: Exception:\n"
    "Traceback (most recent call last):\n"
    '  File "pip/_vendor/urllib3/response.py", line 443, in _error_catcher\n'
    '    raise ReadTimeoutError(self._pool, None, "Read timed out.")\n'
    "pip._vendor.urllib3.exceptions.ReadTimeoutError: "
    "HTTPSConnectionPool(host='files.pythonhosted.org', port=443): Read timed out.\n"
    "WARNING: You are using pip version 21.1.2; however, version 26.0.1 is available.\n"
    "You should consider upgrading via the '/usr/local/bin/python -m pip install --upgrade pip' command.\n"
)


def test_rule_engine_classifies_terminal_pypi_download_timeout() -> None:
    classification = RuleEngine.from_file().classify(
        log_text=PIP_DOWNLOAD_TIMEOUT,
        build={"job_name": "pingcap/tidb/merged_integration_python_orm_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("INFRA", "EXTERNAL_DEP")
    assert classification.source == "rule:infra_pypi_download_timeout"


@pytest.mark.parametrize(
    "log_text",
    [
        "socket.timeout: The read operation timed out\n",
        PIP_DOWNLOAD_TIMEOUT.replace("files.pythonhosted.org", "files.pythonhosted.org.example.com"),
        PIP_DOWNLOAD_TIMEOUT.replace("ERROR: Exception:\n", ""),
        PIP_DOWNLOAD_TIMEOUT.replace("pip._vendor.urllib3.exceptions", "requests.exceptions"),
        PIP_DOWNLOAD_TIMEOUT + "Successfully installed pytest-8.4.2\n",
        PIP_DOWNLOAD_TIMEOUT
        + "\n===== Jenkins failed pipeline node log =====\n"
        "node: retry deps (160)\n----- log -----\nSuccessfully installed pytest-8.4.2\n",
        "ERROR: Exception:\n"
        "===== Jenkins failed pipeline node log =====\n"
        "node: unrelated (200)\n----- log -----\n"
        "pip._vendor.urllib3.exceptions.ReadTimeoutError: "
        "HTTPSConnectionPool(host='files.pythonhosted.org', port=443): Read timed out.\n",
        "Finished: SUCCESS\n" + PIP_DOWNLOAD_TIMEOUT,
        PIP_DOWNLOAD_TIMEOUT
        + "\n===== Jenkins failed pipeline node log =====\n"
        "node: retry deps (160)\n----- log -----\nRequirement already satisfied: pytest\n",
    ],
    ids=[
        "generic-timeout", "wrong-host", "missing-pip-error", "not-pip",
        "recovered-in-node", "recovered-in-later-node", "cross-node-correlation", "successful-build",
        "already-satisfied-on-retry",
    ],
)
def test_rule_engine_requires_terminal_pip_download_failure(log_text: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=log_text,
        build={"job_name": "pingcap/tidb/merged_integration_python_orm_test"},
    )

    assert classification is None


# Minimized root-console excerpt from ci_l1_builds.id=51064782.
JDBC_JOB_TIMEOUT = (
    "Cancelling nested steps due to timeout\n"
    "Failed in branch Matrix - TEST_DIR = 'jdbc_test', TEST_CMD = './test_slow.sh'\n"
    "Timeout has been exceeded\n"
    "Failed in branch Matrix - TEST_DIR = 'jdbc_test', TEST_CMD = './test_fast.sh'\n"
    "Finished: ABORTED\n"
)


@pytest.mark.parametrize("job_name", ["merged_common_test", "pingcap/tidb/merged_common_test"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_rule_engine_classifies_known_jdbc_job_timeout(job_name: str, newline: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=JDBC_JOB_TIMEOUT.replace("\n", newline),
        build={"job_name": job_name},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("IT", "TIMEOUT")
    assert classification.source == "rule:merged_common_jdbc_timeout"


@pytest.mark.parametrize(
    ("job_name", "log_text"),
    [
        ("other_common_test", JDBC_JOB_TIMEOUT),
        ("merged_common_test_extra", JDBC_JOB_TIMEOUT),
        ("merged_common_test", JDBC_JOB_TIMEOUT.replace("jdbc_test", "other_test")),
        ("merged_common_test", JDBC_JOB_TIMEOUT.replace("Timeout has been exceeded\n", "")),
        ("merged_common_test", JDBC_JOB_TIMEOUT.replace("Finished: ABORTED", "Finished: SUCCESS")),
        ("merged_common_test", JDBC_JOB_TIMEOUT.replace("./test_slow.sh", "./other.sh")
         .replace("./test_fast.sh", "./other.sh")),
        ("merged_common_test", "java.lang.AssertionError: values differ\n" + JDBC_JOB_TIMEOUT),
        ("merged_common_test", "Tests run: 4, Failures: 1, Errors: 0\n" + JDBC_JOB_TIMEOUT),
        ("merged_common_test", "--- FAIL: TestEarlierFailure\n" + JDBC_JOB_TIMEOUT),
        ("merged_common_test", JDBC_JOB_TIMEOUT + "Finished: SUCCESS\n"),
        ("merged_common_test", JDBC_JOB_TIMEOUT + "Finished: FAILURE\n"),
        ("merged_common_test", JDBC_JOB_TIMEOUT + "Finished: UNSTABLE\n"),
        ("merged_common_test", JDBC_JOB_TIMEOUT + "Finished: NOT_BUILT\n"),
    ],
    ids=[
        "other-job", "job-suffix", "not-jdbc", "no-timeout", "successful-build",
        "other-command", "earlier-assertion", "earlier-test-summary", "earlier-go-test-failure",
        "recovered-build", "conflicting-failure", "conflicting-unstable", "conflicting-not-built",
    ],
)
def test_rule_engine_requires_unambiguous_jdbc_timeout(job_name: str, log_text: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=log_text,
        build={"job_name": job_name},
    )

    assert classification is None


@pytest.mark.parametrize(
    ("stronger_evidence", "expected_l1", "expected_l2"),
    [
        ("Aborted by ci-admin\n", "OTHERS", "ABORT_BY_ADMIN"),
        ("Container [runner] terminated [OOMKilled]\n", "INFRA", "OOMKILLED"),
        ("Pod [Failed][TerminationByKubelet] The node was low on resource: memory\n",
         "INFRA", "K8S_MEMORY_EVICTION"),
        ("Pod [Failed][Evicted] The node had storage pressure\n", "INFRA", "K8S_STORAGE_EVICTED"),
        ("main.go:12:3: undefined: helper\n", "BUILD", "COMPILE"),
        ("main.c:1: fatal error: missing.h: No such file or directory\n", "BUILD", "COMPILE"),
        ("main.cpp:10:3: error: expected unqualified-id before return\n", "BUILD", "COMPILE"),
    ],
)
@pytest.mark.parametrize("failure_log", [PIP_DOWNLOAD_TIMEOUT, JDBC_JOB_TIMEOUT], ids=["pip", "jdbc"])
def test_rule_engine_preserves_stronger_causes_over_new_timeouts(
    stronger_evidence: str, expected_l1: str, expected_l2: str, failure_log: str,
) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=stronger_evidence + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == (expected_l1, expected_l2)


@pytest.mark.parametrize(
    "dependency_error",
    [
        "go: updates to go.mod needed; to update it:",
        "missing go.sum entry for module providing package",
        "no required module provides package example.com/project/pkg",
        "invalid version: unknown revision deadbeef",
        "cannot find module example.com/project/pkg",
        "compilepkg: missing strict dependencies:",
        "No dependencies were provided.",
        "Check that imports in Go sources match importpath attributes in deps.",
        "No matching distribution found for example-package",
        "Could not resolve dependencies for project example",
        "failed to download module example.com/project",
    ],
)
@pytest.mark.parametrize("failure_log", [PIP_DOWNLOAD_TIMEOUT, JDBC_JOB_TIMEOUT], ids=["pip", "jdbc"])
def test_rule_engine_preserves_dependency_errors_over_new_timeouts(
    dependency_error: str, failure_log: str,
) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=dependency_error + "\n" + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("BUILD", "DEPENDENCY")


@pytest.mark.parametrize("build_error", ["FAILED TO BUILD", "Target //pkg/foo fails to build"])
def test_rule_engine_preserves_bazel_compile_errors_over_pip_timeout(build_error: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=build_error + "\n" + PIP_DOWNLOAD_TIMEOUT,
        build={"job_name": "pingcap/tidb/ghpr_unit_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("BUILD", "COMPILE")


@pytest.mark.parametrize("failure_log", [PIP_DOWNLOAD_TIMEOUT, JDBC_JOB_TIMEOUT], ids=["pip", "jdbc"])
def test_rule_engine_abstains_on_bazel_test_failure_with_new_timeout(failure_log: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text="FAIL: //pkg/foo:foo_test\n" + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is None


@pytest.mark.parametrize(
    ("build_error", "subcategory"),
    [
        ("failed to solve with frontend dockerfile", "PACKAGING"),
        ("error building image", "PACKAGING"),
        ("archive/tar", "PACKAGING"),
        ("failed to push image", "PACKAGING"),
        ("buildx failed", "PACKAGING"),
        ("Jenkinsfile validation failed", "PIPELINE_CONFIG"),
        ("Declarative Pipeline: syntax error", "COMPILE"),
        ("WorkflowScript:12: unexpected token:", "PIPELINE_CONFIG"),
        ("MultipleCompilationErrorsException", "PIPELINE_CONFIG"),
        (
            "computeBranchFromPR component: tidb-test,\ntidb-test=" + "a" * 40
            + "\nCouldn't find any revision to build. Verify the repository and branch configuration for this job.",
            "PIPELINE_CONFIG",
        ),
        (
            "tidb-test.git\nCouldn't find any revision to build. "
            "Verify the repository and branch configuration for this job.",
            "PIPELINE_CONFIG",
        ),
        (
            "computeBranchFromPR component: tidb-test,\n"
            "base branch of tidb-test pr must be the same as the base branch of tidb pr.\n"
            "fatal: couldn't find remote ref refs/heads/release-test",
            "PIPELINE_CONFIG",
        ),
    ],
)
@pytest.mark.parametrize("failure_log", [PIP_DOWNLOAD_TIMEOUT, JDBC_JOB_TIMEOUT], ids=["pip", "jdbc"])
def test_rule_engine_preserves_packaging_and_pipeline_errors_over_new_timeouts(
    build_error: str, subcategory: str, failure_log: str,
) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=build_error + "\n" + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("BUILD", subcategory)


@pytest.mark.parametrize(
    "test_error",
    [
        "java.lang.AssertionError\n\tat org.junit.Assert.fail(Assert.java:89)",
        "org.opentest4j.AssertionFailedError\n\tat test.run(Test.java:42)",
        "org.junit.ComparisonFailure\n\tat test.run(Test.java:42)",
        "=== FAIL: engine/servermaster TestCollectMetric",
        "//pkg/foo:foo_test FAILED in 1 out of 1 in 0.2s",
        "FAILED: Build did NOT complete successfully",
    ],
)
@pytest.mark.parametrize("failure_log", [PIP_DOWNLOAD_TIMEOUT, JDBC_JOB_TIMEOUT], ids=["pip", "jdbc"])
def test_rule_engine_abstains_on_additional_mixed_failures(test_error: str, failure_log: str) -> None:
    classification = RuleEngine.from_file().classify(
        log_text=test_error + "\n" + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is None


def test_rule_engine_preserves_existing_unit_test_failure_over_pip_timeout() -> None:
    classification = RuleEngine.from_file().classify(
        log_text="//pkg/foo:foo_test FAILED in 1 out of 1 in 0.2s\n" + PIP_DOWNLOAD_TIMEOUT,
        build={"job_name": "pingcap/tidb/ghpr_unit_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("UT", "TEST_FAILURE")


@pytest.mark.parametrize(
    ("failure_log", "expected_l1", "expected_l2"),
    [(PIP_DOWNLOAD_TIMEOUT, "INFRA", "EXTERNAL_DEP"), (JDBC_JOB_TIMEOUT, "IT", "TIMEOUT")],
    ids=["pip", "jdbc"],
)
def test_rule_engine_prefers_concrete_timeout_over_remoting_noise(
    failure_log: str, expected_l1: str, expected_l2: str,
) -> None:
    classification = RuleEngine.from_file().classify(
        log_text="hudson.remoting.ChannelClosedException: channel is already closed\n" + failure_log,
        build={"job_name": "pingcap/tidb/merged_common_test"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == (expected_l1, expected_l2)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_rule_engine_keeps_pip_timeout_with_standard_warning_or_next_failed_node(newline: str) -> None:
    log_text = PIP_DOWNLOAD_TIMEOUT + (
        "\n===== Jenkins failed pipeline node log =====\nnode: cleanup (170)\n----- log -----\n"
    )
    classification = RuleEngine.from_file().classify(
        log_text=log_text.replace("\n", newline), build={"job_name": "python_orm"},
    )

    assert classification is not None
    assert (classification.l1_category, classification.l2_subcategory) == ("INFRA", "EXTERNAL_DEP")
