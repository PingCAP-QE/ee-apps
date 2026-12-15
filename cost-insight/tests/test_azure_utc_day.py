"""Azure UTC-day regressions at the public reader and message boundaries; no cloud IO."""
import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine, select

from cost_insight.jobs import cli
from cost_insight.utilization import azure, transport
from cost_insight.utilization.schema import machines
from test_azure_queue import Queue
from test_azure_utilization import HTTP, VM, VMSS, Credential, native_response, profile


@pytest.mark.parametrize("day,start,end", [
    (date(2026, 12, 7), "2026-12-07T00:00:00Z", "2026-12-08T00:00:00Z"),
    (date(2026, 11, 30), "2026-11-30T00:00:00Z", "2026-12-01T00:00:00Z"),
    (date(2026, 12, 31), "2026-12-31T00:00:00Z", "2027-01-01T00:00:00Z"),
    (date(2028, 2, 29), "2028-02-29T00:00:00Z", "2028-03-01T00:00:00Z"),
])
def test_reader_requests_same_utc_day_and_accepts_short_lived_daily_point(day, start, end):
    payload = native_response()
    resource = payload["values"][0]
    resource.update(starttime=start, endtime=end)
    for metric in resource["value"]:
        metric["timeseries"][0]["data"][0]["timeStamp"] = start
    http = HTTP(payload)
    result = azure.AzureReader(credential=Credential(), opener=http).daily(
        day, "westus3", "azure_vmss", [VMSS])
    assert result[VMSS] == {"cpu_avg_percent": 2.2132847222222223, "cpu_peak_percent": 3.5,
                           "memory_avg_percent": 14, "memory_peak_percent": 14}
    query = parse_qs(urlsplit(http.requests[0].full_url).query)
    assert query["starttime"] == [start]
    assert query["endtime"] == [end]
    assert query["interval"] == ["FULL"]


@pytest.mark.parametrize("now,allowed", [
    ("2026-12-08T15:59:59+00:00", "2026-12-06"),
    ("2026-12-08T16:00:00+00:00", "2026-12-06"),
    ("2026-12-08T23:59:59+00:00", "2026-12-06"),
    ("2026-12-09T00:00:00+00:00", "2026-12-07"),
    ("2026-12-09T07:59:59+08:00", "2026-12-06"),
    ("2027-01-01T00:00:00+00:00", "2026-12-30"),
    ("2028-03-01T00:00:00+00:00", "2028-02-28"),
])
def test_d2_gate_uses_utc_midnight_not_beijing_midnight(now, allowed):
    from datetime import timedelta

    day = date.fromisoformat(allowed)
    clock = datetime.fromisoformat(now)
    azure.validate_day(day, now=clock)
    for invalid in (day - timedelta(days=1), day + timedelta(days=1)):
        with pytest.raises(ValueError):
            azure.validate_day(invalid, now=clock)


@pytest.mark.parametrize("day,region,name,cpu,available", [
    ("2026-11-17", "japaneast", "aks-jppocvm1-22956537-vms1",
     (3.59, 15.839166666666666, 60.29), (0, 77.58333333333333, 87)),
    ("2026-11-17", "japaneast", "aks-jpvms1-29317760-vms1",
     (3.56, 4.589917672886937, 54.59), (80, 80.1059275521405, 89)),
    ("2026-11-18", "japaneast", "aks-jpvms1-29317760-vms1",
     (3.42, 4.505495307612096, 9.15), (79, 79.88518903919528, 80)),
    ("2026-11-18", "westus3", "aks-w3vml1a-55308761-vms1",
     (3.11, 6.7959574468085115, 60.34), (0, 68.27083333333333, 76)),
    ("2026-11-18", "westus3", "aks-w3vml1a-55308761-vms44",
     (4.5, 9.153993948562784, 42.87), (59, 62.17905918057663, 69)),
    ("2026-11-18", "westus3", "aks-w3vml3b-35851553-vms7",
     (0.7, 1.4325757575757576, 8.74), (89, 89.96969696969697, 93)),
])
def test_retained_real_utc_full_values_with_decimal_oracle(day, region, name, cpu, available):
    # FULL triples transcribed from utc-billing-day-probe/results.json (2026-12-15).
    # Reconstructed envelope is an offline regression, not a fresh Azure request.
    machine_id = (f"/subscriptions/{azure.ACCOUNT_ID}/resourcegroups/test-infra-{region}-node-rg/"
                  f"providers/microsoft.compute/virtualmachines/{name}")
    start = day + "T00:00:00Z"
    end = "2026-11-18T00:00:00Z" if day == "2026-11-17" else "2026-11-19T00:00:00Z"
    metrics = []
    for metric_name, triple in [("Percentage CPU", cpu), ("Available Memory Percentage", available)]:
        metrics.append({"id": f"{machine_id}/providers/Microsoft.Insights/metrics/{metric_name}",
                        "name": {"value": metric_name}, "type": "Microsoft.Insights/metrics", "unit": "Percent",
                        "timeseries": [{"metadatavalues": [], "data": [{"timeStamp": start,
                            "minimum": triple[0], "average": triple[1], "maximum": triple[2]}]}]})
    http = HTTP({"values": [{"resourceid": machine_id, "namespace": "Microsoft.Compute/virtualMachines",
                            "resourceregion": region, "starttime": start, "endtime": end,
                            "interval": "P1D", "value": metrics}]})
    actual = azure.AzureReader(credential=Credential(), opener=http).daily(
        date.fromisoformat(day), region, "azure_vm", [machine_id])[machine_id]
    expected = {"cpu_avg_percent": Decimal(str(cpu[1])), "cpu_peak_percent": Decimal(str(cpu[2])),
                "memory_avg_percent": Decimal(100) - Decimal(str(available[1])),
                "memory_peak_percent": Decimal(100) - Decimal(str(available[0]))}
    for key, value in expected.items():
        assert abs(Decimal(str(actual[key])) - value) < Decimal("1e-12")
    query = parse_qs(urlsplit(http.requests[0].full_url).query)
    assert query["starttime"] == [start] and query["endtime"] == [end]


def test_formal_inventory_queries_only_utc_d_from_approved_view(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 9, 1, tzinfo=UTC)

    monkeypatch.setattr(azure, "datetime", Clock)
    queries = []

    class Billing:
        def get_table(self, table, **kwargs):
            assert table == "warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.azure_resource_daily_cost"
            return SimpleNamespace(location="us-west1", table_type="VIEW", etag="fixture",
                                   modified=datetime(2026, 12, 8, tzinfo=UTC))

        def query(self, sql, *, job_config, **kwargs):
            queries.append((sql, job_config))
            return SimpleNamespace(total_bytes_processed=100, total_bytes_billed=100,
                                   job_id="offline", result=lambda **kw: [{
                                       "account_id": azure.ACCOUNT_ID, "usage_date": date(2026, 12, 7),
                                       "region": "westus3", "resource_id": VM,
                                       "sku": "6d897ee4-7825-5565-a255-198c0a764ab5",
                                       "sku_description": "D2ls v6", "usage_type": "Virtual Machines Dlsv6 Series",
                                       "service_code": "Microsoft.Compute", "charge_type": "Usage",
                                       "usage_quantity": "0.40000599999999997269384266473934985697",
                                       "usage_unit": "1 Hour",
                                   }])

    result = azure.fetch_inventory(date(2026, 12, 7), profile(
        billing_timezone="UTC", billing_evidence_reference="approved UTC probe"),
        client=Billing(), require_source_dates=True)
    assert result["usage_date"] == "2026-12-07"
    assert result["selected_source_dates"] == result["observed_source_dates"] == ["2026-12-07"]
    assert [item["machine_id"] for item in result["instances"]] == [VM]
    assert len(queries) == 2
    for sql, config in queries:
        assert "usage_date = @usage_date" in sql
        assert "raw_azure_billing" not in sql
        assert {p.name: p.value for p in config.query_parameters} == {
            "account_id": azure.ACCOUNT_ID, "usage_date": date(2026, 12, 7)}


def test_formal_cli_source_to_message_to_utc_fact_excludes_previous_day(tmp_path, monkeypatch, capsys):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 9, 1, tzinfo=UTC)

    monkeypatch.setattr(azure, "datetime", Clock)
    with sqlite3.connect(":memory:") as billing:
        billing.row_factory = sqlite3.Row
        billing.execute("""CREATE TABLE bill (account_id, usage_date, region, resource_id, sku,
            sku_description, usage_type, service_code, charge_type, usage_quantity, usage_unit)""")
        # Independently execute the actual discovery SQL against adjacent source days.
        for day, identity in [("2026-12-06", VM + "-previous-only"), ("2026-12-07", VM),
                              ("2026-12-07", VMSS.rsplit("/virtualmachines/", 1)[0])]:
            billing.execute("INSERT INTO bill VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                azure.ACCOUNT_ID, day, "westus3", identity, "6d897ee4-7825-5565-a255-198c0a764ab5",
                "D2ls v6", "Virtual Machines Dlsv6 Series", "Microsoft.Compute", "Usage", 0.1, "1 Hour"))

        class Billing:
            def get_table(self, table, **kwargs):
                assert table == "warehouse-f80fbbe8e8.pub_ci_qa_cloud_cost.azure_resource_daily_cost"
                return SimpleNamespace(location="us-west1", table_type="VIEW", etag="fixture",
                                       modified=datetime(2026, 12, 8, tzinfo=UTC))

            def query(self, sql, *, job_config, **kwargs):
                params = {p.name: str(p.value) for p in job_config.query_parameters}
                rows = [dict(row) for row in billing.execute(sql.replace(f"`{azure.BILLING_TABLE}`", "bill"), params)]
                for row in rows:
                    row["usage_date"] = date.fromisoformat(row["usage_date"])
                return SimpleNamespace(total_bytes_processed=100, total_bytes_billed=100,
                                       job_id="offline-sql", result=lambda **kw: rows)

            def close(self):
                pass

        monkeypatch.setattr(azure, "build_billing_bigquery_client", Billing)
        path = tmp_path / "profile.json"
        path.write_text(json.dumps(profile(billing_timezone="UTC", billing_evidence_reference="approved UTC probe")))
        queue = Queue()
        monkeypatch.setenv("UTILIZATION_KAFKA_TOPIC", "azure-utc-test")
        monkeypatch.setenv("UTILIZATION_KAFKA_GROUP", "azure-utc-test")
        monkeypatch.setattr(transport, "Producer", lambda: queue)
        monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: pytest.fail("publisher accessed DB"))
        assert cli.main(["plan-azure-utilization", "--profile", str(path), "--usage-day", "2026-12-07",
                         "--require-source-dates"]) == 0
        published = json.loads(capsys.readouterr().out)
        assert (published["sent"], published["candidates"], published["skipped_parent_ids"],
                published["skipped_parent_rows"]) == (1, 1, 1, 1)
        assert queue.sent[0][0]["machine_id"] == VM
        assert queue.sent[0][0]["usage_date"] == "2026-12-07"

    payload = native_response()
    resource = payload["values"][0]
    resource.update(resourceid=VM, namespace="Microsoft.Compute/virtualMachines",
                    starttime="2026-12-07T00:00:00Z", endtime="2026-12-08T00:00:00Z")
    for metric in resource["value"]:
        metric["id"] = metric["id"].replace(VMSS, VM)
        metric["timeseries"][0]["data"][0]["timeStamp"] = "2026-12-07T00:00:00Z"
    http = HTTP(payload)
    reader = azure.AzureReader(credential=Credential(), opener=http)
    monkeypatch.setattr(azure, "AzureReader", lambda *a, **kw: reader)
    monkeypatch.setattr(transport, "consumer", lambda: queue)
    monkeypatch.setenv("COST_INSIGHT_DB_URL", "sqlite://")
    engine = create_engine("sqlite://")
    try:
        machines.create(engine)
        monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: engine)
        # CLI owns engine disposal, so inspect the committed fact before it closes RAM DB.
        monkeypatch.setattr(engine, "dispose", lambda: None)
        assert cli.main(["azure-utilization-worker", "--profile", str(path), "--limit", "1"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "processed": 1, "done": 1, "retry": 0, "failed": 0, "invalid": 0}
        with engine.connect() as connection:
            fact = connection.execute(select(machines)).mappings().one()
        assert fact["machine_id"] == VM and fact["usage_date"] == date(2026, 12, 7)
        assert fact["cpu_percent_sum"] == pytest.approx(2.2132847222222223)
        assert (fact["memory_percent_sum"], fact["memory_peak_percent"]) == (14, 14)
        assert len(queue.sent) == len(queue.acked) == 1
        query = parse_qs(urlsplit(http.requests[0].full_url).query)
        assert query["starttime"] == ["2026-12-07T00:00:00Z"]
        assert query["endtime"] == ["2026-12-08T00:00:00Z"]
    finally:
        type(engine).dispose(engine)


def test_replay_horizon_ends_at_utc_midnight():
    azure.validate_day(date(2026, 9, 9), now=datetime(2026, 12, 8, 23, 59, 59, tzinfo=UTC), replay_days=90)
    with pytest.raises(ValueError):
        azure.validate_day(date(2026, 9, 9), now=datetime(2026, 12, 9, tzinfo=UTC), replay_days=90)
