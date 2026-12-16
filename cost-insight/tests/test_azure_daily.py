"""Daily orchestration with real SQLite; only source/broker boundaries are replaced."""
import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine

from cost_insight.jobs import azure_daily as daily
from cost_insight.jobs import azure_daily_state as state_module
from cost_insight.jobs import cli
from cost_insight.utilization import azure, azure_queue
from cost_insight.utilization.schema import machines

DAY = "2026-12-14"
NOW = datetime(2026, 12, 17, 10, tzinfo=UTC)
SETTLED = {"day": "2026-12-12", "status": "settled", "committed": 2, "end_offset": 2}
PREFIX = f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/test/providers/microsoft.compute/virtualmachines/"


def profile():
    return {"account_id": azure.ACCOUNT_ID, "tenant_id": azure.TENANT_ID,
            "cloud": "AzureCloud", "credential": "workload_identity", "billing_timezone": "UTC",
            "billing_evidence_reference": "approved T-3", "metric_evidence_reference": "native FULL", "replay_days": 3}


def inventory(day=DAY):
    return {"account_id": azure.ACCOUNT_ID, "usage_date": day, "selected_source_dates": [day],
            "source_snapshots": {"table": azure.BILLING_TABLE}, "instances": [
                {"region": "westus3", "machine_id": PREFIX + name, "resource_class": "azure_vm",
                 "billed_minutes": None, "memory_supported": True} for name in ("a", "b")]}


def message(instance, day=DAY):
    return azure_queue.validate_message({"account_id": azure.ACCOUNT_ID, "usage_date": day,
                                          "retry": 0, "recompute": False, **instance})


class API:
    namespace = "apps"

    def __init__(self):
        self.cm = {"metadata": {"name": state_module.NAME, "uid": "cm-1", "resourceVersion": "1"}, "data": {}}
        self.calls = []
        self.conflicts = 0
        self.patch_error = None
        self.mutate = None

    def _request(self, method, path, payload=None, **kwargs):
        assert path == state_module.PATH
        self.calls.append((method, copy.deepcopy(payload)))
        if method == "PATCH":
            assert kwargs == {"content_type": "application/merge-patch+json"}
            if self.patch_error:
                raise self.patch_error
            if self.conflicts:
                self.conflicts -= 1
                self.cm["metadata"]["resourceVersion"] = str(int(self.cm["metadata"]["resourceVersion"]) + 1)
                if self.mutate:
                    self.mutate(self.cm)
                raise ValueError("Kubernetes PATCH failed: HTTP 409")
            assert payload["metadata"]["resourceVersion"] == self.cm["metadata"]["resourceVersion"]
            self.cm["data"].update(payload["data"])
            self.cm["metadata"]["resourceVersion"] = str(int(self.cm["metadata"]["resourceVersion"]) + 1)
        assert method in ("GET", "PATCH")
        return copy.deepcopy(self.cm)


class Broker:
    def __init__(self):
        self.begin, self.committed, self.end = 0, None, 0
        self.messages = []
        self.closed = []
        self.fail_after = None
        self.snapshots = 0
        self.snapshot_hook = None

    def snapshot(self, consumer):
        self.snapshots += 1
        if self.snapshot_hook:
            self.snapshot_hook(self)
        return {"begin": self.begin, "committed": self.committed, "end": self.end}

    def consumer(self):
        consumer = SimpleNamespace()
        consumer.close = lambda: self.closed.append(consumer)
        return consumer

    def producer(self):
        return SimpleNamespace(publish=self.publish, close=lambda: None, topic=daily.TOPIC)

    def publish(self, value, *, key):
        if self.fail_after is not None and len(self.messages) >= self.fail_after:
            raise TimeoutError("PRIVATE-CREDENTIAL")
        self.messages.append(copy.deepcopy(value))
        self.end += 1


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("POD_UID", "pod-one")
    monkeypatch.setenv("UTILIZATION_KAFKA_TOPIC", daily.TOPIC)
    monkeypatch.setenv("UTILIZATION_KAFKA_GROUP", daily.GROUP)
    engine = create_engine(f"sqlite:///{tmp_path}/daily.db")
    machines.create(engine)
    api, broker = API(), Broker()
    monkeypatch.setattr(daily, "broker_snapshot", broker.snapshot)
    monkeypatch.setattr(daily.transport, "consumer", broker.consumer)
    monkeypatch.setattr(daily.transport, "Producer", broker.producer)
    monkeypatch.setattr(azure, "fetch_inventory", lambda day, p, **kw: inventory(str(day)))
    monkeypatch.setattr(daily.time, "sleep", lambda _: None)
    yield SimpleNamespace(engine=engine, api=api, broker=broker, state=state_module.DailyState(api))
    engine.dispose()


def run(setup, phase, **kwargs):
    return daily.run_daily(setup.engine, phase=phase, profile=kwargs.pop("profile", profile()),
                           client=setup.api, now=kwargs.pop("now", NOW), **kwargs)


def save(engine, item, *, day=DAY, cpu=10, memory=20):
    values = {"cpu_avg_percent": cpu, "cpu_peak_percent": cpu,
              "memory_avg_percent": memory, "memory_peak_percent": memory}
    reader = SimpleNamespace(daily=lambda *args: {item["machine_id"]: values})
    try:
        azure_queue.handle_message(engine, message(item, day), reader, now=NOW, replay_days=3)
    except azure_queue.MissingMetrics:
        pass


def originals_stub(setup, monkeypatch, *, retry=False, bypass=False):
    from cost_insight.utilization import azure_parallel

    def originals(engine, factory, consumer, producer, **kwargs):
        pub = setup.state.current()
        assert pub["status"] == "draining"
        assert kwargs["start_offset"] == (0 if setup.broker.committed is None else setup.broker.committed)
        assert kwargs["replay_days"] == 3 and kwargs["count"] == 2
        retry_keys = []
        for index, item in enumerate(inventory()["instances"]):
            if retry and index == 1:
                retry_keys.append(item["region"] + "|" + item["machine_id"])
                producer.publish({**message(item), "retry": 1}, key=b"key")
            else:
                save(engine, item)
        setup.broker.committed = pub["end_offset"]
        return {"processed": 2, "done": 2 - int(retry), "retry": int(retry), "bypass": 0,
                "rows_inserted": 2 - int(retry), "db_errors": 0, "consecutive_db_errors": 0,
                "retry_keys": retry_keys, "retry_key_sha256": daily.identity_hash(retry_keys),
                "input_key_sha256": pub["key_sha256"]}

    def tail(engine, observed, consumer, producer, **kwargs):
        assert setup.broker.closed  # Original consumer disposed before fresh tail.
        assert kwargs["start_offset"] == 2 and kwargs["replay_days"] == 3
        item = inventory()["instances"][1]
        if bypass:
            kwargs["record_bypass"]({"day": DAY, "account_id": azure.ACCOUNT_ID, **item,
                                      "reason": "missing_metrics", "attempts": 4, "retry": 3,
                                      "phase": "handle_message", "elapsed_ms": 12})
        else:
            save(engine, item)
        setup.broker.committed += 1
        return {"processed": 1, "done": int(not bypass), "retry": 0, "bypass": int(bypass),
                "rows_inserted": int(not bypass), "db_errors": 0, "consecutive_db_errors": 0}

    monkeypatch.setattr(azure_parallel, "run_originals", originals)
    monkeypatch.setattr(azure_parallel, "retry_tail", tail)
    native = SimpleNamespace(close=Mock())
    monkeypatch.setattr(azure, "AzureReader", lambda _: native)
    monkeypatch.setattr(azure_parallel, "ObservedReader", lambda reader: SimpleNamespace(reader=reader))
    return native


def test_first_day_without_commit_and_fill_only(setup, monkeypatch):
    item = inventory()["instances"][0]
    save(setup.engine, item, cpu=7, memory=None)
    before = daily.read_rows(setup.engine, DAY)[0]
    published = run(setup, "publish")
    assert published["start_committed"] is None and published["start_offset"] == 0
    assert len(setup.broker.messages) == 2 and not any(m["recompute"] for m in setup.broker.messages)
    originals_stub(setup, monkeypatch)
    result = run(setup, "drain")
    after = daily.read_rows(setup.engine, DAY)[0]
    assert after["cpu_percent_sum"] == before["cpu_percent_sum"] == 7
    assert after["memory_percent_sum"] == 20
    assert result["status"] == "settled" and result["committed"] == result["end_offset"] == 2
    assert result["sql_final"]["coverage_state"] == "complete"
    assert len(setup.broker.closed) == len({id(c) for c in setup.broker.closed}) == 4
    assert set(setup.api.cm["data"]) == {"current.json"}


@pytest.mark.parametrize("bypass", [False, True])
def test_fresh_serial_tail_and_durable_redacted_bypass(setup, monkeypatch, bypass):
    run(setup, "publish")
    native = originals_stub(setup, monkeypatch, retry=True, bypass=bypass)
    result = run(setup, "drain")
    assert result["committed"] == result["end_offset"] == 3
    assert result["done"] == 2 - int(bypass)
    assert result["sql_final"]["missing_rows"] == int(bypass)
    assert result["sql_final"]["coverage_state"] == ("incomplete" if bypass else "complete")
    native.close.assert_called_once()
    assert len(setup.broker.closed) == 5
    raw = json.dumps(setup.api.cm)
    assert PREFIX not in raw and "PRIVATE" not in raw


@pytest.mark.parametrize("target,missed", [("2026-12-15", 0), ("2026-12-16", 1), ("2026-12-17", 2)])
def test_retention_and_rollover_after_missed_schedule(setup, monkeypatch, capsys, target, missed):
    run(setup, "publish")
    originals_stub(setup, monkeypatch)
    run(setup, "drain")
    previous = setup.state.current()
    setup.broker.begin = 2
    assert capsys.readouterr().out == ""  # First execution cannot infer history.
    now = datetime(2026, 12, int(target[-2:]) + 3, 10, tzinfo=UTC)
    result = run(setup, "publish", now=now)
    assert result["day"] == target and result["start_offset"] == 2
    assert setup.broker.committed == 2 and setup.broker.end == 4
    assert [m["usage_date"] for m in setup.broker.messages] == [DAY, DAY, target, target]
    assert json.loads(setup.api.cm["data"]["recent.json"]) == previous
    assert len(setup.api.cm["data"]) == 2
    output = capsys.readouterr().out
    if missed:
        assert json.loads(output) == {"event": "azure_daily_gap", "previous_day": DAY,
                                      "day": target, "missed_days": missed}
        assert type(json.loads(output)["missed_days"]) is int
        assert PREFIX not in output and "PRIVATE" not in output
    else:
        assert output == ""


@pytest.mark.parametrize("now,expected", [
    (datetime(2027, 1, 1, 10, tzinfo=UTC), "2026-12-29"),
    (datetime(2028, 3, 3, 10, tzinfo=UTC), "2028-02-29"),
    (datetime(2026, 3, 1, 10, tzinfo=UTC), "2026-02-26"),
])
def test_target_month_year_leap(now, expected):
    assert daily.target_day(now) == expected


@pytest.mark.parametrize("now", [datetime(2026, 12, 17, 9, 59, tzinfo=UTC), NOW.replace(tzinfo=None)])
def test_clock_refuses_early_or_naive(now):
    with pytest.raises(ValueError):
        daily.target_day(now)


@pytest.mark.parametrize("mutation", [
    {"replay_days": 2}, {"billing_timezone": None}, {"account_id": "other"}, {"credential": "cli"},
])
def test_invalid_profile_before_effects(setup, mutation):
    with pytest.raises(ValueError):
        run(setup, "publish", profile={**profile(), **mutation})
    assert setup.api.calls == [] and setup.broker.messages == []


def test_phase_and_runtime_checks(setup, monkeypatch):
    import kafka

    with pytest.raises(ValueError):
        run(setup, "bad")
    monkeypatch.setattr(kafka, "__version__", "2.3.0")
    with pytest.raises(ValueError, match="2.2.3"):
        run(setup, "publish")
    monkeypatch.setattr(kafka, "__version__", "2.2.3")
    monkeypatch.setenv("UTILIZATION_KAFKA_TOPIC", "azure-old")
    with pytest.raises(ValueError, match="dedicated"):
        run(setup, "publish")
    assert setup.api.calls == []


@pytest.mark.parametrize("uncertain_claim", [False, True])
def test_uncertain_publication_cannot_restart_or_consume(setup, monkeypatch, uncertain_claim):
    setup.broker.fail_after = 1
    if uncertain_claim:
        original = setup.api._request
        def request(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "PATCH":
                raise TimeoutError("claim applied but response lost")
            return result
        monkeypatch.setattr(setup.api, "_request", request)
    fetch = Mock(return_value=inventory())
    monkeypatch.setattr(azure, "fetch_inventory", fetch)
    with pytest.raises(TimeoutError):
        run(setup, "publish")
    assert setup.state.current()["status"] == "publishing"
    assert len(setup.broker.messages) == int(not uncertain_claim)
    for phase, now in (("publish", NOW), ("drain", NOW), ("publish", datetime(2026, 12, 18, 10, tzinfo=UTC))):
        with pytest.raises(ValueError):
            run(setup, phase, now=now)
    fetch.assert_called_once()
    assert len(setup.broker.messages) == int(not uncertain_claim)
    assert sum(m == "PATCH" for m, _ in setup.api.calls) == 1


@pytest.mark.parametrize("previous", [None, SETTLED])
@pytest.mark.parametrize("committed,end,begin", [(None, 1, 0), (0, 1, 0), (5, 5, 3), (2, 3, 0)])
def test_unadopted_queue_rejected(setup, monkeypatch, committed, end, begin, previous):
    if previous:
        setup.api.cm["data"]["current.json"] = json.dumps(previous)
    setup.broker.committed, setup.broker.end, setup.broker.begin = committed, end, begin
    fetch = Mock()
    monkeypatch.setattr(azure, "fetch_inventory", fetch)
    with pytest.raises(ValueError):
        run(setup, "publish")
    assert setup.state.current() == previous
    fetch.assert_not_called()


@pytest.mark.parametrize("previous", [None, SETTLED])
def test_no_publication_waits_bounded_then_stops(setup, monkeypatch, previous):
    if previous:
        setup.api.cm["data"]["current.json"] = json.dumps(previous)
    before = copy.deepcopy(setup.api.cm)
    sleeps = Mock()
    monkeypatch.setattr(daily.time, "sleep", sleeps)
    with pytest.raises(ValueError, match="same-day"):
        run(setup, "drain")
    assert sleeps.call_count == 130 and not setup.broker.messages
    assert setup.api.cm == before and setup.broker.snapshots == 0


def test_publication_wait_covers_delayed_schedule_and_publish(setup, monkeypatch):
    clock = [0]
    stages = [None, {"day": "2026-12-10", "status": "settled", "end_offset": 2, "committed": 2},
              {"day": DAY, "status": "publishing"}, {"day": DAY, "status": "published"}]
    state = SimpleNamespace(current=lambda: stages[min(int(clock[0] // 30), 3)])
    monkeypatch.setattr(daily.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(daily.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    assert daily.publication_for_day(state, DAY) == stages[3]
    assert clock[0] == 90 and setup.api.calls == []


def test_publication_wait_total_deadline_and_fast_fail(setup, monkeypatch):
    clock = [0]
    monkeypatch.setattr(daily.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(daily.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    with pytest.raises(ValueError, match="same-day"):
        daily.publication_for_day(SimpleNamespace(current=lambda: None), DAY)
    assert clock[0] == 3900 and setup.api.calls == [] and not setup.broker.messages
    for current in ({"day": "2026-12-15", "status": "settled", "end_offset": 2, "committed": 2},
                    {"day": DAY, "status": "draining"}, {"day": DAY, "status": "settled"},
                    {"day": "2026-12-13", "status": "publishing"}):
        before = clock[0]
        with pytest.raises(ValueError):
            daily.publication_for_day(SimpleNamespace(current=lambda value=current: value), DAY)
        assert clock[0] == before
    def no_access():
        raise PermissionError("no ConfigMap permission")
    with pytest.raises(PermissionError):
        daily.publication_for_day(SimpleNamespace(current=no_access), DAY)


def test_reentrant_publish_and_drain_have_only_one_owner(setup, monkeypatch):
    fetch = Mock(return_value=inventory())
    def discovered(*args, **kwargs):
        fetch.side_effect = None
        assert run(setup, "publish")["status"] == "published"
        return inventory()
    fetch.side_effect = discovered
    monkeypatch.setattr(azure, "fetch_inventory", fetch)
    with pytest.raises(ValueError, match="baseline"):
        run(setup, "publish")
    assert fetch.call_count == 2 and len(setup.broker.messages) == 2
    assert sum(m == "PATCH" for m, _ in setup.api.calls) == 2  # Winner's claim + finish.
    with pytest.raises(ValueError):
        run(setup, "publish")
    assert fetch.call_count == 2
    setup.state.claim_drain(DAY, setup.state.current())
    with pytest.raises(ValueError):
        run(setup, "drain")


@pytest.mark.parametrize("mutation", [
    lambda s: s.update(account_id="wrong"),
    lambda s: s.update(usage_date="2026-12-13"),
    lambda s: s.update(selected_source_dates=[]),
    lambda s: s["source_snapshots"].update(table="private"),
    lambda s: s["instances"][0].update(billed_minutes=10),
    lambda s: s["instances"][0].update(memory_supported=False),
    lambda s: s.update(instances=[]),
    lambda s: s["instances"].append(copy.deepcopy(s["instances"][0])),
    lambda s: s["instances"][1].update(machine_id="invalid"),
])
def test_invalid_inventory_leaves_no_claim_or_publish(setup, monkeypatch, mutation):
    snapshot = inventory()
    mutation(snapshot)
    monkeypatch.setattr(azure, "fetch_inventory", lambda *args, **kwargs: snapshot)
    with pytest.raises(ValueError):
        run(setup, "publish")
    assert setup.state.current() is None and not setup.broker.messages


@pytest.mark.parametrize("with_history", [False, True])
@pytest.mark.parametrize("owner,name", [(azure, "fetch_inventory"), (daily, "read_rows"), (daily.transport, "Producer")])
@pytest.mark.parametrize("retry_now,expected_day", [
    (datetime(2026, 12, 18, 10, tzinfo=UTC), "2026-12-15"), (datetime(2026, 12, 19, 10, tzinfo=UTC), "2026-12-16"),
])
def test_preclaim_timeout_does_not_block_retry(setup, monkeypatch, with_history, owner, name, retry_now, expected_day):
    if with_history:
        run(setup, "publish")
        originals_stub(setup, monkeypatch)
        run(setup, "drain")
    before = copy.deepcopy(setup.api.cm)
    messages = copy.deepcopy(setup.broker.messages)
    original = getattr(owner, name)
    monkeypatch.setattr(owner, name, Mock(side_effect=TimeoutError("PRIVATE-preclaim-timeout")))
    with pytest.raises(TimeoutError):
        run(setup, "publish", now=datetime(2026, 12, 18, 10, tzinfo=UTC))
    assert setup.api.cm == before and setup.broker.messages == messages
    monkeypatch.setattr(owner, name, original)
    result = run(setup, "publish", now=retry_now)
    assert result["day"] == expected_day and result["status"] == "published"
    if with_history:
        assert json.loads(setup.api.cm["data"]["recent.json"]) == json.loads(before["data"]["current.json"])


def test_publish_hook_runs_once_after_validation_before_send():
    events = []
    producer = SimpleNamespace(publish=lambda *a, **kw: events.append("send"))
    assert azure_queue.publish_day(inventory(), producer, before_publish=lambda: events.append("claim")) == 2
    assert events == ["claim", "send", "send"]


def test_foreign_sql_not_admitted(setup):
    save(setup.engine, {**inventory()["instances"][0], "machine_id": PREFIX + "extra"})
    with pytest.raises(ValueError, match="outside billing"):
        run(setup, "publish")
    assert not setup.broker.messages


def test_exact_broker_and_count_on_publication(setup, monkeypatch):
    def short_publication(*args, before_publish=None, **kwargs):
        before_publish()
        return 1
    monkeypatch.setattr(azure_queue, "publish_day", short_publication)
    setup.broker.snapshot_hook = lambda broker: setattr(broker, "end", 1) if broker.snapshots == 3 else None
    with pytest.raises(ValueError, match="count mismatch"):
        run(setup, "publish")
    assert setup.state.current()["status"] == "publishing"


def test_drain_bad_publication_and_changed_queue(setup):
    run(setup, "publish")
    setup.broker.end += 1
    with pytest.raises(ValueError, match="baseline"):
        run(setup, "drain")
    setup.broker.end -= 1
    current = setup.state.current()
    current["published"] = 1
    setup.api.cm["data"]["current.json"] = json.dumps(current)
    with pytest.raises(ValueError, match="publication evidence"):
        run(setup, "drain")


def test_noninitial_missing_commit_and_wrong_start_rejected(setup):
    run(setup, "publish")
    setup.api.cm["data"]["recent.json"] = json.dumps({"day": "2026-12-13", "status": "settled"})
    with pytest.raises(ValueError, match="noninitial"):
        run(setup, "drain")
    del setup.api.cm["data"]["recent.json"]
    pub = setup.state.current()
    pub.update(start_offset=1, end_offset=3)
    setup.api.cm["data"]["current.json"] = json.dumps(pub)
    setup.broker.end = 3
    with pytest.raises(ValueError, match="start offset"):
        run(setup, "drain")


@pytest.mark.parametrize("kind", ["invalid", "unsettled", "sql-counter"])
def test_failed_tail_or_final_reconciliation_retains_uncertain_claim(setup, monkeypatch, kind):
    from cost_insight.utilization import azure_parallel

    run(setup, "publish")
    native = originals_stub(setup, monkeypatch, retry=True)
    tail = azure_parallel.retry_tail
    if kind == "invalid":
        monkeypatch.setattr(azure_parallel, "retry_tail", lambda *a, **k: {})
    elif kind == "unsettled":
        def failed_tail(*args, **kwargs):
            result = tail(*args, **kwargs)
            result.update(done=0, retry=1)
            setup.broker.end += 1
            return result
        monkeypatch.setattr(azure_parallel, "retry_tail", failed_tail)
    else:
        real_verify = daily.verify_final
        monkeypatch.setattr(daily, "verify_final", lambda *a: {**real_verify(*a), "success": 0})
    with pytest.raises(ValueError):
        run(setup, "drain")
    assert setup.state.current()["status"] == "draining"
    native.close.assert_called_once()
    with pytest.raises(ValueError):
        run(setup, "drain")


def test_sql_cap(setup, monkeypatch):
    for item in inventory()["instances"]:
        save(setup.engine, item)
    monkeypatch.setattr(azure, "MAX_CANDIDATES", 1)
    with pytest.raises(ValueError, match="cap exceeded"):
        daily.read_rows(setup.engine, DAY)


def test_original_result_validation():
    pub = {"candidates": 1, "key_sha256": "a" * 64}
    good = {**{k: 0 for k in daily.COUNTERS}, "processed": 1, "done": 1,
            "retry_keys": [], "input_key_sha256": pub["key_sha256"],
            "retry_key_sha256": daily.identity_hash([])}
    daily.validate_originals(good, pub)
    for updates in ({"done": True}, {"retry_keys": None}, {"retry_keys": [1]}, {"bypass": 1},
                    {"consecutive_db_errors": 5}, {"input_key_sha256": "wrong"},
                    {"retry_key_sha256": "wrong"}, {"retry": 1, "done": 0},
                    {"processed": 0}, {"retry_keys": ["x", "x"]}):
        with pytest.raises(ValueError):
            daily.validate_originals({**good, **updates}, pub)


def test_sql_scope_and_final_accounting(setup):
    for item in inventory()["instances"]:
        save(setup.engine, item)
    run(setup, "publish")
    rows = daily.read_rows(setup.engine, DAY)
    publication = setup.state.current()
    assert daily.verify_final(rows, rows, {}, DAY, publication)["success"] == 2
    assert daily.read_rows(setup.engine, "2026-12-13") == []
    for changed in (rows[:1], [rows[0], rows[0]], [{**rows[0], "cluster_id": "bad"}],
                    [{**rows[0], "cpu_peak_percent": None}], [{**rows[0], "cpu_percent_sum": 101}],
                    [{**rows[0], "cpu_percent_sum": None}], [{**rows[0], "cpu_peak_percent": float("nan")} ]):
        with pytest.raises(ValueError):
            daily.verify_final(changed, rows, {}, DAY, publication)
    altered = copy.deepcopy(rows)
    altered[0]["cpu_percent_sum"] = 9
    with pytest.raises(ValueError, match="valid daily metrics"):
        daily.verify_final(altered, rows, {}, DAY, publication)
    with pytest.raises(ValueError, match="identities"):
        daily.verify_final([], [], {}, DAY, publication)


def test_cli_only_product_options_and_sanitized_failure(setup, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["azure-utilization-daily", "--phase", "publish", "--profile", "/run/config/azure-profile.json"])
    assert args.phase == "publish"
    for extra in ("--usage-day", "--recompute", "--replay-days"):
        with pytest.raises(SystemExit):
            parser.parse_args(["azure-utilization-daily", "--phase", "publish", "--profile", "x", extra])
    monkeypatch.setattr(cli, "get_settings", Mock(side_effect=ValueError("PRIVATE-CREDENTIAL")))
    assert cli.main(["azure-utilization-daily", "--phase", "publish", "--profile", "x"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out == {"event": "azure_daily_stopped", "phase": "publish", "error_type": "ValueError"}


def test_cli_success_disposes_engine(setup, monkeypatch, capsys):
    from cost_insight.jobs import retry_failed_warehouse_jobs

    monkeypatch.setattr(cli, "get_settings", lambda **kwargs: SimpleNamespace(log_level="WARNING"))
    monkeypatch.setattr(cli, "configure_logging", lambda _: None)
    engine = SimpleNamespace(dispose=Mock())
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)
    monkeypatch.setattr(azure, "load_profile", lambda _: profile())
    monkeypatch.setattr(retry_failed_warehouse_jobs, "KubernetesAPI", lambda: setup.api)
    monkeypatch.setattr(daily, "run_daily", lambda *a, **kw: {"day": DAY, "status": "settled"})
    assert cli.main(["azure-utilization-daily", "--phase", "drain", "--profile", "x"]) == 0
    assert json.loads(capsys.readouterr().out)["event"] == "azure_daily_complete"
    engine.dispose.assert_called_once()
