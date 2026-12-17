"""G3 actual source jobs and G4 durable unit SQL negatives; no wire/TiDB claim."""
from __future__ import annotations

import pickle
from contextlib import contextmanager
from datetime import date
from decimal import InvalidOperation

import pytest
from sqlalchemy import event, text

from cost_insight.common.config import AwsBillingSettings, GcpBillingSettings
from cost_insight.jobs import resource_current as p
from cost_insight.jobs import resource_current_sources as sources
from cost_insight.jobs.daily_attribution import enqueue_days
from cost_insight.jobs.sync_aws_billing_summary import (
    AWS_CUR_LEGACY_SCHEMA_VERSION,
    AwsBillingSource,
    run_sync_aws_billing_summary,
)
from cost_insight.jobs.sync_gcp_billing_summary import (
    _normalize_summary_row,
    run_sync_billing_summary,
    write_summary_rows,
)
from cost_insight.jobs.sync_gcp_unmatched_resources import run_sync_gcp_unmatched_resources
from test_resource_current import W, certificate_request, publish, ready, row
from test_resource_current import engine as engine_fixture
from test_resource_current_review_regressions import f04_input
from test_resource_current_review_regressions import schema as source_schema_fixture
from test_resource_current_source_variants import ACCOUNT, DAY, payload

engine = engine_fixture
source_schema = source_schema_fixture


@pytest.fixture()
def source_db(source_schema, monkeypatch):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "old")
    prior = {**payload("gcp")[0], "resource_name": "A", "resource_id": "A", "summary_resource_name": "A",
             "list_cost": "7", "effective_cost": "7", "credit_amount": "0", "net_cost": "7"}
    write_summary_rows(source_schema, [_normalize_summary_row(prior)], dry_run=False)
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    return source_schema


def run_gcp_source(db, fetch, **options):
    return run_sync_billing_summary(
        db, settings=GcpBillingSettings(account_id=ACCOUNT, billing_table="synthetic.gcp.billing", page_size=1),
        vendor="gcp", job_name="sync_gcp_billing_summary", export_partition_start=DAY, export_partition_end=DAY,
        fetch_rows=fetch, **options,
    )


def summary_set(db):
    with db.connect() as connection:
        return connection.execute(text("SELECT resource_name,list_cost FROM cost_bq_export_summary_daily ORDER BY resource_name")).all()


def assert_not_completed(db, *, registered):
    with db.connect() as connection:
        assert connection.execute(text(f"SELECT COUNT(*) FROM {p.PUBLICATION}")).scalar_one() == 0
        w = p.window("gcp", ACCOUNT, DAY)
        if registered:
            state = p.load(connection, w)
            assert state["inputs"]["S"]["status"] == "unknown"
            assert not state["inputs"]["S"].get("completion_proof")
        else:
            with pytest.raises(p.CurrentConflict, match="Missing or colliding"):
                p.load(connection, w)
            assert connection.execute(text("SELECT COUNT(*) FROM cost_job_state WHERE job_name=:name"),
                                      {"name": p.job_name(w)}).scalar_one() == 0


def test_source_exhausts_all_synthetic_pages_before_first_business_insert(source_db):
    observed = []

    def pages(**_):
        for index, item in enumerate(payload("gcp"), start=1):
            observed.append(f"page{index}")
            yield item
        observed.append("provider-EOF")

    def business_insert(_connection, _cursor, statement, _params, _context, _many):
        sql = " ".join(statement.upper().replace("`", "").split())
        if sql.startswith(("INSERT ", "REPLACE ")) and "COST_BQ_EXPORT_SUMMARY_DAILY" in sql:
            observed.append("business-insert")

    event.listen(source_db, "before_cursor_execute", business_insert)
    run_gcp_source(source_db, pages)
    assert observed[:3] == ["page1", "page2", "provider-EOF"]
    assert observed[3:] == ["business-insert", "business-insert"]
    assert summary_set(source_db) == [("A", 7), ("B", 25), ("C", 5)]
    with source_db.connect() as connection:
        state = p.load(connection, p.window("gcp", ACCOUNT, DAY))
        assert state["inputs"]["S"]["status"] == "complete"
        assert state["inputs"]["S"]["completion_proof"]["EOF"] is True
        assert connection.execute(text(f"SELECT COUNT(*) FROM {p.PUBLICATION}")).scalar_one() == 0


def test_source_second_provider_page_failure_never_writes_a_prefix(source_db):
    observed = []

    def pages(**_):
        observed.append("page1")
        yield payload("gcp")[0]
        observed.append("page2-error")
        raise ValueError("synthetic second page failed before EOF")

    with pytest.raises(ValueError, match="second page"):
        run_gcp_source(source_db, pages)
    assert observed == ["page1", "page2-error"]
    assert summary_set(source_db) == [("A", 7)]
    assert_not_completed(source_db, registered=False)


def test_limited_source_refuses_before_provider_or_business_sql(source_db):
    def forbidden(**_):
        pytest.fail("limited fetch must not reach provider")

    with pytest.raises(p.CurrentConflict, match="Limited source"):
        run_gcp_source(source_db, forbidden, limit=1)
    assert summary_set(source_db) == [("A", 7)]
    assert_not_completed(source_db, registered=False)


def test_frozen_spool_write_failure_never_certifies_prefix(source_db, monkeypatch):
    original = sources.tempfile.TemporaryFile
    writes = []
    streams = []

    @contextmanager
    def failing_file(*args, **kwargs):
        with original(*args, **kwargs) as stream:
            streams.append(stream)

            class WriteFails:
                def __getattr__(self, name):
                    return getattr(stream, name)

                def write(self, data):
                    writes.append(len(data))
                    if len(writes) == 2:
                        raise OSError("synthetic frozen spool write failure")
                    return stream.write(data)

            yield WriteFails()

    monkeypatch.setattr(sources.tempfile, "TemporaryFile", failing_file)
    with pytest.raises(OSError, match="spool write"):
        run_gcp_source(source_db, lambda **_: iter(payload("gcp")))
    assert len(writes) == 2 and streams[0].closed
    assert summary_set(source_db) == [("A", 7)]
    assert_not_completed(source_db, registered=False)


def test_frozen_spool_read_error_after_committed_prefix_is_not_eof(source_db, monkeypatch):
    original = sources.pickle.load
    reads = []
    streams = []

    def fail_second_read(stream):
        streams.append(stream)
        reads.append(stream.tell())
        if len(reads) == 2:
            raise pickle.UnpicklingError("synthetic frozen spool decode failure")
        return original(stream)

    monkeypatch.setattr(sources.pickle, "load", fail_second_read)
    with pytest.raises(pickle.UnpicklingError, match="decode failure"):
        run_gcp_source(source_db, lambda **_: iter(payload("gcp")))
    assert len(reads) == 2 and all(stream.closed for stream in streams)
    assert summary_set(source_db) == [("A", 7), ("B", 25)]
    assert_not_completed(source_db, registered=True)


@pytest.mark.parametrize("change,error", [({"currency": "EUR"}, ValueError), ({"list_cost": "not-a-number"}, InvalidOperation)])
def test_real_source_normalization_failure_never_completes(source_db, change, error):
    rows = [{**payload("gcp")[0], **change}]
    with pytest.raises(error):
        run_gcp_source(source_db, lambda **_: iter(rows))
    assert summary_set(source_db) == [("A", 7)]
    assert_not_completed(source_db, registered=True)


def test_actual_detail_second_page_failure_retains_unknown_not_empty_success(source_schema, monkeypatch):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")

    def pages(**_):
        yield payload("gcp")[0]
        raise ValueError("synthetic detail page2 unavailable")

    with pytest.raises(ValueError, match="page2 unavailable"):
        run_sync_gcp_unmatched_resources(source_schema,
            settings=GcpBillingSettings(account_id=ACCOUNT, billing_table="synthetic.gcp.billing", page_size=1),
            usage_start_date=DAY, usage_end_date=DAY, fetch_rows=pages)
    with source_schema.connect() as connection:
        state = p.load(connection, p.window("gcp", ACCOUNT, DAY))
        assert state["inputs"]["D"]["status"] == "unknown"
        assert not state["inputs"]["D"].get("completion_proof")
        assert connection.execute(text("SELECT COUNT(*) FROM cost_unmatched_resource_daily")).scalar_one() == 0
        assert connection.execute(text(f"SELECT COUNT(*) FROM {p.PUBLICATION}")).scalar_one() == 0


def test_actual_f04_to_native_source_profile_cannot_inherit_no_detail(source_schema, monkeypatch):
    warehouse, client, account, project, day = f04_input(source_schema, monkeypatch)
    warehouse.run_sync_warehouse_billing_summary(source_schema, client=client, vendor="aws", account_ids=[account],
        project=project, tcms_allocation_table="resource_allocation", start_date=day, end_date=day,
        today=date(2026, 12, 2))
    w = p.window("aws", account, day)
    with source_schema.connect() as connection:
        assert p.load(connection, w)["inputs"]["D"]["status"] == "not_applicable"
        p.verify_certificate(connection, w)
    incoming = [{**item, "account_id": account, "source_schema_version": AWS_CUR_LEGACY_SCHEMA_VERSION} for item in payload("aws")]
    run_sync_aws_billing_summary(source_schema, settings=AwsBillingSettings(account_id=account), account_id=account,
        source=AwsBillingSource(account_id=account, billing_table="synthetic.aws.native", schema_version=AWS_CUR_LEGACY_SCHEMA_VERSION),
        export_partition_start=day, export_partition_end=day, fetch_rows=lambda **_: iter(incoming))
    with source_schema.connect() as connection:
        state = p.load(connection, w)
        assert state["inputs"]["S"]["status"] == "complete"
        assert "D" not in state["inputs"]
        assert not p.complete(connection, state)
        with pytest.raises(p.CurrentConflict):
            p.verify_certificate(connection, w)
        assert connection.execute(text(f"SELECT resource_name,list_cost FROM {p.DAILY} ORDER BY resource_name")).all() == [("B", 25), ("C", 5)]


class AdmissionFailure:
    """Unit exception before SQL; subsequent readback is real durable SQLite SQL."""
    def __init__(self, db):
        self.db = db
        self.calls = 0

    @contextmanager
    def begin(self):
        self.calls += 1
        if self.calls == 1:
            raise OSError("synthetic ACK transport outcome unavailable")
        with self.db.begin() as connection:
            yield connection


def queued_completion(db, monkeypatch):
    monkeypatch.setenv("COST_RESOURCE_SERVING_MODE", "new")
    ready(db)
    with db.begin() as connection:
        enqueue_days(connection, "aws", "synthetic-a", [date(2026, 12, 1)])
    return finish_attribution_and_publish(db)


def finish_attribution_and_publish(db):
    attempt = p.begin_input(db, [W], "A", scope={"unit_full": W}, owner="unit-A")
    p.finish_input(db, attempt, eof=True, proof={"currency": "USD", "unit_only": True})
    with db.connect() as connection:
        revision = p.load(connection, W)["source_revision"]
    return certificate_request(db, publish(db, revision, [row("B", 30)]))


@pytest.mark.parametrize("case", ["absent-without-fulfilled", "absent-fulfilled-only", "pending-fulfilled-only"])
def test_ack_unknown_requires_exact_receipt_not_absence_or_fulfilled(engine, monkeypatch, case):
    request = queued_completion(engine, monkeypatch)
    if case != "pending-fulfilled-only":
        p.acknowledge(engine, W, request)
    # Deliberate invalid/corrupt-state negatives, not a claim supported source
    # jobs create these combinations. Never infer ACK from these weaker facts.
    with engine.begin() as connection:
        state = p.lock(connection, W)
        state["ack_receipt"] = None
        state["queue_fulfilled"] = None if case == "absent-without-fulfilled" else [request["q"], request["s"]]
        p.save(connection, state)
    fault = AdmissionFailure(engine)
    with pytest.raises(p.UnknownCommit, match="absence/fulfilled") as raised:
        p.acknowledge(fault, W, request)
    assert isinstance(raised.value.__cause__, OSError)
    assert fault.calls == 2
    with engine.connect() as connection:
        assert p.load(connection, W)["ack_receipt"] is None
        assert p.queue(connection, W) == (request["q"] if case == "pending-fulfilled-only" else None)


def test_old_request_without_receipt_cannot_ack_same_q_new_revision(engine, monkeypatch):
    old = queued_completion(engine, monkeypatch)
    detail = p.begin_input(engine, [W], "D", scope={"unit_full": W}, owner="new-D")
    p.finish_input(engine, detail, eof=True, proof={"currency": "USD", "unit_only": True})
    with engine.connect() as connection:
        revision = p.load(connection, W)["source_revision"]
    new = certificate_request(engine, publish(engine, revision, [row("B", 30)]))
    assert new["q"] == old["q"] and new["r"] > old["r"]
    with pytest.raises(p.CurrentConflict):
        p.acknowledge(engine, W, old)
    with engine.connect() as connection:
        assert p.queue(connection, W) == new["q"]
        assert p.load(connection, W)["ack_receipt"] is None
    p.acknowledge(engine, W, new)


def test_old_q_with_current_r_and_no_historical_receipt_cannot_delete_q2(engine, monkeypatch):
    old = queued_completion(engine, monkeypatch)
    p.acknowledge(engine, W, old)
    with engine.begin() as connection:
        state = p.lock(connection, W)
        state["ack_receipt"] = None  # explicit missing-proof negative fixture
        p.save(connection, state)
        enqueue_days(connection, "aws", "synthetic-a", [date(2026, 12, 1)])
    new = finish_attribution_and_publish(engine)
    assert new["q"] != old["q"] and new["r"] > old["r"]
    with pytest.raises(p.CurrentConflict):
        p.acknowledge(engine, W, {**old, "r": new["r"]})
    with engine.connect() as connection:
        assert p.queue(connection, W) == new["q"]
        assert p.load(connection, W)["ack_receipt"] is None
    p.acknowledge(engine, W, new)
