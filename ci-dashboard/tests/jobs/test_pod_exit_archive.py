from __future__ import annotations

import io
import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from urllib import error, parse

import pytest
from sqlalchemy import create_engine, text

from ci_dashboard.jobs import pod_exit_archive as archive


def pod(*, exit_code=1, reason="Error", uid="uid-a", restart_count=0, field="containerStatuses"):
    return {
        "metadata": {"namespace": "jenkins-tiflow", "name": "heavy-g04", "uid": uid},
        "spec": {"nodeName": "10.0.8.69"},
        "status": {
            field: [
                {
                    "name": "kafka",
                    "restartCount": restart_count,
                    "containerID": "containerd://a",
                    "state": {
                        "terminated": {
                            "reason": reason,
                            "exitCode": exit_code,
                            "signal": 9,
                            "message": "startup failed",
                            "containerID": "containerd://a",
                            "startedAt": "2026-12-09T04:18:06Z",
                            "finishedAt": "2026-12-09T04:18:20Z",
                        }
                    },
                }
            ]
        },
    }


def context():
    return SimpleNamespace(
        source_project="tencent:ap-beijing:cls-9zpon9y1",
        cluster_name="pingcap-ee",
        location="ap-beijing",
    )


def rows(engine):
    with engine.connect() as connection:
        return list(connection.execute(text(f"SELECT * FROM {archive.TABLE}")).mappings())


@contextmanager
def collector(engine, reader=None, **kwargs):
    reader = reader or SimpleNamespace(read=lambda row: ("fatal: broker startup failed\n", False))
    instance = archive.ContainerExitArchive(
        engine=engine, context=context(), reader=reader, **kwargs
    )
    try:
        yield instance
        instance.pending.join()
    finally:
        instance.close()


@pytest.mark.parametrize("field,kind", list(archive.STATUS_FIELDS.items()))
@pytest.mark.parametrize(
    "exit_code,reason", [(1, "Error"), (137, "OOMKilled"), (0, "Error"), (0, "Completed")]
)
def test_archive_all_exit_kinds_and_codes(field, kind, exit_code, reason):
    (row,) = archive.container_exits(
        pod(exit_code=exit_code, reason=reason, field=field),
        source_project=context().source_project,
    )
    assert row["exit_code"] == exit_code
    assert row["reason"] == reason
    assert row["exit_signal"] == 9
    assert row["container_kind"] == kind
    assert row["failed"] == (reason != "Completed")
    assert row["finished_at"] == datetime(2026, 12, 9, 4, 18, 20)


def test_last_state_dedupes_the_same_attempt_and_separates_restarts():
    first = pod()
    previous = deepcopy(first)
    status = previous["status"]["containerStatuses"][0]
    status["lastState"] = status["state"]
    status["state"] = {"running": {}}
    status["restartCount"] = 1
    status["containerID"] = "containerd://b"
    (a,) = archive.container_exits(first, source_project="source")
    (b,) = archive.container_exits(previous, source_project="source")
    assert a["archive_key"] == b["archive_key"]
    assert b["previous"] and b["container_id"] == "containerd://a"
    current = pod(restart_count=1)
    current["status"]["containerStatuses"][0]["lastState"] = status["lastState"]
    exits = archive.container_exits(current, source_project="source")
    assert len({r["archive_key"] for r in exits}) == 2
    assert {r["restart_count"] for r in exits} == {0, 1}


def test_capture_survives_cleanup_relist_and_process_restart(sqlite_engine):
    original = pod()
    with collector(sqlite_engine) as c:
        c.observe_pod(original)
        c.pending.join()
        cleaned = deepcopy(original)
        cleaned["status"]["containerStatuses"].append(
            {
                "name": "jnlp",
                "restartCount": 0,
                "state": {"terminated": {"exitCode": 143, "reason": "Error"}},
            }
        )
        c.observe_pod(cleaned)
        c.observe_pod(original)
    with collector(
        sqlite_engine, SimpleNamespace(read=lambda row: pytest.fail("already captured"))
    ) as c:
        c.observe_pod(original)
    saved = rows(sqlite_engine)
    assert len(saved) == 2
    kafka = next(row for row in saved if row["container_name"] == "kafka")
    assert kafka["exit_code"] == 1 and kafka["reason"] == "Error"
    assert kafka["log_status"] == "CAPTURED" and kafka["log_attempts"] == 1
    assert kafka["log_text"] == "fatal: broker startup failed\n"
    assert kafka["pod_uid"] == "uid-a" and kafka["node_name"] == "10.0.8.69"


@pytest.mark.parametrize("status", ["HTTP_403", "HTTP_404", "TIMEOUT", "ATTEMPT_GONE"])
def test_unavailable_logs_preserve_exit_and_bound_retries(sqlite_engine, status):
    def read(row):
        raise archive.LogUnavailable(status)

    with collector(sqlite_engine, SimpleNamespace(read=read)) as c:
        for _ in range(5):
            c.observe_pod(pod())
            c.pending.join()
    (row,) = rows(sqlite_engine)
    assert row["exit_code"] == 1 and row["message"] == "startup failed"
    assert row["log_status"] == status and row["log_text"] is None
    assert row["log_attempts"] == 3


def test_successful_exit_never_requests_logs(sqlite_engine):
    with collector(
        sqlite_engine, SimpleNamespace(read=lambda row: pytest.fail("successful exit"))
    ) as c:
        c.observe_pod(pod(exit_code=0, reason="Completed"))
    assert rows(sqlite_engine)[0]["log_status"] == "NOT_REQUESTED"


def test_full_queue_still_persists_exit_metadata(sqlite_engine):
    with collector(sqlite_engine, workers=0, queue_size=1) as c:
        c.observe_pod(pod(uid="a"))
        c.observe_pod(pod(uid="b"))
        row = next(row for row in rows(sqlite_engine) if row["pod_uid"] == "b")
        assert row["log_status"] == "QUEUE_FULL" and row["exit_code"] == 1
        c.pending.get_nowait()
        c.pending.task_done()


def test_missing_migration_fails_before_starting_threads():
    with pytest.raises(Exception, match="no such table"):
        archive.ContainerExitArchive(
            engine=create_engine("sqlite://"), context=context(), reader=None
        )


def test_reader_binds_logs_to_uid_and_attempt_and_bounds_request(monkeypatch):
    original = pod()
    (row,) = archive.container_exits(original, source_project="source")
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: "token", ca_file=None
    )
    paths = []

    def read(path, *, limit):
        paths.append((path, limit))
        return (
            b"x" * (archive.LOG_LIMIT_BYTES + 1)
            if "/log?" in path
            else json.dumps(original).encode()
        )

    monkeypatch.setattr(reader, "_read", read)
    logs, truncated = reader.read(row)
    assert len(logs) == archive.LOG_LIMIT_BYTES and truncated
    query = parse.parse_qs(parse.urlsplit(paths[1][0]).query)
    assert query == {
        "container": ["kafka"],
        "previous": ["false"],
        "follow": ["false"],
        "timestamps": ["true"],
        "tailLines": ["200"],
        "limitBytes": ["65536"],
    }
    assert len(paths) == 3


@pytest.mark.parametrize(
    "change,expected",
    [("uid", "POD_REPLACED"), ("exit", "ATTEMPT_GONE"), ("restart", "ATTEMPT_CHANGED")],
)
def test_reader_refuses_misattributed_logs(monkeypatch, change, expected):
    original = pod()
    (row,) = archive.container_exits(original, source_project="source")
    changed = deepcopy(original)
    if change == "uid":
        changed["metadata"]["uid"] = "replacement"
    elif change == "exit":
        changed["status"]["containerStatuses"][0]["state"]["terminated"]["finishedAt"] = (
            "2026-12-09T04:20:00Z"
        )
    else:
        status = changed["status"]["containerStatuses"][0]
        status["lastState"] = status["state"]
        status["state"] = {"running": {}}
        status["restartCount"] = 1
    responses = iter([json.dumps(original).encode(), b"wrong logs", json.dumps(changed).encode()])
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: "token", ca_file=None
    )
    monkeypatch.setattr(reader, "_read", lambda *args, **kwargs: next(responses))
    with pytest.raises(archive.LogUnavailable, match=expected):
        reader.read(row)


def test_last_state_requests_previous_logs(monkeypatch):
    original = pod(restart_count=1)
    status = original["status"]["containerStatuses"][0]
    status["lastState"] = status["state"]
    status["state"] = {"running": {}}
    (row,) = archive.container_exits(original, source_project="source")
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: "token", ca_file=None
    )

    def read(path, *, limit):
        if "/log?" in path:
            assert "previous=true" in path
            return b"previous failure"
        return json.dumps(original).encode()

    monkeypatch.setattr(reader, "_read", read)
    assert reader.read(row) == ("previous failure", False)


def test_http_auth_refresh_and_no_error_body_retention(monkeypatch):
    tokens = iter(["old", "fresh", "fresh"])
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: next(tokens), ca_file=None
    )
    requests = []

    def urlopen(req, **kwargs):
        requests.append(req)
        assert kwargs["timeout"] == 3
        if len(requests) != 2:
            raise error.HTTPError(
                req.full_url,
                401 if len(requests) == 1 else 403,
                "secret body",
                {},
                io.BytesIO(b"secret body"),
            )
        return io.BytesIO(b"logs")

    monkeypatch.setattr(archive.request, "urlopen", urlopen)
    assert reader._read("/test", limit=4) == b"logs"
    assert requests[1].headers["Authorization"] == "Bearer fresh"
    with pytest.raises(archive.LogUnavailable, match="^HTTP_403$"):
        reader._read("/test", limit=4)


def test_feature_is_disabled_until_schema_and_rbac_are_ready(monkeypatch):
    monkeypatch.delenv("CI_DASHBOARD_POD_EXIT_ARCHIVE_ENABLED", raising=False)
    assert not archive.enabled()
    monkeypatch.setenv("CI_DASHBOARD_POD_EXIT_ARCHIVE_ENABLED", "true")
    assert archive.enabled()
    monkeypatch.setenv("CI_DASHBOARD_POD_EXIT_ARCHIVE_ENABLED", "typo")
    with pytest.raises(ValueError, match="must be true or false"):
        archive.enabled()


@pytest.mark.parametrize(
    "exc,expected",
    [
        (TimeoutError(), "TIMEOUT"),
        (error.URLError(TimeoutError()), "TIMEOUT"),
        (OSError(), "READ_ERROR"),
        (error.URLError("unreachable"), "READ_ERROR"),
    ],
)
def test_transport_failures_have_explicit_status(monkeypatch, exc, expected):
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: "token", ca_file=None
    )

    def urlopen(*args, **kwargs):
        raise exc

    monkeypatch.setattr(archive.request, "urlopen", urlopen)
    with pytest.raises(archive.LogUnavailable, match=f"^{expected}$"):
        reader._read("/test", limit=4)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"not json", "INVALID_POD_RESPONSE"),
        (b"x" * (4 * 1024 * 1024 + 1), "POD_RESPONSE_TOO_LARGE"),
    ],
)
def test_invalid_pod_response_does_not_attach_logs(monkeypatch, raw, expected):
    reader = archive.ContainerLogReader(
        base_url="https://kubernetes.invalid", token_provider=lambda: "token", ca_file=None
    )
    monkeypatch.setattr(reader, "_read", lambda *args, **kwargs: raw)
    (row,) = archive.container_exits(pod(), source_project="source")
    with pytest.raises(archive.LogUnavailable, match=expected):
        reader.read(row)


def test_unexpected_log_failure_does_not_stop_archiving(sqlite_engine):
    def read(row):
        raise ValueError("private response content")

    with collector(sqlite_engine, SimpleNamespace(read=read)) as c:
        c.observe_pod(pod())
        c.pending.join()
        c.observe_pod(pod(uid="another"))
    assert {r["log_status"] for r in rows(sqlite_engine)} == {"CAPTURE_ERROR"}
    assert len(rows(sqlite_engine)) == 2


def test_stale_queued_capture_cannot_refetch_a_captured_attempt(sqlite_engine):
    calls = []
    with collector(
        sqlite_engine, SimpleNamespace(read=lambda row: (calls.append(row) or "", False))
    ) as c:
        c.observe_pod(pod())
        c.pending.join()
        (row,) = archive.container_exits(pod(), source_project=context().source_project)
        c._capture(row)
    assert len(calls) == 1
    (saved,) = rows(sqlite_engine)
    assert saved["log_status"] == "CAPTURED" and saved["log_text"] == ""
    assert saved["log_attempts"] == 1


def test_malformed_and_active_pods_do_not_create_exit_evidence():
    assert archive.container_exits({}, source_project="source") == []
    obj = pod()
    obj["status"]["containerStatuses"][0]["state"] = {"running": {}}
    assert archive.container_exits(obj, source_project="source") == []
    del obj["status"]["containerStatuses"][0]["name"]
    assert archive.container_exits(obj, source_project="source") == []
