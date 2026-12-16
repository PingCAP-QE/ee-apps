"""Offline full daily path: real parser/oracle/worker/SQLite/SDK offset messages."""
import json
import socket
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from kafka import KafkaConsumer, TopicPartition
from kafka.admin import KafkaAdminClient
from kafka.future import Future
from kafka.protocol.admin import DescribeGroupsRequest
from kafka.structs import OffsetAndMetadata

from cost_insight.jobs import azure_daily as daily
from cost_insight.utilization import azure
from test_azure_daily import DAY, NOW, run
from test_azure_daily import setup as shared_setup
from test_azure_utilization import VMSS, Credential, Response, native_response

setup = shared_setup


def test_real_sdk_request_response_type_for_new_dead_group():
    request = DescribeGroupsRequest[3](groups=(daily.GROUP,), include_authorized_operations=False)
    response_type = request.RESPONSE_TYPE
    outgoing = response_type(throttle_time_ms=0, groups=[(0, daily.GROUP, "Dead", "", "", [])])
    response = response_type.decode(outgoing.encode())
    # 2.2.3 intentionally maps request v3 to response v2. Testing a directly
    # constructed response v3 would NOT exercise the real SDK decode chain.
    admin = object.__new__(KafkaAdminClient)
    result = admin._describe_consumer_groups_process_response(response)
    assert result.group == daily.GROUP and result.state == "Dead"
    assert result.error_code == 0 and result.members == []


class Consumer:
    def __init__(self, broker):
        self.broker = broker
        self.tp = TopicPartition(daily.TOPIC, 0)
        self.position = 0 if broker.committed is None else broker.committed
        self.paused_set = set()
        self.config = {"enable_auto_commit": False, "api_version": (2, 0, 0), "group_id": daily.GROUP}
        self._subscription = SimpleNamespace(all_consumed_offsets=lambda: pytest.fail("implicit ACK forbidden"))
        self._coordinator = SimpleNamespace(
            group_id=daily.GROUP, coordinator=lambda: 1,
            commit_offsets_sync=self.commit_confirmed,
            _send_offset_fetch_request=lambda _: Future().success(
                {self.tp: OffsetAndMetadata(broker.committed, "")}))
        self._client = SimpleNamespace(ready=lambda _: True, poll=lambda **kwargs: None, send=self.initial_fetch)

    def initial_fetch(self, node, request):
        assert request.topics == [(daily.TOPIC, [0])]
        offset = -1 if self.broker.committed is None else self.broker.committed
        response = request.RESPONSE_TYPE(topics=[(daily.TOPIC, [(0, offset, "", 0)])])
        return Future().success(request.RESPONSE_TYPE.decode(response.encode()))

    def assignment(self):
        return {self.tp}

    def partitions_for_topic(self, topic):
        assert topic == daily.TOPIC
        return {0}

    def beginning_offsets(self, partitions):
        return {self.tp: self.broker.begin}

    def committed(self, tp):
        return self.broker.committed

    def poll(self, *, timeout_ms, max_records):
        assert max_records == 1
        if self.paused_set or self.position >= self.broker.end:
            return {}
        value = self.broker.messages[self.position]
        record = SimpleNamespace(topic=daily.TOPIC, partition=0, offset=self.position,
                                 value=json.dumps(value).encode())
        self.position += 1
        return {self.tp: [record]}

    def pause(self, *partitions):
        assert partitions == (self.tp,)
        self.paused_set = {self.tp}

    def paused(self):
        return self.paused_set

    def commit(self, offsets=None):
        return KafkaConsumer.commit(self, offsets=offsets)

    def commit_confirmed(self, offsets):
        assert set(offsets) == {self.tp}
        prior = 0 if self.broker.committed is None else self.broker.committed
        assert offsets[self.tp].offset == prior + 1
        self.broker.committed = offsets[self.tp].offset

    def close(self):
        assert self not in self.broker.closed
        self.broker.closed.append(self)


@pytest.mark.parametrize("missing,limited", [(False, False), (True, False), (True, True)])
def test_full_daily_first_uncommitted_topic_and_serial_tail(setup, monkeypatch, missing, limited):
    def deny(*args, **kwargs):
        raise AssertionError("external network forbidden")
    for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                        (socket, "create_connection"), (socket, "getaddrinfo")):
        monkeypatch.setattr(owner, name, deny)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(azure, "datetime", Clock)
    monkeypatch.setattr(daily.transport, "consumer", lambda: Consumer(setup.broker))
    native_class = azure.AzureReader
    closed = []

    def source(profile):
        credential = Credential()
        credential.close = lambda: closed.append(credential)

        def opener(request, *, timeout):
            mid = json.loads(request.data)["resourceids"][0]
            query = parse_qs(urlsplit(request.full_url).query)
            payload = native_response()
            payload = json.loads(json.dumps(payload).replace(VMSS, mid)
                                 .replace("2026-12-07T00:00:00Z", query["starttime"][0])
                                 .replace("2026-12-08T00:00:00Z", query["endtime"][0]))
            row = payload["values"][0]
            row["namespace"] = azure.NAMESPACES["azure_vm"]
            if missing and mid.endswith("/b"):
                row["value"][1]["timeseries"] = []
            return Response(json.dumps(payload).encode())
        return native_class(profile, credential=credential, opener=opener)
    monkeypatch.setattr(azure, "AzureReader", source)
    publication = run(setup, "publish")
    assert publication["start_committed"] is None
    if limited:
        from cost_insight.jobs import azure_daily_state
        capacity = sum(len(k.encode()) + len(v.encode()) for k, v in setup.api.cm["data"].items()) + 100
        monkeypatch.setattr(azure_daily_state, "CAPACITY", capacity)
        from cost_insight.utilization.azure_backfill_worker import WorkerStopped
        with pytest.raises(WorkerStopped, match="no continuation authorized"):
            run(setup, "drain")
        assert setup.broker.committed == 4 and setup.broker.end == 5
        assert setup.state.current()["status"] == "draining" and setup.state.bypasses(DAY) == {}
        assert len(setup.broker.closed) == len({id(c) for c in setup.broker.closed})
        return
    result = run(setup, "drain")
    assert result["status"] == "settled"
    assert result["committed"] == result["end_offset"] == (5 if missing else 2)
    assert result["bypass"] == int(missing) and result["retry"] == (3 if missing else 0)
    assert result["done"] == 2 - int(missing)
    assert len(closed) == len({id(c) for c in closed})
    assert len(closed) in ((2, 3) if missing else (1, 2))
    rows = daily.read_rows(setup.engine, DAY)
    assert len(rows) == 2 and rows[0]["cpu_percent_sum"] == pytest.approx(2.2132847222222223)
    assert all(row["cpu_sample_minutes"] == row["memory_sample_minutes"] == 0 for row in rows)
    ledger = setup.state.bypasses(DAY)
    assert len(ledger) == int(missing)
    assert len(setup.broker.closed) == len({id(c) for c in setup.broker.closed})
