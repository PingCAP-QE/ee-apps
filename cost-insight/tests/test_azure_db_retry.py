"""Public Azure store seams with real SQLite writes and transport-boundary faults."""
from datetime import UTC, datetime, timedelta

import pytest
from pymysql.err import OperationalError as DriverError
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError

from cost_insight.utilization import azure, policy, store
from cost_insight.utilization.schema import machines, metadata, tasks
from test_azure_utilization import profile

VALUES = {"cpu_avg_percent": 2.0, "cpu_peak_percent": 6.0,
          "memory_avg_percent": 12.0, "memory_peak_percent": 14.0}
MACHINE = (f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/offline/"
           "providers/microsoft.compute/virtualmachines/a")
NOW = datetime(2026, 12, 9, tzinfo=UTC).replace(tzinfo=None)
DAY = policy.usage_date(NOW) - timedelta(days=2)


class FaultEngine:
    """Connection adapter: ACK loss really commits; pre-commit loss really rolls back."""

    def __init__(self, engine, *, phase="after_commit", code=2013, failures=1, after_fault=None,
                 rollback_error=False, message="synthetic transport fault", skip_commits=0):
        self.engine, self.phase, self.code = engine, phase, code
        self.remaining, self.fired = failures, 0
        self.after_fault, self.rollback_error = after_fault, rollback_error
        self.message, self.skip_commits = message, skip_commits

    def fault(self):
        self.remaining -= 1
        self.fired += 1
        raise OperationalError(None, None, DriverError(self.code, self.message),
                               connection_invalidated=True)

    def connect(self):
        owner = self

        class Context:
            def __enter__(self):
                if owner.phase == "connect" and owner.remaining:
                    owner.fault()
                self.context = owner.engine.connect()
                connection = self.context.__enter__()
                self.connection = connection
                self.wrote = False
                context = self

                class Proxy:
                    def __getattr__(self, name):
                        return getattr(connection, name)

                    def execute(self, *args, **kwargs):
                        sql = str(args[0]).lstrip().upper()
                        business_write = sql.startswith(("UPDATE ", "DELETE ", "INSERT ")) and not (
                            sql.startswith("INSERT INTO COST_JOB_STATE (JOB_NAME,WATERMARK_JSON)"))
                        if owner.remaining and (owner.phase == "read" or (
                            owner.phase == "write" and business_write
                        )):
                            owner.fault()
                        result = connection.execute(*args, **kwargs)
                        context.wrote |= business_write
                        if owner.remaining and owner.phase == "after_write" and business_write:
                            connection.commit()
                            owner.fault()
                        return result

                    def commit(self):
                        if owner.skip_commits:
                            owner.skip_commits -= 1
                            return connection.commit()
                        if context.wrote and owner.remaining and owner.phase in ("before_commit", "after_commit"):
                            if owner.phase == "after_commit":
                                connection.commit()
                            else:
                                connection.rollback()
                            if owner.after_fault:
                                owner.after_fault()
                            owner.fault()
                        return connection.commit()

                    def rollback(self):
                        connection.rollback()
                        if owner.rollback_error:
                            raise RuntimeError("synthetic rollback failed")

                return Proxy()

            def __exit__(self, *args):
                return self.context.__exit__(*args)

        return Context()


class ProofBoundary:
    """External SQL boundary: advance an offline clock or delay the first AFTER SELECT."""

    def __init__(self, engine, on_proof, *, clock=None, clock_reads_before_proof=2):
        assert clock is None or engine.dialect.name == "sqlite"
        self.engine, self.on_proof, self.clock = engine, on_proof, clock
        self.clock_reads_before_proof = clock_reads_before_proof
        self.clock_reads, self.wrote, self.fired = 0, False, False

    def before(self, connection, cursor, statement, parameters, context, many):
        sql = statement.strip().upper()
        is_clock = sql in ("SELECT CURRENT_TIMESTAMP", "SELECT UTC_TIMESTAMP(6)")
        if is_clock:
            self.clock_reads += 1
        elif sql.startswith("SELECT") and self.wrote and self.clock_reads >= self.clock_reads_before_proof and not self.fired:
            self.fired = True
            self.on_proof()
        if sql.startswith(("UPDATE UTILIZATION_TASK ", "UPDATE COST_JOB_STATE", "INSERT INTO MACHINE_UTILIZATION_DAILY")):
            self.wrote = True
        if is_clock and self.clock is not None:
            return "SELECT ?", (self.clock[0].isoformat(),)
        return statement, parameters

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self.before, retval=True)
        return self

    def __exit__(self, *args):
        event.remove(self.engine, "before_cursor_execute", self.before)


@pytest.fixture(autouse=True)
def no_backoff_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TABLE cost_job_state(job_name TEXT PRIMARY KEY, watermark_json JSON,
            last_started_at DATETIME, last_succeeded_at DATETIME, last_status TEXT, last_error TEXT,
            updated_at DATETIME)""")
    yield engine
    engine.dispose()


def configured(engine, *, now=NOW):
    day = policy.usage_date(now) - timedelta(days=2)
    p = profile(billing_timezone="Asia/Shanghai", replay_days=2,
                billing_evidence_reference="offline fixture; not real timezone evidence")
    store.configure_azure(engine, p, start_date=day, enabled=True, now=now)
    snapshot = {"account_id": azure.ACCOUNT_ID, "usage_date": str(day), "instances": [
        {"region": "westus3", "machine_id": MACHINE, "resource_class": "azure_vm",
         "memory_supported": True, "billed_minutes": None}]}
    return day, p, snapshot


def planned(engine, *, now=NOW):
    day, p, snapshot = configured(engine, now=now)
    token = store.begin_azure_plan(engine, day, profile=p, now=now)
    store.plan_azure_day(engine, day, snapshot, token, now=now)
    refs, _ = store.machine_backfill_tasks(engine, [day], now=now, account_id=azure.ACCOUNT_ID)
    return day, refs[0]


@pytest.mark.parametrize("action", ["configure", "begin", "release", "publish", "complete", "partial", "fail"])
def test_azure_mutations_recover_the_original_acknowledged_result(db, action):
    day, p, snapshot = configured(db)
    faulty = FaultEngine(db)
    if action == "configure":
        result = store.configure_azure(faulty, p, start_date=day, enabled=False, now=NOW)
        assert result == store.load_azure_state(db) and result["enabled"] is False
    elif action in ("begin", "release", "publish"):
        token = store.begin_azure_plan(faulty if action == "begin" else db, day, now=NOW)
        if action == "begin":
            assert store.load_azure_state(db)["planning"][str(day)]["token"] == token
        elif action == "release":
            assert store.release_azure_plan(faulty, day, token) is True
            assert store.load_azure_state(db)["planning"] == {}
        else:
            assert store.plan_azure_day(faulty, day, snapshot, token, now=NOW) == {
                "usage_date": str(day), "candidates": 1, "planned": 1}
            assert store.load_azure_state(db)["days"][str(day)]["candidates"] == 1
    else:
        _, task_id = planned(db)
        claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
        if action == "fail":
            assert store.fail_task(faulty, task_id, claimed["lease_token"], now=NOW,
                                   account_id=azure.ACCOUNT_ID) is True
        else:
            values = VALUES if action == "complete" else {
                **VALUES, "memory_avg_percent": None, "memory_peak_percent": None}
            assert store.complete_task(faulty, task_id, claimed["lease_token"], values,
                now=NOW, account_id=azure.ACCOUNT_ID) == (True if action == "complete" else "retry")
        _, statuses = store.machine_backfill_tasks(db, [day], now=NOW, account_id=azure.ACCOUNT_ID)
        assert statuses == {"done" if action == "complete" else "retry": 1}
    assert faulty.fired == 1


def test_incompatible_or_oversized_native_group_cannot_take_leases(db):
    day, _, snapshot = configured(db)
    snapshot['instances'].append({**snapshot['instances'][0], 'region': 'japaneast', 'machine_id': MACHINE + '2'})
    store.plan_azure_day(db, day, snapshot, store.begin_azure_plan(db, day, now=NOW), now=NOW)
    refs = store.azure_day_progress(db, day, now=NOW)['task_ids']
    for group in (refs, refs * 2):
        with pytest.raises(ValueError):
            store.claim_azure_tasks(db, group, now=NOW)
        assert store.azure_day_progress(db, day, now=NOW)['checkpoint_counts'] == {'pending': 2}


@pytest.mark.parametrize("reference", [
    "not-a-checkpoint-ref", "", "a" * 63, "a" * 65, "A" * 64, "g" * 64,
    "a" * 63 + "\n", None, 1, b"a" * 64, [],
])
def test_malformed_native_reference_cannot_take_sibling_lease(db, reference):
    day, task_id = planned(db)
    with pytest.raises(ValueError, match="reference"):
        store.claim_azure_tasks(db, [task_id, reference], now=NOW)
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"pending": 1}


def test_day_progress_is_full_population_and_preserves_missing_vs_zero(db):
    day, task_id = planned(db)
    initial = store.azure_day_progress(db, day, now=NOW)
    assert initial["candidates"] == 1 and initial["task_ids"] == [task_id]
    assert initial["task_states"] == {task_id: "pending"}
    assert initial["checkpoint_counts"] == {"pending": 1}
    assert (initial["cpu_measured"], initial["memory_measured"], initial["memory_supported"]) == (0, 0, 1)
    assert initial["enabled"] is True and initial["provider_contract"] == azure.CONTRACT
    assert initial["lease_epoch"] == store.load_azure_state(db)["lease_epoch"]
    detail = initial["task_details"][task_id]
    assert detail == {"status": "pending", "region": "westus3", "machine_id": MACHINE,
                      "resource_class": "azure_vm", "memory_supported": True,
                      "cpu_avg_percent": None, "cpu_peak_percent": None,
                      "memory_avg_percent": None, "memory_peak_percent": None}
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert store.complete_task(db, task_id, claimed["lease_token"], {
        **VALUES, "cpu_avg_percent": 0, "cpu_peak_percent": 0,
        "memory_avg_percent": None, "memory_peak_percent": None},
        now=NOW, account_id=azure.ACCOUNT_ID) == "retry"
    progress = store.azure_day_progress(db, day, now=NOW)
    assert (progress["cpu_measured"], progress["memory_measured"]) == (1, 0)
    assert progress["task_details"][task_id]["cpu_avg_percent"] == 0
    assert progress["checkpoint_counts"] == {"retry": 1}


@pytest.mark.parametrize("seam", ["registry", "due", "backfill", "hints", "progress"])
@pytest.mark.parametrize("phase,code", [("connect", 2003), ("read", 2013)])
def test_public_reads_recover_transport_failure_without_changing_results(db, seam, phase, code):
    day, task_id = planned(db)
    faulty = FaultEngine(db, phase=phase, code=code, failures=2)
    def read(engine):
        if seam == "registry":
            return store.load_azure_state(engine)
        if seam == "due":
            return store.due_tasks(engine, now=NOW, account_id=azure.ACCOUNT_ID)
        if seam == "backfill":
            return store.machine_backfill_tasks(engine, [day], now=NOW, account_id=azure.ACCOUNT_ID)
        if seam == "hints":
            return store.task_hints(engine, [task_id])
        return store.azure_day_progress(engine, day, now=NOW)
    assert read(faulty) == read(db)
    assert faulty.fired == 2


@pytest.mark.parametrize("phase,code", [("connect", 2003), ("write", 2006), ("before_commit", 2013)])
def test_rolled_back_or_not_started_claim_can_retry_at_most_three_times(db, phase, code):
    _, task_id = planned(db)
    faulty = FaultEngine(db, phase=phase, code=code, failures=2)
    claimed = store.claim_task(faulty, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 2 and claimed["status"] == "running"
    assert claimed["deadline_at"] == policy.day_start(DAY) + timedelta(days=3)
    assert store.complete_task(db, task_id, claimed["lease_token"], VALUES, now=NOW,
                               account_id=azure.ACCOUNT_ID) is True


@pytest.mark.parametrize("phase", ["connect", "write", "before_commit"])
def test_retry_exhaustion_escapes_and_does_not_publish_or_extend_a_lease(db, phase):
    day, task_id = planned(db)
    faulty = FaultEngine(db, phase=phase, failures=20)
    with pytest.raises(OperationalError):
        store.claim_task(faulty, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 3
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"pending": 1}


@pytest.mark.parametrize("code,message", [(1045, "auth"), (1064, "syntax"), (1146, "table"),
    (1213, "deadlock"), (1205, "lock wait"), (2003, "connect code after business writes"),
    (2013, "read timed out"), (2006, "timeout")])
def test_permanent_or_timeout_failures_are_never_replayed(db, code, message):
    day, task_id = planned(db)
    faulty = FaultEngine(db, phase="before_commit", code=code, failures=20, message=message,
                         rollback_error=True)
    with pytest.raises(OperationalError) as error:
        store.claim_task(faulty, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert error.value.orig.args[0] == code and faulty.fired == 1
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"pending": 1}


@pytest.mark.parametrize("change", ["freeze", "billing", "owner"])
@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_unknown_changed_scope_stops_instead_of_restoring_old_owner_or_values(db, change, phase):
    day, task_id = planned(db)
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    def changed_scope():
        if change == "freeze":
            state = store.load_azure_state(db)
            store.configure_azure(db, state["profile"], start_date=day, enabled=False, now=NOW)
        elif change == "billing":
            # Independent external database writer, not a patched private collaborator.
            with db.begin() as connection:
                connection.execute(machines.update().values(cpu_sample_minutes=90, memory_sample_minutes=90))
        else:
            with db.begin() as connection:
                connection.execute(tasks.update().values(lease_token="unknown-owner"))
    faulty = FaultEngine(db, phase=phase, after_fault=changed_scope)
    with pytest.raises(store.AzureWriteUncertain, match="refusing replay"):
        store.complete_task(faulty, task_id, claimed["lease_token"], VALUES, now=NOW,
                            account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 1
    if change == "freeze":
        assert store.load_azure_state(db)["enabled"] is False
    else:
        with db.connect() as connection:
            if change == "billing":
                assert connection.execute(select(machines.c.cpu_sample_minutes)).scalar_one() == 90
            else:
                assert connection.execute(select(tasks.c.lease_token)).scalar_one() == "unknown-owner"


def test_write_committed_without_after_proof_is_uncertain_not_a_new_claim(db):
    _, task_id = planned(db)
    with pytest.raises(store.AzureWriteUncertain, match="refusing replay"):
        store.claim_task(FaultEngine(db, phase="after_write"), task_id, now=NOW,
                         account_id=azure.ACCOUNT_ID)
    assert store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID) is None


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_completion_retry_never_repeats_source_io(db, phase):
    from cost_insight.utilization import runner
    day, task_id = planned(db)
    class Reader:
        calls = 0
        def daily(self, *args):
            self.calls += 1
            return {MACHINE: VALUES}
    reader = Reader()
    faulty = FaultEngine(db, phase=phase, skip_commits=1)  # Claim succeeds; completion fails.
    assert runner.work_batch(faulty, None, [task_id], now=NOW, azure_reader=reader) == ["done"]
    assert reader.calls == 1 and faulty.fired == 1
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"done": 1}


@pytest.mark.parametrize("code,message", [(1045, "auth"), (1064, "syntax"), (1146, "table"),
    (2013, "read timeout"), (2003, "connect timed out")])
def test_read_permanent_errors_escape_without_retry(db, code, message):
    configured(db)
    faulty = FaultEngine(db, phase="read", code=code, failures=20, message=message)
    with pytest.raises(OperationalError):
        store.load_azure_state(faulty)
    assert faulty.fired == 1


def test_read_exhaustion_has_three_attempts(db):
    faulty = FaultEngine(db, phase="connect", code=2003, failures=20)
    with pytest.raises(OperationalError):
        store.load_azure_state(faulty)
    assert faulty.fired == 3


def test_readback_unavailable_is_uncertain_not_an_unowned_reclaim(db):
    _, task_id = planned(db)
    faulty = FaultEngine(db)
    def readback_unavailable():
        faulty.phase, faulty.remaining = "connect", 20
    faulty.after_fault = readback_unavailable
    with pytest.raises(store.AzureWriteUncertain, match="could not be reconciled"):
        store.claim_task(faulty, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 4  # One committed business write, three readback attempts.
    assert store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID) is None


def test_unrelated_day_changes_do_not_lose_a_proven_completion_result(db):
    day, task_id = planned(db)
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    def other_day():
        next_day = day + timedelta(days=1)
        token = store.begin_azure_plan(db, next_day, now=NOW + timedelta(days=1))
        assert token
    assert store.complete_task(FaultEngine(db, after_fault=other_day), task_id,
        claimed["lease_token"], VALUES, now=NOW, account_id=azure.ACCOUNT_ID) is True
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"done": 1}


def test_retried_completion_freezes_the_callers_values(db):
    day, task_id = planned(db)
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    values = dict(VALUES)
    assert store.complete_task(FaultEngine(db, phase="before_commit", after_fault=lambda: values.clear()),
        task_id, claimed["lease_token"], values, now=NOW, account_id=azure.ACCOUNT_ID) is True
    assert store.azure_day_progress(db, day, now=NOW)["task_details"][task_id]["cpu_avg_percent"] == 2


def test_aws_writes_still_escape_instead_of_automatically_replaying(db):
    from cost_insight.utilization import aws
    with db.begin() as connection:
        connection.execute(tasks.insert().values(id="aws-fixture", account_id=aws.ACCOUNT_ID,
            kind="machine", payload_json={"region": "us-east-1", "cluster_id": "", "machine_id": "i-a",
                "resource_class": "ec2", "contract_version": store.EC2_CONTRACT},
            window_start=policy.day_start(DAY), window_end=policy.day_start(DAY + timedelta(days=1)),
            deadline_at=NOW + timedelta(days=300), due_at=NOW, status="pending"))
    faulty = FaultEngine(db, phase="before_commit", failures=20, rollback_error=True)
    with pytest.raises(OperationalError):
        store.claim_task(faulty, "aws-fixture", now=NOW, account_id=aws.ACCOUNT_ID)
    assert faulty.fired == 1


@pytest.mark.parametrize("corruption", ["empty", "fact_missing", "task_missing", "deadline", "payload",
    "done_missing", "bad_pair", "frozen", "before_start", "expired_day", "fact_identity", "task_identity"])
def test_day_progress_rejects_incomplete_or_fenced_populations(db, corruption):
    if corruption == "empty":
        configured(db)
    else:
        day, _ = planned(db)
        if corruption == "frozen":
            state = store.load_azure_state(db)
            store.configure_azure(db, state["profile"], start_date=day, enabled=False, now=NOW)
        elif corruption not in ("before_start", "expired_day"):
            with db.begin() as connection:
                if corruption == "fact_missing":
                    connection.execute(machines.delete())
                elif corruption == "task_missing":
                    connection.execute(tasks.delete())
                elif corruption == "deadline":
                    connection.execute(tasks.update().values(deadline_at=NOW + timedelta(days=10)))
                elif corruption == "payload":
                    connection.execute(tasks.update().values(payload_json={"memory_supported": True}))
                elif corruption == "done_missing":
                    connection.execute(tasks.update().values(status="done"))
                elif corruption == "bad_pair":
                    connection.execute(machines.update().values(cpu_percent_sum=20, cpu_peak_percent=10))
                elif corruption == "fact_identity":
                    connection.execute(machines.update().values(cluster_id="unexpected"))
                elif corruption == "task_identity":
                    connection.execute(tasks.update().values(id="unknown-id"))
    with pytest.raises(ValueError):
        store.azure_day_progress(db, DAY - timedelta(days=1) if corruption == "before_start" else DAY,
            now=NOW + timedelta(days=3) if corruption == "expired_day" else NOW)


def test_day_progress_rejects_a_valid_replay_day_before_the_configured_start(db):
    p = profile(billing_timezone="UTC", billing_evidence_reference="offline fixture only")
    store.configure_azure(db, p, start_date=DAY + timedelta(days=1), enabled=True, now=NOW)
    with pytest.raises(ValueError, match="precedes the configured start"):
        store.azure_day_progress(db, DAY, now=NOW)


def test_guarded_reconciliation_refuses_an_overbound_day_before_writing(db):
    day, _, _ = configured(db)
    with db.begin() as connection:
        connection.execute(machines.insert(), [{"account_id": azure.ACCOUNT_ID, "usage_date": day,
            "region": "westus3", "cluster_id": "", "machine_id": MACHINE + str(i), "resource_class": "azure_vm",
            "cpu_percent_sum": 0, "cpu_peak_percent": None, "cpu_sample_minutes": 0,
            "memory_percent_sum": 0, "memory_peak_percent": None, "memory_sample_minutes": 0}
            for i in range(5001)])
    with pytest.raises(ValueError, match="scope exceeds candidate bound"):
        store.begin_azure_plan(db, day, now=NOW)
    assert store.load_azure_state(db)["planning"] == {}


@pytest.mark.parametrize("extra_connect_failure", [False, True])
def test_freeze_after_readback_and_before_replay_cannot_be_silently_undone(db, monkeypatch, extra_connect_failure):
    day, p, _ = configured(db)
    original_epoch = store.load_azure_state(db)["lease_epoch"]
    frozen = []
    faulty = FaultEngine(db, phase="before_commit")
    def freeze_during_backoff(seconds):
        if not frozen:
            frozen.append(store.configure_azure(db, p, start_date=day, enabled=False, now=NOW))
            if extra_connect_failure:
                faulty.phase, faulty.code, faulty.remaining = "connect", 2003, 1
    monkeypatch.setattr("time.sleep", freeze_during_backoff)
    with pytest.raises(store.AzureWriteUncertain, match="refusing replay"):
        store.configure_azure(faulty, {**p, "metric_evidence_reference": "updated fixture evidence"},
                              start_date=day, enabled=True, now=NOW)
    assert len(frozen) == 1 and faulty.fired == (2 if extra_connect_failure else 1)
    durable = store.load_azure_state(db)
    assert durable["enabled"] is False and durable["lease_epoch"] != original_epoch


@pytest.mark.parametrize("change", ["billing", "owner"])
def test_task_scope_changes_after_readback_are_rejected_before_replay(db, monkeypatch, change):
    day, task_id = planned(db)
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    def change_during_backoff(seconds):
        with db.begin() as connection:
            if change == "billing":
                connection.execute(machines.update().values(cpu_sample_minutes=90, memory_sample_minutes=90))
            else:
                connection.execute(tasks.update().values(lease_token="new-owner"))
    monkeypatch.setattr("time.sleep", change_during_backoff)
    faulty = FaultEngine(db, phase="before_commit")
    with pytest.raises(store.AzureWriteUncertain, match="before retry; refusing replay"):
        store.complete_task(faulty, task_id, claimed["lease_token"], VALUES, now=NOW,
                            account_id=azure.ACCOUNT_ID)
    progress = store.azure_day_progress(db, day, now=NOW)
    assert progress["checkpoint_counts"] == {"running": 1} and progress["cpu_measured"] == 0
    assert faulty.fired == 1


def test_day_progress_keeps_explicitly_unsupported_memory_na(db):
    day, _, snapshot = configured(db)
    snapshot["instances"][0]["memory_supported"] = False
    token = store.begin_azure_plan(db, day, now=NOW)
    store.plan_azure_day(db, day, snapshot, token, now=NOW)
    task_id = store.azure_day_progress(db, day, now=NOW)["task_ids"][0]
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert store.complete_task(db, task_id, claimed["lease_token"], {
        **VALUES, "memory_avg_percent": None, "memory_peak_percent": None},
        now=NOW, account_id=azure.ACCOUNT_ID) is True
    progress = store.azure_day_progress(db, day, now=NOW)
    assert (progress["cpu_measured"], progress["memory_measured"], progress["memory_supported"]) == (1, 0, 0)
    assert progress["checkpoint_counts"] == {"done": 1}
    assert progress["task_details"][task_id]["memory_avg_percent"] is None


def test_day_progress_never_writes_or_leaks_lease_tokens(db):
    from sqlalchemy import event
    day, task_id = planned(db)
    claimed = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    statements = []
    def track(connection, cursor, statement, parameters, context, many):
        statements.append(statement.strip().upper())
    event.listen(db, "before_cursor_execute", track)
    try:
        progress = store.azure_day_progress(db, day, now=NOW)
    finally:
        event.remove(db, "before_cursor_execute", track)
    assert not any(sql.startswith(("INSERT", "UPDATE", "DELETE")) or "FOR UPDATE" in sql for sql in statements)
    assert progress["checkpoint_counts"] == {"running": 1}
    assert claimed["lease_token"] not in str(progress) and "lease_token" not in str(progress)


@pytest.mark.parametrize("seam", ["configure", "begin", "claim", "progress"])
def test_pinned_epoch_rejects_stale_run_without_touching_the_new_epoch(db, seam):
    day, task_id = planned(db)
    state = store.load_azure_state(db)
    epoch_a = state["lease_epoch"]
    store.configure_azure(db, state["profile"], start_date=day, enabled=False, now=NOW)
    current = store.configure_azure(db, state["profile"], start_date=day, enabled=True, now=NOW)
    assert current["lease_epoch"] != epoch_a
    with pytest.raises(store.AzureCollectionDisabled):
        if seam == "configure":
            store.configure_azure(db, state["profile"], start_date=day, enabled=False,
                                  now=NOW, expected_epoch=epoch_a)
        elif seam == "begin":
            store.begin_azure_plan(db, day, now=NOW, expected_epoch=epoch_a)
        elif seam == "claim":
            store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID, expected_epoch=epoch_a)
        else:
            store.azure_day_progress(db, day, now=NOW, expected_epoch=epoch_a)
    assert store.load_azure_state(db) == current
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"pending": 1}


def test_matching_epoch_allows_public_progress_planner_claim_and_final_freeze(db):
    day, task_id = planned(db)
    state = store.load_azure_state(db)
    epoch = state["lease_epoch"]
    token = store.begin_azure_plan(db, day, now=NOW, expected_epoch=epoch)
    assert store.load_azure_state(db)["planning"][str(day)]["token"] == token
    assert store.azure_day_progress(db, day, now=NOW, expected_epoch=epoch)["lease_epoch"] == epoch
    claim = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID, expected_epoch=epoch)
    assert claim["lease_token"].startswith(epoch)
    assert store.configure_azure(db, state["profile"], start_date=day, enabled=False,
                                 now=NOW, expected_epoch=epoch)["enabled"] is False


def test_non_azure_claim_with_an_azure_epoch_fails_closed_before_any_write(db):
    from cost_insight.utilization import aws
    statements = []
    def track(connection, cursor, statement, parameters, context, many):
        statements.append(statement.upper())
    event.listen(db, "before_cursor_execute", track)
    try:
        with pytest.raises(store.AzureCollectionDisabled):
            store.claim_task(db, "unrelated", now=NOW, account_id=aws.ACCOUNT_ID, expected_epoch="run-a")
    finally:
        event.remove(db, "before_cursor_execute", track)
    assert not any(sql.startswith(("UPDATE", "INSERT", "DELETE")) for sql in statements)


@pytest.mark.parametrize("metric", ["cpu", "memory"])
def test_progress_rejects_nonzero_missing_sentinel_instead_of_certifying_na(db, metric):
    day, _ = planned(db)
    with db.begin() as connection:
        connection.execute(machines.update().values(**{f"{metric}_percent_sum": 76}))
    with pytest.raises(ValueError, match="sentinel"):
        store.azure_day_progress(db, day, now=NOW)


@pytest.mark.parametrize("expiry", ["lease", "deadline"])
@pytest.mark.parametrize("seam", ["publish", "complete"])
def test_after_proof_must_finish_before_the_original_lease_and_deadline(db, expiry, seam):
    deadline = policy.day_start(DAY) + timedelta(days=3)
    initial = NOW if expiry == "lease" else deadline - timedelta(seconds=10)
    if seam == "publish":
        day, _, snapshot = configured(db, now=initial)
        token = store.begin_azure_plan(db, day, now=initial)
        boundary = initial + timedelta(minutes=20) if expiry == "lease" else deadline
    else:
        day, task_id = planned(db, now=initial)
        claimed = store.claim_task(db, task_id, now=initial, account_id=azure.ACCOUNT_ID)
        token = claimed["lease_token"]
        boundary = claimed["lease_until"]
    clock = [boundary - timedelta(seconds=1)]
    def cross_expiry():
        clock[0] += timedelta(seconds=2)
    with (ProofBoundary(db, cross_expiry, clock=clock) as proof,
          pytest.raises(ValueError, match="lease/deadline")):
        if seam == "publish":
            store.plan_azure_day(db, day, snapshot, token)
        else:
            store.complete_task(db, task_id, token, VALUES, account_id=azure.ACCOUNT_ID)
    assert proof.fired
    if seam == "publish":
        state = store.load_azure_state(db)
        assert state["planning"][str(day)]["token"] == token and state["days"] == {}
        assert store.due_tasks(db, now=initial, account_id=azure.ACCOUNT_ID) == []
    else:
        progress = store.azure_day_progress(db, day, now=initial)
        assert progress["checkpoint_counts"] == {"running": 1} and progress["cpu_measured"] == 0


def test_durable_after_ack_loss_is_not_rejected_when_readback_happens_after_expiry(db):
    day, task_id = planned(db)
    claim = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    clock = [claim["lease_until"] - timedelta(seconds=1)]
    def expire_after_real_commit():
        clock[0] += timedelta(seconds=2)
    faulty = FaultEngine(db, after_fault=expire_after_real_commit)
    with ProofBoundary(db, lambda: None, clock=clock):
        assert store.complete_task(faulty, task_id, claim["lease_token"], VALUES,
                                   account_id=azure.ACCOUNT_ID) is True
    assert faulty.fired == 1
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"done": 1}


def test_fenced_completion_false_is_not_masked_by_a_commit_expiry_check(db):
    day, task_id = planned(db)
    claim = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    clock = [claim["lease_until"] + timedelta(seconds=1)]
    with ProofBoundary(db, lambda: None, clock=clock) as proof:
        assert store.complete_task(db, task_id, claim["lease_token"], VALUES,
                                   account_id=azure.ACCOUNT_ID) is False
    assert proof.clock_reads == 1
    assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {"running": 1}


@pytest.mark.parametrize("seam", ["begin", "claim", "fail"])
def test_new_azure_leases_and_failure_settlement_also_check_expiry_after_proof(db, seam):
    if seam == "begin":
        day, _, _ = configured(db)
        boundary = NOW + timedelta(minutes=20)
    else:
        day, task_id = planned(db)
        if seam == "fail":
            claim = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
            boundary = claim["lease_until"]
        else:
            boundary = NOW + timedelta(minutes=5)
    clock = [NOW if seam != "fail" else boundary - timedelta(seconds=1)]
    def cross_expiry():
        clock[0] = boundary + timedelta(seconds=1)
    with (ProofBoundary(db, cross_expiry, clock=clock, clock_reads_before_proof=1) as proof,
          pytest.raises(ValueError, match="lease/deadline")):
        if seam == "begin":
            store.begin_azure_plan(db, day)
        elif seam == "claim":
            store.claim_task(db, task_id, account_id=azure.ACCOUNT_ID)
        else:
            store.fail_task(db, task_id, claim["lease_token"], account_id=azure.ACCOUNT_ID)
    assert proof.fired
    if seam == "begin":
        assert store.load_azure_state(db)["planning"] == {}
    else:
        assert store.azure_day_progress(db, day, now=NOW)["checkpoint_counts"] == {
            "running" if seam == "fail" else "pending": 1}


def test_expired_retry_returns_fenced_false_instead_of_reusing_an_aborted_write_fence(db):
    day, task_id = planned(db)
    claim = store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    clock = [claim["lease_until"] - timedelta(seconds=1)]
    def expire_after_rollback():
        clock[0] += timedelta(seconds=2)
    with ProofBoundary(db, lambda: None, clock=clock):
        assert store.complete_task(FaultEngine(db, phase="before_commit", after_fault=expire_after_rollback),
            task_id, claim["lease_token"], VALUES, account_id=azure.ACCOUNT_ID) is False
    progress = store.azure_day_progress(db, day, now=NOW)
    assert progress["checkpoint_counts"] == {"running": 1} and progress["cpu_measured"] == 0


def test_every_new_claim_is_pinned_to_the_original_run_epoch(db):
    day, p, snapshot = configured(db)
    snapshot["instances"] = [{**snapshot["instances"][0], "machine_id": MACHINE + str(i)} for i in range(8)]
    epoch = store.load_azure_state(db)["lease_epoch"]
    token = store.begin_azure_plan(db, day, now=NOW, expected_epoch=epoch)
    store.plan_azure_day(db, day, snapshot, token, now=NOW)
    refs = store.azure_day_progress(db, day, now=NOW, expected_epoch=epoch)["task_ids"]
    old_claims = [store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID,
                                 expected_epoch=epoch) for task_id in refs[:3]]
    store.configure_azure(db, p, start_date=day, enabled=False, now=NOW, expected_epoch=epoch)
    current = store.configure_azure(db, p, start_date=day, enabled=True, now=NOW)
    for task_id in refs[3:]:
        with pytest.raises(store.AzureCollectionDisabled):
            store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID, expected_epoch=epoch)
    for claim in old_claims:
        assert store.complete_task(db, claim["id"], claim["lease_token"], VALUES,
                                   now=NOW, account_id=azure.ACCOUNT_ID) is False
    progress = store.azure_day_progress(db, day, now=NOW, expected_epoch=current["lease_epoch"])
    assert progress["checkpoint_counts"] == {"running": 3, "pending": 5}
    assert progress["cpu_measured"] == progress["memory_measured"] == 0
    assert store.load_azure_state(db) == current


def test_pinned_epoch_is_rechecked_before_admitting_a_retried_mutation(db, monkeypatch):
    day, p, _ = configured(db)
    epoch = store.load_azure_state(db)["lease_epoch"]
    resumed = []
    def resume_during_backoff(seconds):
        store.configure_azure(db, p, start_date=day, enabled=False, now=NOW)
        resumed.append(store.configure_azure(db, p, start_date=day, enabled=True, now=NOW))
    monkeypatch.setattr("time.sleep", resume_during_backoff)
    with pytest.raises(store.AzureCollectionDisabled):
        store.configure_azure(FaultEngine(db, phase="before_commit"),
            {**p, "metric_evidence_reference": "old run update"}, start_date=day,
            enabled=True, now=NOW, expected_epoch=epoch)
    assert len(resumed) == 1 and store.load_azure_state(db) == resumed[0]


def test_claim_ack_loss_returns_the_durable_owner_not_none(db):
    _, task_id = planned(db)
    faulty = FaultEngine(db)
    claimed = store.claim_task(faulty, task_id, now=NOW, account_id=azure.ACCOUNT_ID)
    assert faulty.fired == 1 and claimed["status"] == "running"
    assert store.claim_task(db, task_id, now=NOW, account_id=azure.ACCOUNT_ID) is None
    assert store.complete_task(db, task_id, claimed["lease_token"], VALUES,
                               now=NOW, account_id=azure.ACCOUNT_ID) is True
