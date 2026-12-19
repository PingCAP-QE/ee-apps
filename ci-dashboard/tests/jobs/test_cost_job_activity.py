import io
import json
from datetime import UTC, date, datetime
import pytest

from ci_dashboard.jobs import cost_job_activity as activity

NOW = datetime(2026, 12, 7, 1, 10, tzinfo=UTC)


def writer(name="cost-insight-sync-gcp-billing-summary", args=None):
    return {
        "metadata": {"name": name},
        "spec": {
            "activeDeadlineSeconds": 7200,
            "template": {
                "spec": {
                    "containers": [
                        {
                            "command": ["cost-insight"],
                            "args": args or ["sync-gcp-billing-summary"],
                        }
                    ]
                }
            },
        },
        "status": {"active": 1, "startTime": "2026-12-07T01:00:00Z"},
    }


@pytest.mark.parametrize('style,expected', [('separate', True), ('equals', True),
    ('wrong_day', False), ('wrong_account', False), ('no_enable', False), ('false_enable', False)])
def test_public_writer_requires_exact_account_day_and_enable(style, expected):
    args=['sync-pub-ci-qa-billing','--vendor','gcp','--account-id','pingcap-testing-account',
          '--usage-date','2026-12-03','--manifest','frozen.json','--enable-pub-billing']
    if style=='equals':
        args=['sync-pub-ci-qa-billing','--vendor=gcp','--account-id=pingcap-testing-account',
              '--usage-date=2026-12-03','--enable-pub-billing']
    elif style=='wrong_day':
        args[6]='2026-12-04'
    elif style=='wrong_account':
        args[4]='foreign'
    elif style=='no_enable':
        args.pop()
    elif style=='false_enable':
        args[-1]='--enable-pub-billing=false'
    result=activity.processing_job([writer(name='cost-insight-sync-pub-ci-qa-billing',args=args)],
                                   'gcp','pingcap-testing-account',NOW,usage_date=date(2026,12,3))
    assert bool(result)==expected


@pytest.mark.parametrize('operation,expected', [
    ('sync-warehouse-billing-summary', False), ('sync-pub-ci-qa-billing', False),
    ('sync-aws-billing-summary', True), ('sync-aws-unmatched-resources', True),
    ('refresh-cost-attribution-from-summary', True), ('materialize-resource-serving', True),
])
def test_7266_only_legacy_split_writers_can_defer(operation, expected):
    args = [operation, '--account-id', '946646677266']
    if operation in ('sync-warehouse-billing-summary', 'sync-pub-ci-qa-billing',
                     'refresh-cost-attribution-from-summary', 'materialize-resource-serving'):
        args += ['--vendor', 'aws']
    if operation == 'sync-pub-ci-qa-billing':
        args += ['--usage-date', '2026-12-03', '--manifest', 'frozen.json', '--enable-pub-billing']
    result = activity.processing_job([writer(name='cost-insight-sync-aws', args=args)],
        'aws', '946646677266', NOW, usage_date=date(2026, 12, 3))
    assert bool(result) == expected


@pytest.mark.parametrize('case,expected', [('due', True), ('too_recent', False), ('pre_cutover', False),
    ('missing_day', False), ('no_enable', False), ('aws8728', True),
    ('manual_only_account', False), ('split_account', False), ('alibaba_alias', True)])
def test_public_daily_activity_is_only_exact_enabled_due_account_day(case, expected):
    vendor, account, day = 'gcp', 'pingcap-testing-account', date(2026, 12, 4)
    if case == 'aws8728':
        vendor, account = 'aws', '296171618728'
    elif case == 'manual_only_account':
        vendor, account = 'azure', 'abd27163-b965-4217-8cba-2a4c799579fe'
    elif case == 'split_account':
        vendor, account = 'aws', '946646677266'
    if case == 'alibaba_alias':
        vendor, account = 'alibaba', '5028760335873601'
    args = ['sync-public-billing-daily', '--vendor', vendor, '--account-id', account, '--enable-pub-billing']
    if case == 'alibaba_alias':
        args = ['sync-alibaba-public-daily', '--account-id', account, '--enable-pub-billing']
    elif case == 'too_recent':
        day = date(2026, 12, 5)
    elif case == 'pre_cutover':
        day = date(2026, 11, 30)
    elif case == 'missing_day':
        day = None
    elif case == 'no_enable':
        args.pop()
    result = activity.processing_job([writer(name='cost-insight-sync-public-daily', args=args)],
                                     vendor, account, NOW, usage_date=day)
    assert bool(result) == expected


def test_registry_wide_importer_is_not_restricted_to_fallback_env_account():
    job = writer()
    job["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "COST_INSIGHT_GCP_ACCOUNT_ID", "value": "fallback"}
    ]
    assert activity.processing_job([job], "gcp", "another-registered-project", NOW)


def test_explicit_account_flag_takes_precedence_over_a_stale_label():
    job = writer(args=["sync-gcp-billing-summary", "--account-id=actual"])
    job["metadata"]["labels"] = {"source": "gcp-stale-label"}
    assert activity.processing_job([job], "gcp", "actual", NOW)
    assert activity.processing_job([job], "gcp", "stale-label", NOW) is None


def test_global_materializer_can_cover_every_vendor():
    job = writer(
        name="cost-insight-materialize-resource-serving", args=["materialize-resource-serving"]
    )
    assert activity.processing_job([job], "tencent", "100050658403", NOW)
    job["spec"]["template"]["spec"]["containers"][0]["args"] += ["--vendor", "gcp"]
    assert activity.processing_job([job], "tencent", "100050658403", NOW) is None


def test_stale_cross_vendor_label_cannot_expand_an_explicit_gcp_writer():
    job = writer(args=["sync-gcp-billing-summary", "--account-id=100"])
    job["metadata"]["labels"] = {"source": "tencent-100"}
    assert activity.processing_job([job], "gcp", "100", NOW)
    assert activity.processing_job([job], "tencent", "100", NOW) is None


def test_executable_vendor_is_stronger_than_stale_job_name():
    job = writer(args=["sync-aws-billing-summary", "--account-id=100"])
    assert activity.processing_job([job], "aws", "100", NOW)
    assert activity.processing_job([job], "gcp", "100", NOW) is None


def test_tencent_env_cannot_expand_explicit_cli_or_narrow_global_materializer():
    job = writer(
        name="cost-insight-materialize-resource-serving",
        args=["materialize-resource-serving", "--vendor", "tencent", "--account-id", "actual"],
    )
    job["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "COST_INSIGHT_TENCENT_ACCOUNT_ID", "value": "fallback"}
    ]
    assert activity.processing_job([job], "tencent", "actual", NOW)
    assert activity.processing_job([job], "tencent", "fallback", NOW) is None
    job["spec"]["template"]["spec"]["containers"][0]["args"] = ["materialize-resource-serving"]
    job["metadata"]["labels"] = {"source": "tencent-stale"}
    assert activity.processing_job([job], "tencent", "another", NOW)


def test_tencent_importer_env_is_real_account_scope_not_registry_fallback():
    job = writer(
        name="cost-insight-sync-tencent-billing-summary", args=["sync-tencent-billing-summary"]
    )
    job["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "COST_INSIGHT_TENCENT_ACCOUNT_ID", "value": "actual"}
    ]
    assert activity.processing_job([job], "tencent", "actual", NOW)
    assert activity.processing_job([job], "tencent", "another", NOW) is None


def test_unknown_tencent_import_account_cannot_suppress_an_arbitrary_source():
    job = writer(
        name="cost-insight-sync-tencent-billing-summary", args=["sync-tencent-billing-summary"]
    )
    assert activity.processing_job([job], "tencent", "100050658403", NOW) is None


def test_tencent_allocator_only_covers_its_fixed_ci_account():
    job = writer(name="cost-insight-allocate-tencent-ci-cost", args=["allocate-tencent-ci-cost"])
    assert activity.processing_job([job], "tencent", "100050658403", NOW)
    assert activity.processing_job([job], "tencent", "another", NOW) is None


def test_generic_attribution_command_excludes_the_tencent_ci_allocator_source():
    job = writer(
        name="cost-insight-refresh-attribution", args=["refresh-cost-attribution-from-summary"]
    )
    assert activity.processing_job([job], "gcp", "project", NOW)
    assert activity.processing_job([job], "tencent", "100050658403", NOW) is None


def test_dry_run_is_not_a_cost_writer():
    job = writer(args=["sync-gcp-billing-summary", "--dry-run"])
    assert activity.processing_job([job], "gcp", "project", NOW) is None


def test_approved_manual_rebuild_source_label_scopes_the_writer():
    job = writer(name="align-20261207")
    job["metadata"]["labels"] = {"managed-by": "gke-batched-data-rebuild", "source": "tencent-100"}
    job["spec"]["template"]["spec"]["containers"][0] = {"command": ["python", "-c", "rebuild()"]}
    assert activity.processing_job([job], "tencent", "100", NOW)
    assert activity.processing_job([job], "tencent", "200", NOW) is None


def test_manual_rebuild_without_account_evidence_cannot_defer_a_vendor():
    job = writer(name="tencent-manual-rebuild")
    job["metadata"]["labels"] = {"managed-by": "gke-batched-data-rebuild"}
    job["spec"]["template"]["spec"]["containers"][0] = {"command": ["python", "-c", "rebuild()"]}
    assert activity.processing_job([job], "tencent", "100050658403", NOW) is None


@pytest.mark.parametrize(
    "name,args",
    [
        ("cost-insight-retry-aws-warehouse", ["retry-failed-warehouse-jobs"]),
        ("cost-insight-sync-aws-utilization", ["run-resource-utilization-collector"]),
        ("other-sync-gcp-billing", ["sync-gcp-billing-summary"]),
    ],
)
def test_nonwriters_never_suppress(name, args):
    assert activity.processing_job([writer(name, args)], "gcp", "project", NOW) is None


def test_terminal_completed_and_expired_or_future_jobs_never_suppress():
    job = writer()
    job["status"]["conditions"] = [{"type": "Complete", "status": "True"}]
    assert activity.processing_job([job], "gcp", "project", NOW) is None
    job["status"].pop("conditions")
    for start in ("2026-12-06T01:00:00Z", "2026-12-07T02:00:00Z"):
        job["status"]["startTime"] = start
        assert activity.processing_job([job], "gcp", "project", NOW) is None


def test_job_reader_uses_only_in_cluster_get_with_finite_timeout(tmp_path, monkeypatch):
    (tmp_path / "namespace").write_text("apps")
    (tmp_path / "token").write_text("test-token")
    monkeypatch.setattr(activity, "Path", lambda path: tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    monkeypatch.setattr(activity.ssl, "create_default_context", lambda *, cafile: object())
    calls = []

    def request(req, *, context, timeout):
        assert req.get_method() == "GET"
        assert req.full_url == "https://10.0.0.1:443/apis/batch/v1/namespaces/apps/jobs"
        assert req.get_header("Authorization") == "Bearer test-token"
        assert timeout == 15
        calls.append(req)
        return io.StringIO(json.dumps({"items": [writer()]}))

    monkeypatch.setattr(activity.urllib.request, "urlopen", request)
    assert len(activity.active_jobs()) == 1 and len(calls) == 1


def test_no_developer_credential_fallback(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(RuntimeError, match="outside the cluster"):
        activity.active_jobs()
