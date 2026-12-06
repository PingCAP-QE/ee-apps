"""Namespace API transport tests: authenticated TLS, fail-closed reads, one POST."""
import json
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler

import pytest

from cost_insight.jobs import retry_failed_warehouse_jobs as retry


def response(value):
    return BytesIO(json.dumps(value).encode())


@pytest.fixture
def transport(monkeypatch, tmp_path):
    (tmp_path / "namespace").write_text("apps\n")
    (tmp_path / "token").write_text("test-token\n")
    (tmp_path / "ca.crt").write_text("test-ca")
    monkeypatch.setattr(retry, "_SERVICE_ACCOUNT", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.delenv("KUBERNETES_SERVICE_PORT_HTTPS", raising=False)
    monkeypatch.setattr(retry.ssl, "create_default_context", Mock())
    opener = Mock()
    opener.open.return_value = response({"metadata": {"name": retry.CRONJOB}})
    monkeypatch.setattr(retry, "build_opener", Mock(return_value=opener))
    return opener, tmp_path


def test_reads_only_named_namespace_with_bearer_verified_tls_and_no_proxy(transport):
    opener, directory = transport
    api = retry.KubernetesAPI()
    assert api.get_cronjob(retry.CRONJOB)["metadata"]["name"] == retry.CRONJOB
    request = opener.open.call_args.args[0]
    assert request.full_url == "https://10.0.0.1:443/apis/batch/v1/namespaces/apps/cronjobs/" + retry.CRONJOB
    assert request.get_method() == "GET" and request.data is None
    assert request.get_header("Authorization") == "Bearer test-token"
    assert opener.open.call_args.kwargs == {"timeout": 10}
    retry.ssl.create_default_context.assert_called_once_with(cafile=str(directory / "ca.crt"))
    handlers = retry.build_opener.call_args.args
    assert next(h for h in handlers if isinstance(h, ProxyHandler)).proxies == {}
    assert any(isinstance(h, HTTPSHandler) for h in handlers)
    assert any(isinstance(h, retry._NoRedirect) for h in handlers)


def test_lists_all_pages_and_encodes_server_continuation_tokens(transport):
    opener, _ = transport
    opener.open.side_effect = [response({"items": [{"metadata": {"name": "one"}}],
        "metadata": {"continue": "next+/="}}), response({"items": [{"metadata": {"name": "two"}}]})]
    assert [x["metadata"]["name"] for x in retry.KubernetesAPI().list_jobs()] == ["one", "two"]
    assert "continue=next%2B%2F%3D" in opener.open.call_args.args[0].full_url


@pytest.mark.parametrize("page", [{}, {"items": None}, {"items": [], "metadata": {"continue": 5}}])
def test_invalid_job_lists_fail_closed(transport, page):
    opener, _ = transport
    opener.open.return_value = response(page)
    with pytest.raises(ValueError):
        retry.KubernetesAPI().list_jobs()


def test_repeated_pagination_token_is_not_an_infinite_loop(transport):
    opener, _ = transport
    opener.open.side_effect = [response({"items": [], "metadata": {"continue": "same"}}),
                              response({"items": [], "metadata": {"continue": "same"}})]
    with pytest.raises(ValueError, match="pagination"):
        retry.KubernetesAPI().list_jobs()
    assert opener.open.call_count == 2


@pytest.mark.parametrize("kind", ["get", "post"])
@pytest.mark.parametrize("code", [301, 302, 307, 308, 401, 403, 429, 500, 503])
def test_auth_redirect_and_api_errors_are_never_retried_or_exposed(transport, kind, code):
    opener, _ = transport
    opener.open.side_effect = HTTPError("https://kubernetes", code, "sensitive response", {}, None)
    api = retry.KubernetesAPI()
    with pytest.raises(ValueError, match=f"HTTP {code}") as raised:
        api.get_pod("original-pod") if kind == "get" else api.create_job({"kind": "Job"})
    assert "sensitive" not in str(raised.value)
    opener.open.assert_called_once()


def test_absent_pod_is_distinct_from_forbidden_lookup(transport):
    opener, _ = transport
    opener.open.side_effect = HTTPError("https://kubernetes", 404, "Not Found", {}, None)
    assert retry.KubernetesAPI().get_pod("original-pod") is None


def test_create_is_one_json_post_and_409_is_a_deduplication_hit(transport):
    opener, _ = transport
    opener.open.side_effect = [response({"kind": "Job"}),
        HTTPError("https://kubernetes", 409, "AlreadyExists", {}, None)]
    api = retry.KubernetesAPI()
    manifest = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "recovery"}}
    assert api.create_job(manifest) is True
    request = opener.open.call_args.args[0]
    assert request.get_method() == "POST"
    assert request.full_url == "https://10.0.0.1:443/apis/batch/v1/namespaces/apps/jobs"
    assert json.loads(request.data) == manifest
    assert api.create_job(manifest) is False
    assert opener.open.call_count == 2


@pytest.mark.parametrize("failure", [TimeoutError("timeout"), OSError("connection reset")])
def test_unknown_post_outcome_is_not_retried(transport, failure):
    opener, _ = transport
    opener.open.side_effect = failure
    with pytest.raises(type(failure)):
        retry.KubernetesAPI().create_job({"kind": "Job"})
    opener.open.assert_called_once()


@pytest.mark.parametrize("body", [b"not-json", b"[]", b"x" * (16 * 1024 * 1024 + 1)])
def test_invalid_or_oversized_responses_fail_closed(transport, body):
    opener, _ = transport
    opener.open.return_value = BytesIO(body)
    with pytest.raises(ValueError):
        retry.KubernetesAPI().get_pod("original-pod")


@pytest.mark.parametrize("name", ["../secrets", "pod?token=x", "pod\n", ""])
def test_names_cannot_escape_namespace_api_paths(transport, name):
    opener, _ = transport
    api = retry.KubernetesAPI()
    with pytest.raises(ValueError):
        api.get_pod(name)
    with pytest.raises(ValueError):
        api.get_cronjob(name)
    opener.open.assert_not_called()


@pytest.mark.parametrize("namespace", ["../default", "bad.namespace", "", "apps\nother"])
def test_invalid_namespace_refuses_all_requests(transport, namespace):
    opener, directory = transport
    (directory / "namespace").write_text(namespace)
    with pytest.raises(ValueError):
        retry.KubernetesAPI()
    opener.open.assert_not_called()


@pytest.mark.parametrize("token", ["", "one two", "one\ntwo"])
def test_invalid_service_account_token_refuses_all_requests(transport, token):
    opener, directory = transport
    (directory / "token").write_text(token)
    with pytest.raises(ValueError):
        retry.KubernetesAPI()
    opener.open.assert_not_called()


@pytest.mark.parametrize("host,port", [("bad/host", "443"), ("::bad::", "443"), ("10.0.0.1", "0"),
    ("10.0.0.1", "65536"), ("10.0.0.1", "not-port")])
def test_invalid_api_host_and_port_refuse_requests(transport, monkeypatch, host, port):
    opener, _ = transport
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", host)
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT_HTTPS", port)
    with pytest.raises(ValueError):
        retry.KubernetesAPI()
    opener.open.assert_not_called()


def test_ipv6_cluster_endpoint_uses_brackets(transport, monkeypatch):
    opener, _ = transport
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "2001:db8::1")
    retry.KubernetesAPI().get_pod("original-pod")
    assert opener.open.call_args.args[0].full_url.startswith("https://[2001:db8::1]:443/")
