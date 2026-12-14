"""Durable round contracts, ordinary synthetic receipts and bounded recovery."""

import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from cost_insight.jobs.azure_utilization_day import process_day
from cost_insight.utilization import azure_rounds as rounds_api
from cost_insight.utilization import policy, runner, store
from cost_insight.utilization.schema import azure_members, azure_operations, machines, tasks
from test_azure_day_worker import EMPTY, VALUES, Reader, seed
from test_azure_machine_jobs import DAY, A, B

pytest_plugins = ["test_azure_machine_jobs"]


def start(setup, *ids):
    engine, clock = seed(setup, *(ids or (A, B)))
    rounds = rounds_api.Rounds(engine, store.load_azure_state(engine)["lease_epoch"])
    h = rounds.create(DAY)
    _, refs = rounds.resume(DAY, h["round"])
    return rounds, h, refs, clock


def test_missing_is_durable_across_due_retry_and_explicit_new_round(setup):
    engine, clock = seed(setup, A, B)
    reader = Reader({A: VALUES, B: EMPTY})
    first = process_day(engine, DAY, reader=reader)
    assert first["processing_complete"] and first["missing_tasks"] == 1
    clock[0] += policy.RETRY_INTERVAL
    second = Reader()
    same = process_day(engine, DAY, reader=second, round_id=first["round_id"])
    assert same["processing_complete"] and not second.calls
    new = process_day(engine, DAY, reader=second)
    assert new["round_id"] == first["round_id"] + 1 and new["measurement_complete"]
    assert [machine for call in second.calls for machine in call[3]] == [B]
    assert new["round_deadline"] == first["round_deadline"]


def test_initial_done_full_fact_billing_anchor_is_checked_before_hot_skip(setup):
    rounds, h, refs, _ = start(setup, A)
    claims = rounds.claim(h["round"], refs)
    rounds.settle(h["round"], claims, {A: VALUES})
    inherited = rounds.create(DAY)
    with rounds.engine.begin() as c:
        member = (
            c.execute(select(azure_members).where(azure_members.c.round_no == inherited["round"]))
            .mappings()
            .one()
        )
        assert member["inherited_hash"] and member["initial_op"]
        c.execute(machines.update().values(cpu_sample_minutes=17, memory_sample_minutes=17))
    with pytest.raises(rounds_api.Fenced, match="full fact"):
        rounds.claim(inherited["round"], refs)


def test_missing_done_cannot_qualify_for_inheritance(setup):
    engine, _ = seed(setup, A)
    with engine.begin() as c:
        c.execute(tasks.update().values(status="done"))
    with pytest.raises(ValueError, match="done without"):
        rounds_api.Rounds(engine, store.load_azure_state(engine)["lease_epoch"]).create(DAY)


@pytest.mark.parametrize(
    "field,value",
    [("round_no", 2), ("kind", "settle"), ("epoch", "b" * 32), ("request_hash", "0" * 64)],
)
def test_ordinary_receipt_identity_match_and_mismatch(field, value):
    request = ["a" * 64]
    receipt = {
        "round_no": 1,
        "kind": "claim",
        "epoch": "a" * 32,
        "request_hash": rounds_api.digest(request),
    }
    rounds_api.validate_receipt(receipt, 1, "claim", "a" * 32, request)
    with pytest.raises(rounds_api.Fenced):
        rounds_api.validate_receipt({**receipt, field: value}, 1, "claim", "a" * 32, request)


@pytest.mark.parametrize("entry", ["prepare", "perform", "reconcile"])
def test_actual_return_chains_keep_request_mismatch_fenced(setup, entry):
    rounds, h, refs, _ = start(setup, A)
    op = rounds_api.operation_id(h["round"])
    first = rounds.claim(h["round"], refs, op)
    assert first
    request = sorted(refs)

    def invoke(value):
        if entry == "prepare":
            return rounds.prepare(h["round"], "claim", value, op)
        if entry == "perform":
            return rounds.perform(
                h["round"],
                "claim",
                value,
                op,
                lambda *_: pytest.fail("must restore committed receipt"),
            )
        return rounds.reconcile(h["round"], op, "claim", request=value)

    assert invoke(request)
    with pytest.raises(rounds_api.Fenced):
        invoke(["f" * 64])
    assert not rounds.stopped.is_set()


def test_serialized_absence_commits_cancellation_before_known_rollback(setup):
    rounds, h, refs, _ = start(setup, A)
    op = rounds_api.operation_id(h["round"])
    with pytest.raises(rounds_api.KnownRollback, match="cancellation committed"):
        rounds.reconcile(h["round"], op, "claim", request=refs)
    with rounds.engine.connect() as c:
        state = c.execute(
            select(azure_operations.c.state).where(azure_operations.c.operation_id == op)
        ).scalar_one()
        assert state == "aborted"
    with pytest.raises(rounds_api.KnownRollback):
        rounds.claim(h["round"], refs, op)
    with rounds.engine.connect() as c:
        assert c.execute(select(tasks.c.status)).scalar_one() == "pending"


def test_readback_failure_is_unknown_and_stops_admission(setup, monkeypatch):
    rounds, h, refs, _ = start(setup, A)

    @contextmanager
    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic readback unavailable")
        yield

    monkeypatch.setattr(rounds, "locked", unavailable)
    with pytest.raises(rounds_api.Unknown):
        rounds.reconcile(h["round"], rounds_api.operation_id(h["round"]), "claim", request=refs)
    assert rounds.stopped.is_set()
    with pytest.raises(rounds_api.Unknown, match="admission stopped"):
        rounds.claim(h["round"], refs)


def test_commit_ack_loss_restores_exact_claim_without_blind_replay(setup, monkeypatch):
    rounds, h, refs, _ = start(setup, A)
    commit = rounds.engine.dialect.do_commit
    calls = []

    def lost_ack(connection):
        commit(connection)
        if not calls:
            calls.append(1)
            raise OperationalError(
                "synthetic ACK", {}, type("Disconnect", (Exception,), {})(2006, "synthetic")
            )

    monkeypatch.setattr(rounds.engine.dialect, "do_commit", lost_ack)
    # Explicit synthetic classifier, not a network fault or an external workflow.
    monkeypatch.setattr(
        store, "_azure_disconnect", lambda error: isinstance(error, OperationalError)
    )
    op = rounds_api.operation_id(h["round"])
    claimed = rounds.claim(h["round"], refs, op)
    assert len(claimed) == 1
    assert rounds.claim(h["round"], refs, op)[0]["lease_token"] == claimed[0]["lease_token"]
    with rounds.engine.connect() as c:
        assert c.execute(
            select(azure_operations.c.operation_id).where(azure_operations.c.kind == "claim")
        ).all() == [(op,)]


def test_old_owner_and_old_epoch_cannot_settle(setup):
    rounds, h, refs, clock = start(setup, A)
    old = rounds.claim(h["round"], refs)
    clock[0] += timedelta(minutes=6)
    fresh = rounds.claim(h["round"], refs)
    with pytest.raises(rounds_api.Fenced):
        rounds.settle(h["round"], old, {A: VALUES})
    state = store.load_azure_state(rounds.engine)
    store.configure_azure(rounds.engine, state["profile"], start_date=DAY, enabled=False)
    store.configure_azure(rounds.engine, state["profile"], start_date=DAY, enabled=True)
    with pytest.raises(store.AzureCollectionDisabled):
        rounds.settle(h["round"], fresh, {A: VALUES})


def test_group_rowcount_failure_rolls_back_prior_fact_updates(setup, monkeypatch):
    rounds, h, refs, _ = start(setup, A, B)
    claims = rounds.claim(h["round"], refs)
    original = rounds.bulk

    def bulk(c, table, patches, predicate=None):
        if table is tasks:
            raise rounds_api.Fenced("synthetic conditional task rowcount mismatch")
        return original(c, table, patches, predicate)

    monkeypatch.setattr(rounds, "bulk", bulk)
    with pytest.raises(rounds_api.Fenced):
        rounds.settle(h["round"], claims, {A: VALUES, B: VALUES})
    with rounds.engine.connect() as c:
        assert c.execute(select(machines.c.cpu_peak_percent)).scalars().all() == [None, None]
        assert c.execute(select(azure_members.c.completed_op)).scalars().all() == [None, None]
        assert c.execute(select(tasks.c.status)).scalars().all() == ["running", "running"]


def test_successful_pairs_are_monotonic_and_billing_is_not_collected(setup):
    rounds, h, refs, clock = start(setup, A)
    claims = rounds.claim(h["round"], refs)
    rounds.settle(h["round"], claims, {A: {**EMPTY, "cpu_avg_percent": 0, "cpu_peak_percent": 100}})
    clock[0] += policy.RETRY_INTERVAL
    second = rounds.create(DAY)
    claims = rounds.claim(second["round"], refs)
    rounds.settle(
        second["round"], claims, {A: {**VALUES, "cpu_avg_percent": 55, "cpu_peak_percent": 60}}
    )
    with rounds.engine.connect() as c:
        row = c.execute(select(machines)).mappings().one()
        assert row["cpu_percent_sum"] == 0 and row["cpu_peak_percent"] == 100
        assert row["memory_percent_sum"] == 12 and row["memory_peak_percent"] == 14
        assert row["cpu_sample_minutes"] == row["memory_sample_minutes"] == 0


def test_gc_is_bounded_reentrant_and_account_sequence_survives(setup):
    rounds, h, refs, _ = start(setup, A, B)
    claims = rounds.claim(h["round"], refs)
    rounds.settle(h["round"], claims, {A: EMPTY, B: EMPTY})
    assert rounds.finish(DAY, h["round"], 0)["round_complete"]
    op = rounds_api.operation_id(h["round"])
    results = []
    for _ in range(10):
        result = rounds.gc(h["round"], batch=1)
        assert result["removed"] <= 1
        results.append(result)
        if result["finished"]:
            break
    assert results[-1]["finished"]
    with pytest.raises(rounds_api.Expired):
        rounds.create(DAY, h["round"])
    with pytest.raises(rounds_api.Expired):
        rounds.reconcile(h["round"], op, "claim", request=refs)
    assert rounds.create(DAY)["round"] == h["round"] + 1


def test_default_retention_never_enables_gc(setup):
    rounds, h, refs, _ = start(setup, A)
    rounds.settle(h["round"], rounds.claim(h["round"], refs), {A: EMPTY})
    rounds.finish(DAY, h["round"])
    with pytest.raises(rounds_api.Pending, match="retention"):
        rounds.gc(h["round"])


def test_pending_intent_retained_until_bounded_recovery_and_explicit_retire(setup):
    rounds, h, refs, clock = start(setup, A)
    op = rounds_api.operation_id(h["round"])
    assert rounds.prepare(h["round"], "claim", refs, op) is None
    with pytest.raises(rounds_api.Pending):
        rounds.reconcile(h["round"], op, "claim", request=refs)
    assert not rounds.finish(DAY, h["round"], 0)["round_complete"]
    with pytest.raises(rounds_api.Pending):
        rounds.retire(h["round"], 0)
    clock[0] += timedelta(days=3)
    with pytest.raises(rounds_api.Pending):
        rounds.retire(h["round"], 0)
    assert rounds.recover(h["round"], limit=1) == [op]
    assert rounds.retire(h["round"], 0) == {"round_complete": False, "abandoned": True}
    assert store.maintain_azure(
        rounds.engine, round_id=h["round"], round_action="gc", round_batch_size=100
    )["finished"]


def test_operation_cap_is_constant_header_metadata_without_prepare_scan(setup):
    rounds, h, refs, _ = start(setup, A)
    with rounds.locked() as (c, _):
        h["allocated"] = 4 * h["count"] + 16
        rounds.write_header(c, h)
    with pytest.raises(rounds_api.Pending, match="capacity"):
        rounds.claim(h["round"], refs)


def test_normal_stop_does_not_admit_later_groups_and_explicit_resume_finishes(setup):
    engine, _ = seed(setup, *[A + str(i) for i in range(6)])
    stop = threading.Event()

    class StopReader(Reader):
        def daily(self, *args):
            values = super().daily(*args)
            stop.set()
            return values

    source = StopReader()
    partial = process_day(engine, DAY, reader=source, stop=stop)
    assert not partial["processing_complete"] and partial["checkpoint_counts"] == {
        "done": 3,
        "pending": 3,
    }
    assert len(source.calls) == 1
    resumed = process_day(engine, DAY, reader=Reader(), round_id=partial["round_id"])
    assert resumed["processing_complete"] and resumed["measurement_complete"]


def test_unknown_settlement_stops_admission_and_drains_owned_groups(setup, monkeypatch):
    rounds, h, _, _ = start(setup, *[A + str(i) for i in range(18)])
    barrier = threading.Barrier(4)
    lock = threading.Lock()
    sources, settled, attempts = [], [], []
    original = rounds.settle

    class Source(Reader):
        def __init__(self):
            super().__init__()
            self.closed = False
            sources.append(self)

        def daily(self, *args):
            assert not self.closed
            barrier.wait(timeout=5)
            return super().daily(*args)

        def close(self):
            self.closed = True

    def uncertain(*args, **kwargs):
        with lock:
            first = not attempts
            attempts.append(1)
        if first:
            raise rounds_api.Unknown("synthetic unknown settlement")
        value = original(*args, **kwargs)
        settled.append(value)
        return value

    monkeypatch.setattr(rounds, "settle", uncertain)
    with pytest.raises(rounds_api.Unknown):
        runner.work_azure_round(rounds, DAY, h["round"], Source, concurrency=4)
    assert rounds.stopped.is_set() and len(attempts) == 4 and len(settled) == 3
    assert len(sources) == 4 and all(source.closed for source in sources)
    assert sum(len(call[3]) for source in sources for call in source.calls) == 12
    with rounds.engine.connect() as c:
        states = c.execute(select(tasks.c.status)).scalars().all()
        assert (
            states.count("done") == 9
            and states.count("running") == 3
            and states.count("pending") == 6
        )


@pytest.mark.parametrize("value", [-1, True, 1.2, 365 * 86400 + 1])
def test_retention_is_explicit_bounded_integer(value):
    with pytest.raises(ValueError):
        rounds_api.Rounds.validate_retention(value)


@pytest.mark.parametrize("value", [0, True, "latest", 2**63])
def test_round_ids_never_guess_latest_or_revive_epoch(setup, value):
    rounds, _, _, _ = start(setup, A)
    with pytest.raises(ValueError):
        rounds.key(value)
