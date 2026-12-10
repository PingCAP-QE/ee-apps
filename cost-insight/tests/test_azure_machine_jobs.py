"""Azure machine-day planning and direct-date collection through the public CLI."""

import json
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event, select

from cost_insight.jobs import cli
from cost_insight.utilization import aws, azure, policy, runner, store
from cost_insight.utilization.schema import machines, metadata, tasks

ACCOUNT = "aaa5414d-7537-4e24-99bd-a7a841221810"


def test_azure_commands_require_an_explicit_day_and_accept_the_full_subscription():
    args = cli.build_parser().parse_args([
        "plan-azure-utilization", "--usage-day", "2026-12-07", "--profile", "azure.json",
    ])
    assert str(args.usage_day) == "2026-12-07"
    args = cli.build_parser().parse_args([
        "utilization-worker", "--account-id", ACCOUNT, "--machine-usage-day", "2026-12-07",
    ])
    assert args.account_id == ACCOUNT


DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 9, tzinfo=UTC).replace(tzinfo=None)
A, B = [f"/subscriptions/{ACCOUNT}/resourcegroups/test/providers/microsoft.compute/virtualmachines/{name}"
        for name in ("a", "b")]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'azure.db'}")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json JSON,
            last_started_at DATETIME, last_succeeded_at DATETIME, last_status TEXT, last_error TEXT, updated_at DATETIME)""")
    clock = [NOW]

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].replace(tzinfo=UTC) if tz else clock[0]

    monkeypatch.setattr(azure, "datetime", FrozenDateTime)
    monkeypatch.setattr(store, "database_now", lambda connection, now=None: now or clock[0])
    monkeypatch.setenv("COST_INSIGHT_DB_URL", str(engine.url))
    monkeypatch.setattr(cli, "build_engine", lambda settings: engine)
    profile = {
        "account_id": ACCOUNT, "tenant_id": "6c865c34-8ff8-4792-bbca-8c9d15efb29d",
        "cloud": "AzureCloud", "credential": "cli", "billing_timezone": "Asia/Shanghai",
        "billing_evidence_reference": "isolated-fixture-only", "replay_days": 2,
        "metric_evidence_reference": "isolated-fixture-only",
    }
    path = tmp_path / "azure.json"
    path.write_text(json.dumps(profile))
    yield engine, clock, profile, path
    engine.dispose()


def configure(setup, *, enable=True):
    _, _, _, path = setup
    command = ["utilization-configure", "--account-id", ACCOUNT, "--profile", str(path),
               "--start-date", str(DAY)]
    return cli.main(command + (["--enable", "--confirm-source-horizons"] if enable else []))


def test_azure_is_disabled_until_explicitly_configured(setup, capsys):
    engine, _, _, _ = setup
    assert configure(setup, enable=False) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    with pytest.raises(ValueError, match="disabled"):
        store.due_tasks(engine, account_id=ACCOUNT)


def plan(engine, *ids, minutes=None, token=None, now=None):
    token = token or store.begin_azure_plan(engine, DAY, now=now)
    snapshot = {"account_id": ACCOUNT, "usage_date": str(DAY), "instances": [
        {"region": "westus3", "machine_id": i, "resource_class": "azure_vm",
         "memory_supported": True, "billed_minutes": minutes} for i in ids]}
    try:
        return store.plan_azure_day(engine, DAY, snapshot, token, now=now)
    finally:
        store.release_azure_plan(engine, DAY, token)


def native_reader(profile, ids, *, memory=True, cpu=0, available=100):
    start = "2026-12-06T16:00:00Z"
    values = []
    for machine in ids:
        metrics = []
        for name, mean in (("Percentage CPU", cpu), ("Available Memory Percentage", available)):
            point = {"timeStamp": start, "average": mean, "minimum": mean, "maximum": mean}
            if not memory and name.startswith("Available"):
                point = {"timeStamp": start}
            metrics.append({"name": {"value": name}, "unit": "Percent",
                            "id": f"{machine}/providers/Microsoft.Insights/metrics/{name}",
                            "type": "Microsoft.Insights/metrics",
                            "timeseries": [{"metadatavalues": [], "data": [point]}]})
        values.append({"resourceid": machine, "namespace": "Microsoft.Compute/virtualMachines",
                       "resourceregion": "westus3", "starttime": start,
                       "endtime": "2026-12-07T16:00:00Z", "interval": "P1D", "value": metrics})

    class Response(BytesIO):
        status = 200

    credential = Mock()
    credential.get_token.return_value.token = "isolated-fake-token"
    return azure.AzureReader(profile, credential=credential,
                             opener=lambda request, timeout: Response(json.dumps({"values": values}).encode()))


def test_zero_native_pairs_complete_with_unknown_billing_duration(setup, capsys):
    engine, _, profile, _ = setup
    assert configure(setup) == 0
    capsys.readouterr()
    assert plan(engine, A) == {"usage_date": str(DAY), "candidates": 1, "planned": 1}
    reader = native_reader(profile, [A])
    result = runner.collect_machine_backfill(engine, None, [DAY], account_id=ACCOUNT, reader=reader)
    assert result["checkpoint_counts"] == {"done": 1}
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_percent_sum, machines.c.cpu_peak_percent,
            machines.c.memory_percent_sum, machines.c.memory_peak_percent,
            machines.c.cpu_sample_minutes, machines.c.memory_sample_minutes)).one() == (0, 0, 0, 0, 0, 0)
    assert plan(engine, A)["planned"] == 0
    assert runner.collect_machine_backfill(engine, None, [DAY], account_id=ACCOUNT)["outstanding_tasks"] == 0


def test_unplanned_day_cannot_be_reported_as_a_successful_azure_backfill(setup, capsys):
    configure(setup)
    capsys.readouterr()
    with pytest.raises(ValueError, match="no planned Azure tasks"):
        cli.main(["utilization-worker", "--account-id", ACCOUNT, "--machine-usage-day", str(DAY)])


def test_cli_plans_native_billing_and_collects_without_kafka(setup, monkeypatch, capsys):
    from azure import identity

    from test_azure_utilization import Billing, billing_row

    engine, _, profile, path = setup
    configure(setup)
    capsys.readouterr()
    client = Billing([billing_row(date=DAY, resource_id=A)])
    monkeypatch.setattr(azure, "build_billing_bigquery_client", lambda: client)
    native = native_reader(profile, [A])
    http = Mock(side_effect=native.opener)
    monkeypatch.setattr(azure, "build_opener", lambda *handlers: SimpleNamespace(open=http))
    monkeypatch.setattr(identity, "AzureCliCredential", lambda **kwargs: native.credential)
    assert cli.main(["plan-azure-utilization", "--profile", str(path), "--usage-day", str(DAY)]) == 0
    assert json.loads(capsys.readouterr().out)["planned"] == 1
    assert http.call_count == 0  # Planning does not pretend to have measured anything.
    assert cli.main(["utilization-worker", "--account-id", ACCOUNT, "--machine-usage-day", str(DAY)]) == 0
    assert json.loads(capsys.readouterr().out)["checkpoint_counts"] == {"done": 1}
    assert http.call_count == 1
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_percent_sum, machines.c.memory_percent_sum,
            machines.c.cpu_sample_minutes, machines.c.memory_sample_minutes)).one() == (0, 0, 15, 15)
    assert store.load_azure_state(engine)["planning"] == {}


def test_identical_enabled_configuration_preserves_the_live_planner_lease(setup, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    token = store.begin_azure_plan(engine, DAY, profile=profile)
    before = store.load_azure_state(engine)["planning"][str(DAY)]
    store.configure_azure(engine, profile, start_date=DAY, enabled=True)
    assert store.load_azure_state(engine)["planning"][str(DAY)] == before
    with pytest.raises(ValueError, match="already owns"):
        store.begin_azure_plan(engine, DAY, profile=profile)
    assert plan(engine, A, token=token)["planned"] == 1


def test_planner_pre_read_ownership_fences_old_results_and_allows_new_downward_corrections(setup, capsys):
    engine, clock, _, _ = setup
    configure(setup)
    capsys.readouterr()
    old = store.begin_azure_plan(engine, DAY)
    with pytest.raises(ValueError, match="already owns"):
        store.begin_azure_plan(engine, DAY)
    clock[0] += timedelta(minutes=21)
    current = store.begin_azure_plan(engine, DAY)
    assert not store.release_azure_plan(engine, DAY, old)
    assert store.load_azure_state(engine)["planning"][str(DAY)]["token"] == current
    assert plan(engine, A, minutes=720, token=current)["planned"] == 1
    with pytest.raises(ValueError, match="ownership"):
        plan(engine, A, minutes=660, token=old)
    assert plan(engine, A, minutes=600)["planned"] == 0
    plan(engine, A)  # Unknown must not erase a known approximation.
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_sample_minutes, machines.c.memory_sample_minutes)).one() == (600, 600)


def test_late_billing_refresh_cannot_be_overwritten_by_an_old_worker_snapshot(setup, capsys):
    engine, _, _, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A, minutes=600)
    (task,) = store.due_tasks(engine, account_id=ACCOUNT)
    claim = store.claim_task(engine, task["id"], account_id=ACCOUNT)
    plan(engine, A, minutes=480)
    assert store.complete_task(engine, task["id"], claim["lease_token"], {
        "cpu_avg_percent": 4, "cpu_peak_percent": 8, "memory_avg_percent": 6, "memory_peak_percent": 9,
    }, account_id=ACCOUNT) is True
    assert store.complete_task(engine, task["id"], claim["lease_token"], {}, account_id=ACCOUNT) is False
    plan(engine, A, minutes=420)
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_percent_sum, machines.c.memory_percent_sum,
            machines.c.cpu_sample_minutes, machines.c.memory_sample_minutes)).one() == (4, 6, 420, 420)


def test_partial_native_pair_is_preserved_then_only_the_missing_metric_is_filled(setup, capsys):
    engine, clock, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    first = runner.collect_machine_backfill(engine, None, [DAY], account_id=ACCOUNT,
                                            reader=native_reader(profile, [A], memory=False))
    assert first["checkpoint_counts"] == {"retry": 1}
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_peak_percent, machines.c.memory_peak_percent)).one() == (0, None)
    clock[0] += policy.RETRY_INTERVAL
    second = runner.collect_machine_backfill(engine, None, [DAY], account_id=ACCOUNT,
                                             reader=native_reader(profile, [A], cpu=70))
    assert second["checkpoint_counts"] == {"done": 1}
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_percent_sum, machines.c.memory_percent_sum)).one() == (0, 0)


def test_freeze_during_native_read_fences_the_inflight_result_without_touching_facts(setup, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    (task,) = store.due_tasks(engine, account_id=ACCOUNT)
    native = native_reader(profile, [A])
    original = native.opener

    def freeze(request, timeout):
        store.configure_azure(engine, profile, start_date=DAY, enabled=False)
        return original(request, timeout)

    native.opener = freeze
    assert runner.work_batch(engine, None, [task["id"]], azure_reader=native) == ["fenced"]
    assert runner.work_batch(engine, None, [task["id"]], azure_reader=native) == ["fenced"]
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_peak_percent, machines.c.memory_peak_percent)).one() == (None, None)
        assert connection.execute(select(tasks.c.status)).scalar_one() == "running"


def test_resume_never_revives_a_worker_lease_claimed_before_freeze(setup, capsys):
    engine, clock, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    task_id = store.due_tasks(engine, account_id=ACCOUNT)[0]["id"]
    old = store.claim_task(engine, task_id, account_id=ACCOUNT)
    values = {"cpu_avg_percent": 0, "cpu_peak_percent": 0,
              "memory_avg_percent": 14, "memory_peak_percent": 14}
    store.configure_azure(engine, profile, start_date=DAY, enabled=False)
    store.configure_azure(engine, profile, start_date=DAY, enabled=True)
    assert store.complete_task(engine, task_id, old["lease_token"], values, account_id=ACCOUNT) is False
    assert store.fail_task(engine, task_id, old["lease_token"], account_id=ACCOUNT) is False
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_peak_percent)).scalar_one() is None
    clock[0] = old["lease_until"]
    current = store.claim_task(engine, task_id, account_id=ACCOUNT)
    assert current["lease_token"] != old["lease_token"]
    assert store.complete_task(engine, task_id, current["lease_token"], values, account_id=ACCOUNT) is True


def test_provider_error_from_a_pre_freeze_worker_is_fenced_after_resume(setup, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    task_id = store.due_tasks(engine, account_id=ACCOUNT)[0]["id"]
    source = native_reader(profile, [A])

    def fail_after_resume(request, timeout):
        store.configure_azure(engine, profile, start_date=DAY, enabled=False)
        store.configure_azure(engine, profile, start_date=DAY, enabled=True)
        raise OSError("offline provider failure")

    source.opener = fail_after_resume
    assert runner.work_batch(engine, None, [task_id], azure_reader=source) == ["fenced"]


def test_unknown_timezone_is_not_an_enablement_or_discovery_approval(setup, monkeypatch, capsys):
    engine, _, profile, path = setup
    profile.update(billing_timezone=None, billing_evidence_reference="")
    path.write_text(json.dumps(profile))
    assert configure(setup) == 1  # Azure CLI redacts failures; the store still rejects the contract.
    assert store.load_azure_state(engine) == {}
    access = Mock(side_effect=AssertionError("must not request BigQuery"))
    monkeypatch.setattr(azure, "build_billing_bigquery_client", access)
    assert cli.main(["plan-azure-utilization", "--profile", str(path), "--usage-day", str(DAY), "--dry-run"]) == 1
    assert not access.called
    assert "isolated-fake-token" not in capsys.readouterr().out


def test_billing_discovery_failure_releases_ownership_without_publishing_partial_tasks(setup, monkeypatch, caplog, capsys):
    from test_azure_utilization import Billing

    engine, _, _, path = setup
    configure(setup)
    capsys.readouterr()
    client = Billing([])
    client.query = Mock(side_effect=RuntimeError("private signed source URL"))
    monkeypatch.setattr(azure, "build_billing_bigquery_client", lambda: client)
    assert cli.main(["plan-azure-utilization", "--profile", str(path), "--usage-day", str(DAY)]) == 1
    assert store.load_azure_state(engine)["planning"] == {}
    assert store.due_tasks(engine, account_id=ACCOUNT) == []
    assert "private signed" not in caplog.text


def test_expired_azure_tasks_are_settled_with_bounded_cleanup_and_facts_are_kept(setup, capsys):
    engine, clock, _, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    clock[0] = policy.day_start(DAY + timedelta(days=3))
    assert store.maintain_azure(engine, dry_run=True) == {"dry_run": True, "expiring": 1, "deletable": 0}
    assert cli.main(["utilization-maintain", "--account-id", ACCOUNT]) == 0
    assert json.loads(capsys.readouterr().out) == {"expired": 1, "deleted": 0}
    with engine.connect() as connection:
        assert connection.execute(select(tasks.c.status)).scalar_one() == "expired"
        assert connection.execute(select(machines.c.machine_id)).scalar_one() == A
    clock[0] = policy.day_start(DAY + timedelta(days=91))
    assert store.maintain_azure(engine) == {"expired": 0, "deleted": 1}
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.machine_id)).scalar_one() == A


def test_unchanged_replan_skips_fact_writes_and_date_lookups_use_fixed_deadline(setup, capsys):
    engine, _, _, _ = setup
    configure(setup)
    capsys.readouterr()
    ids = [A + str(i) for i in range(32)]
    plan(engine, *ids, minutes=720)
    statements = []

    def capture(connection, cursor, sql, parameters, context, many):
        statements.append((sql, parameters, many))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        plan(engine, *ids, minutes=720)
        assert not any(sql.startswith("UPDATE machine_utilization_daily") for sql, _, _ in statements)
        planned = [sql for sql, _, _ in statements if sql.startswith("SELECT utilization_task.id, utilization_task.payload_json")]
        assert planned and all("utilization_task.deadline_at =" in sql for sql in planned)
        statements.clear()
        plan(engine, *ids, minutes=480)
        corrections = [(params, many) for sql, params, many in statements
                       if sql.startswith("UPDATE machine_utilization_daily")]
        assert len(corrections) == 1 and corrections[0][1] and len(corrections[0][0]) == 32
        statements.clear()
        refs, counts = store.machine_backfill_tasks(engine, [DAY], account_id=ACCOUNT)
        assert len(refs) == 32 and counts == {"pending": 32}
        selected = [sql for sql, _, _ in statements if "FROM utilization_task" in sql]
        assert selected and all("utilization_task.deadline_at IN" in sql for sql in selected)
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_planner_cannot_commit_after_its_fixed_day_deadline(setup, monkeypatch, capsys):
    engine, clock, _, _ = setup
    configure(setup)
    capsys.readouterr()
    deadline = policy.day_start(DAY + timedelta(days=3))
    clock[0] = deadline - timedelta(seconds=30)
    token = store.begin_azure_plan(engine, DAY)
    times = iter([clock[0], deadline])
    monkeypatch.setattr(store, "database_now", lambda connection, now=None: next(times))
    with pytest.raises(ValueError, match="deadline"):
        plan(engine, A, token=token)
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.id)).first() is None


def test_confirmed_unsupported_memory_stays_na_without_retrying_forever(setup, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    token = store.begin_azure_plan(engine, DAY)
    store.plan_azure_day(engine, DAY, {"account_id": ACCOUNT, "usage_date": str(DAY), "instances": [{
        "region": "westus3", "machine_id": A, "resource_class": "azure_vm",
        "billed_minutes": None, "memory_supported": False,
    }]}, token)
    result = runner.collect_machine_backfill(engine, None, [DAY], account_id=ACCOUNT,
                                             reader=native_reader(profile, [A], available=0))
    assert result["checkpoint_counts"] == {"done": 1}
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_peak_percent, machines.c.memory_peak_percent)).one() == (0, None)


def test_worker_chunks_only_claimed_azure_references_into_verified_three_id_batches(setup, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    ids = [A + str(i) for i in range(4)]
    plan(engine, *ids)
    refs = [row["id"] for row in store.due_tasks(engine, account_id=ACCOUNT)]
    source = native_reader(profile, [])
    requests = []

    def respond(request, timeout):
        requested = json.loads(request.data)["resourceids"]
        requests.append(requested)
        return native_reader(profile, requested).opener(request, timeout)

    source.opener = respond
    assert runner.work_batch(engine, None, refs, azure_reader=source) == ["done"] * 4
    assert [len(group) for group in requests] == [3, 1]
    assert {item for group in requests for item in group} == set(ids)


def install_azure_http(monkeypatch, profile, ids):
    from azure import identity

    native = native_reader(profile, ids)
    http = Mock(side_effect=native.opener)
    monkeypatch.setattr(azure, "build_opener", lambda *handlers: SimpleNamespace(open=http))
    monkeypatch.setattr(identity, "AzureCliCredential", lambda **kwargs: native.credential)
    return http


def test_one_shared_kafka_poll_settles_azure_and_aws_and_duplicate_references(setup, monkeypatch, capsys):
    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    azure_task = store.due_tasks(engine, account_id=ACCOUNT)[0]["id"]
    store.plan_ec2_day(engine, DAY, {
        "account_id": aws.ACCOUNT_ID, "usage_date": str(DAY),
        "latest_usage_end": policy.day_start(DAY + timedelta(days=1)).replace(tzinfo=UTC).isoformat(),
        "instances": [{"region": "us-east-1", "instance_id": "i-00000001"}],
    })
    aws_task = store.due_tasks(engine, account_id=aws.ACCOUNT_ID)[0]["id"]
    http = install_azure_http(monkeypatch, profile, [A])
    session, sts, cloudwatch = Mock(), Mock(), Mock()
    session.client.side_effect = [sts, cloudwatch]
    sts.get_caller_identity.return_value = {"Account": aws.ACCOUNT_ID}
    cloudwatch.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": key, "StatusCode": "Complete", "Timestamps": [policy.day_start(DAY).replace(tzinfo=UTC)],
         "Values": [value]} for key, value in (("m0", 3), ("m1", 9))]}
    monkeypatch.setattr(aws.boto3, "Session", lambda: session)
    consumer = Mock()
    consumer.poll.return_value = {"partition": [SimpleNamespace(value={"task_id": ref})
        for ref in (azure_task, aws_task, azure_task, "0" * 64)]}
    assert runner.consume(engine, None, consumer, max_messages=4) == {
        "processed": 4, "done": 2, "ignored": 2, "retry": 0, "fenced": 0, "invalid": 0,
    }
    assert consumer.commit.call_count == http.call_count == cloudwatch.get_metric_data.call_count == 1


def test_registry_db_read_failure_after_claim_escapes_before_kafka_ack(setup, monkeypatch, capsys):
    import sqlite3

    from sqlalchemy.exc import DBAPIError

    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    task_id = store.due_tasks(engine, account_id=ACCOUNT)[0]["id"]
    install_azure_http(monkeypatch, profile, [A])
    consumer = Mock()
    consumer.poll.return_value = {"partition": [SimpleNamespace(value={"task_id": task_id})]}
    claimed, failed = [], []

    def db_fault(connection, cursor, statement, parameters, context, many):
        if statement.startswith("UPDATE utilization_task SET") and "running" in parameters:
            claimed.append(True)
        if claimed and not failed and statement.startswith("SELECT watermark_json FROM cost_job_state"):
            failed.append(True)
            cursor.execute("SELECT * FROM nonexistent_fixture_registry")

    event.listen(engine, "before_cursor_execute", db_fault)
    try:
        with pytest.raises((DBAPIError, sqlite3.OperationalError)):
            runner.consume(engine, None, consumer, max_messages=1)
    finally:
        event.remove(engine, "before_cursor_execute", db_fault)
    assert claimed and failed and not consumer.commit.called
    with engine.connect() as connection:
        assert connection.execute(select(tasks.c.status)).scalar_one() == "running"
        assert connection.execute(select(machines.c.cpu_peak_percent)).scalar_one() is None


def test_db_checkpoint_failure_rolls_back_azure_fact_and_prevents_kafka_ack(setup, monkeypatch, capsys):
    from sqlalchemy.exc import IntegrityError

    engine, _, profile, _ = setup
    configure(setup)
    capsys.readouterr()
    plan(engine, A)
    task_id = store.due_tasks(engine, account_id=ACCOUNT)[0]["id"]
    install_azure_http(monkeypatch, profile, [A])
    with engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TRIGGER fail_done BEFORE UPDATE ON utilization_task
            WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT,'checkpoint unavailable'); END""")
    consumer = Mock()
    consumer.poll.return_value = {"partition": [SimpleNamespace(value={"task_id": task_id})]}
    with pytest.raises(IntegrityError, match="checkpoint unavailable"):
        runner.consume(engine, None, consumer, max_messages=1)
    assert not consumer.commit.called
    with engine.connect() as connection:
        assert connection.execute(select(machines.c.cpu_peak_percent, machines.c.memory_peak_percent)).one() == (None, None)
        assert connection.execute(select(tasks.c.status)).scalar_one() == "running"
