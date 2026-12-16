"""Real Kafka SDK shapes at the idle/offset boundary; no network access."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kafka import TopicPartition

from cost_insight.jobs import azure_daily as daily


def monitor(monkeypatch, *, begin=0, committed=None, end=0, members=(), error_code=0, partitions=None):
    import kafka.admin

    tp = TopicPartition(daily.TOPIC, 0)
    consumer = SimpleNamespace(
        partitions_for_topic=lambda _: {0} if partitions is None else partitions,
        beginning_offsets=lambda _: {tp: begin}, committed=lambda _: committed,
        end_offsets=lambda _: {tp: end},
    )
    admin = SimpleNamespace(describe_consumer_groups=lambda _: [SimpleNamespace(members=members, error_code=error_code)],
                            close=Mock())
    monkeypatch.setattr(kafka.admin, "KafkaAdminClient", lambda **kwargs: admin)
    monkeypatch.setattr(daily.transport, "_config", dict)
    return consumer, admin


def test_new_empty_topic_without_commit_and_retained_settled_offsets(monkeypatch):
    consumer, admin = monitor(monkeypatch)
    assert daily.broker_snapshot(consumer) == {"begin": 0, "committed": None, "end": 0}
    admin.close.assert_called_once()
    consumer, _ = monitor(monkeypatch, begin=17, committed=29, end=29)
    assert daily.broker_snapshot(consumer) == {"begin": 17, "committed": 29, "end": 29}


@pytest.mark.parametrize("kwargs", [
    {"partitions": {0, 1}}, {"partitions": set()}, {"begin": -1}, {"end": True},
    {"begin": 3, "end": 1}, {"committed": True}, {"committed": -1},
    {"begin": 3, "committed": 2, "end": 4}, {"committed": 2, "end": 1},
    {"members": ["other"]}, {"error_code": 5},
])
def test_invalid_offsets_partition_and_foreign_ownership(monkeypatch, kwargs):
    consumer, _ = monitor(monkeypatch, **kwargs)
    with pytest.raises(ValueError):
        daily.broker_snapshot(consumer)


def test_admin_errors_close_and_unknown_never_retry(monkeypatch):
    consumer, admin = monitor(monkeypatch)
    admin.describe_consumer_groups = Mock(side_effect=TimeoutError("private"))
    with pytest.raises(TimeoutError):
        daily.idle_snapshot(consumer)
    admin.close.assert_called_once()


def test_idle_handoff_wait_is_bounded(monkeypatch):
    snapshot = Mock(side_effect=[ValueError("daily Kafka worker group is not confirmed idle")] * 2 + [{"end": 1}])
    monkeypatch.setattr(daily, "broker_snapshot", snapshot)
    sleep = Mock()
    monkeypatch.setattr(daily.time, "sleep", sleep)
    assert daily.idle_snapshot(object()) == {"end": 1}
    assert sleep.call_count == 2
    snapshot.side_effect = ValueError("daily Kafka worker group is not confirmed idle")
    with pytest.raises(ValueError):
        daily.idle_snapshot(object())
    assert snapshot.call_count == 9
    snapshot.side_effect = ValueError("different error")
    with pytest.raises(ValueError, match="different"):
        daily.idle_snapshot(object())


@pytest.mark.parametrize("observed,committed,end", [
    ({"begin": 1, "committed": None, "end": 0}, None, 0),
    ({"begin": 7, "committed": 6, "end": 8}, 6, 8),
    ({"begin": 0, "committed": 1, "end": 2}, 0, 2),
    ({"begin": 0, "committed": 0, "end": 2}, 0, 1),
])
def test_baseline_cannot_skip_unconsumed_or_unexpected_offsets(observed, committed, end):
    with pytest.raises(ValueError):
        daily.require_baseline(observed, committed=committed, end=end)
