"""Offline native transport fault cases, not evidence of a historical or live failure."""
import io
import json
from datetime import date
from http.client import HTTPResponse, IncompleteRead
from ssl import SSLCertVerificationError
from urllib.error import HTTPError, URLError

import pytest
from azure.core.exceptions import ServiceRequestError, ServiceResponseError

from cost_insight.utilization import azure
from test_azure_utilization import VMSS, Credential, Response, native_response


def read(opener, *, ids=(VMSS,), credential=None):
    reader = azure.AzureReader(credential=credential or Credential(), opener=opener)
    return reader.daily(date(2026, 12, 7), 'westus3', 'azure_vmss', ids)


class CloseFailureBody(io.BytesIO):
    close_calls = 0

    def close(self):
        self.close_calls += 1
        super().close()
        raise ConnectionResetError('offline disposal failure')


@pytest.mark.parametrize('code,known_missing', [
    (400, False), (401, False), (403, False), (404, False), (404, True),
])
def test_disposal_failure_preserves_permanent_http_error(monkeypatch, caplog, code, known_missing):
    from cost_insight.jobs.azure_utilization_day import _ObservedReader

    message = ('The request includes a resource that could not be resolved, so no metrics could be returned. '
               f'Resource: {VMSS}. TraceId: fixture.')
    payload = json.dumps({'error': {'code': 'NotFound', 'message': message}}).encode()
    body = CloseFailureBody(payload if known_missing else b'unknown error')
    error = HTTPError('SECRET_URL', code, 'SECRET_REASON', {}, body)
    calls, waits = [], []

    def native(request, *, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise error
        return Response(json.dumps(native_response()).encode())

    monkeypatch.setattr(azure, 'sleep', waits.append)
    reader = _ObservedReader(azure.AzureReader(credential=Credential(), opener=native))
    with pytest.raises(HTTPError) as caught:
        reader.daily(date(2026, 12, 7), 'westus3', 'azure_vmss', [VMSS])
    assert caught.value is error and body.closed and body.close_calls == 1
    assert calls == [30] and waits == [] and reader.failed and not reader.values
    assert f'status={code}' in caplog.text and 'SECRET' not in caplog.text


@pytest.mark.parametrize('hint,waits_expected,timeouts_expected', [
    ('4', [4, 4], [30, 30, 30]), ('119', [119], [30, 1]), ('120', [], [30]),
    ('Thu, 01 Jan 1970 00:01:59 GMT', [119], [30, 1]),
])
def test_disposal_failure_preserves_retry_after_and_budget(
        monkeypatch, caplog, hint, waits_expected, timeouts_expected):
    from cost_insight.jobs.azure_utilization_day import _ObservedReader

    now, waits, timeouts, errors = [0], [], [], []

    def native(request, *, timeout):
        timeouts.append(timeout)
        error = HTTPError('SECRET_URL', 503, 'SECRET_REASON', {'Retry-After': hint}, CloseFailureBody())
        errors.append(error)
        raise error

    def delay(seconds):
        assert errors[-1].fp.closed and errors[-1].fp.close_calls == 1
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(azure, 'monotonic', lambda: now[0])
    monkeypatch.setattr(azure, 'time', lambda: 0)
    monkeypatch.setattr(azure, 'sleep', delay)
    reader = _ObservedReader(azure.AzureReader(credential=Credential(), opener=native))
    with pytest.raises(HTTPError) as caught:
        reader.daily(date(2026, 12, 7), 'westus3', 'azure_vmss', [VMSS])
    assert caught.value is errors[-1] and reader.failed and not reader.values
    assert waits == waits_expected and timeouts == timeouts_expected
    assert all(error.fp.closed and error.fp.close_calls == 1 for error in errors)
    assert 'status=503' in caplog.text and 'status=None' not in caplog.text and 'SECRET' not in caplog.text


def test_disposal_failure_does_not_replace_oversize_body_validation(monkeypatch):
    from cost_insight.jobs.azure_utilization_day import _ObservedReader

    body = CloseFailureBody(b'x' * 9)
    error = HTTPError('offline', 404, 'fixture', {}, body)
    calls = []

    def native(request, *, timeout):
        calls.append(timeout)
        raise error

    monkeypatch.setattr(azure, 'MAX_RESPONSE_BYTES', 8)
    monkeypatch.setattr(azure, 'sleep', lambda _: pytest.fail('oversize body was retried'))
    reader = _ObservedReader(azure.AzureReader(credential=Credential(), opener=native))
    with pytest.raises(ValueError, match='error response exceeds byte budget'):
        reader.daily(date(2026, 12, 7), 'westus3', 'azure_vmss', [VMSS])
    assert body.closed and body.close_calls == 1 and calls == [30]
    assert reader.failed and not reader.values


def test_native_retry_recovers_identical_request_and_closes_before_delay(monkeypatch, caplog):
    requests, waits = [], []
    body = io.BytesIO(b'SECRET_SQL_BODY')

    def delay(seconds):
        assert body.closed
        waits.append(seconds)

    def native(request, *, timeout):
        requests.append((request.full_url, request.data, request.method))
        if len(requests) == 1:
            raise HTTPError('SECRET_URL', 429, 'SECRET_REASON', {'Retry-After': '4'}, body)
        return Response(json.dumps(native_response()).encode())

    monkeypatch.setattr(azure, 'sleep', delay, raising=False)
    assert read(native)[VMSS]['cpu_peak_percent'] == 3.5
    assert len(requests) == 2 and requests[0] == requests[1]
    assert waits == [4] and 'status=429' in caplog.text
    assert not any(secret in caplog.text for secret in ('SECRET', 'offline-token', VMSS))


@pytest.mark.parametrize('code', [408, 429, 500, 502, 503, 504])
def test_exhaustion_preserves_last_http_error_without_fanning_out(monkeypatch, caplog, code):
    attempts, waits = [], []
    ids = [VMSS, VMSS[:-1] + '1']

    def native(request, *, timeout):
        assert json.loads(request.data)['resourceids'] == ids
        error = HTTPError('SECRET_URL', code, 'SECRET_REASON', {'Retry-After': 'SECRET_INVALID'}, io.BytesIO())
        attempts.append(error)
        raise error

    monkeypatch.setattr(azure, 'sleep', waits.append)
    with pytest.raises(HTTPError) as caught:
        read(native, ids=ids)
    assert len(attempts) == 3 and waits == [1, 2]
    assert caught.value is attempts[-1] and all(error.closed for error in attempts)
    assert f'status={code} attempt=3 retry_wait_s=None' in caplog.text and 'SECRET' not in caplog.text


@pytest.mark.parametrize('hint,wait', [
    ('119', 119), ('120', None), ('9' * 5000, None), ('invalid', 1),
    ('Thu, 01 Jan 1970 00:01:50 GMT', 110), ('Thu Jan  1 00:01:50 1970', 110),
    ('Thu, 01 Jan 1970 00:04:00 GMT', None), ('Thu, 01 Jan 1970 00:00:00 GMT', 1),
])
def test_retry_after_respects_shared_deadline_and_remaining_transport_timeout(monkeypatch, hint, wait):
    now, waits, timeouts = [0], [], []
    error = HTTPError('fixture', 503, 'fixture', {'Retry-After': hint}, io.BytesIO())

    def delay(seconds):
        waits.append(seconds)
        now[0] += seconds

    def native(request, *, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise error
        return Response(json.dumps(native_response()).encode())

    monkeypatch.setattr(azure, 'monotonic', lambda: now[0])
    monkeypatch.setattr(azure, 'time', lambda: 0)
    monkeypatch.setattr(azure, 'sleep', delay)
    if wait is None:
        with pytest.raises(HTTPError) as caught:
            read(native)
        assert caught.value is error and timeouts == [30] and waits == []
    else:
        assert read(native)[VMSS]['memory_avg_percent'] == 14
        assert waits == [wait] and timeouts == [30, min(30, 120 - wait)]


@pytest.mark.parametrize('error,retry', [
    (URLError(ConnectionResetError()), True), (URLError(TimeoutError()), True),
    (ConnectionRefusedError(), True), (TimeoutError(), True),
    (ServiceRequestError('fixture'), True), (ServiceResponseError('fixture'), True),
    (URLError(SSLCertVerificationError()), False), (URLError('unknown'), False),
    (OSError('unknown'), False), (ValueError('schema'), False),
])
def test_native_transport_retries_only_whitelisted_network_types(monkeypatch, error, retry):
    calls = []

    def native(request, *, timeout):
        calls.append(1)
        raise error

    monkeypatch.setattr(azure, 'sleep', lambda _: None)
    with pytest.raises(type(error)) as caught:
        read(native)
    assert caught.value is error and len(calls) == (3 if retry else 1)


@pytest.mark.parametrize('interruption', [TimeoutError(), ConnectionResetError(), IncompleteRead(b'')])
def test_unreadable_404_preserves_original_status_and_stops(monkeypatch, caplog, interruption):
    from cost_insight.jobs.azure_utilization_day import _ObservedReader

    class InterruptedBody(io.BytesIO):
        def read(self, size):
            raise interruption

    calls, waits = [], []
    error = HTTPError('SECRET_URL', 404, 'SECRET_REASON', {}, InterruptedBody())

    def native(request, *, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise error
        return Response(json.dumps(native_response()).encode())

    monkeypatch.setattr(azure, 'sleep', waits.append)
    reader = _ObservedReader(azure.AzureReader(credential=Credential(), opener=native))
    with pytest.raises(HTTPError) as caught:
        reader.daily(date(2026, 12, 7), 'westus3', 'azure_vmss', [VMSS])
    assert reader.failed and not reader.values
    assert caught.value is error and error.closed and calls == [30] and waits == []
    assert 'status=404' in caplog.text and 'SECRET' not in caplog.text


@pytest.mark.parametrize('truncated', [True, False])
def test_404_requires_complete_fixed_length_body(truncated, monkeypatch):
    msg = ('The request includes a resource that could not be resolved, so no metrics could be returned. '
           f'Resource: {VMSS}. TraceId: fixture.')
    body = json.dumps({'error': {'code': 'NotFound', 'message': msg}}).encode()

    class Socket:
        def makefile(self, mode):
            header = f'HTTP/1.1 404 Not Found\r\nContent-Length: {len(body) + int(truncated)}\r\n\r\n'
            return io.BytesIO(header.encode() + body)

    response = HTTPResponse(Socket())
    response.begin()
    error = HTTPError('offline', 404, 'fixture', response.headers, response)

    def native(request, *, timeout):
        raise error

    monkeypatch.setattr(azure, 'sleep', lambda _: pytest.fail('unknown 404 was retried'))
    if truncated:
        with pytest.raises(HTTPError) as caught:
            read(native)
        assert caught.value is error
    else:
        assert all(value is None for value in read(native)[VMSS].values())
    assert error.closed


def test_does_not_retry_token_minting():
    calls = []

    class BrokenCredential:
        def get_token(self, scope):
            calls.append(scope)
            raise ServiceRequestError('fixture')

    with pytest.raises(ServiceRequestError):
        read(lambda *a, **kw: pytest.fail('native request before authentication'), credential=BrokenCredential())
    assert len(calls) == 1


def test_two_known_missing_continuations_cannot_reset_transport_budget(monkeypatch):
    now, requests, timeouts, waits = [0], [], [], []
    ids = [VMSS, VMSS[:-1] + '1', VMSS[:-1] + '2']
    final = HTTPError('fixture', 503, 'fixture', {'Retry-After': '30'}, io.BytesIO())

    def native(request, *, timeout):
        members = json.loads(request.data)['resourceids']
        requests.append(members)
        timeouts.append(timeout)
        if len(requests) == 1:
            raise HTTPError('fixture', 429, 'fixture', {'Retry-After': '50'}, io.BytesIO())
        if len(members) > 1:
            now[0] += 25
            message = ('The request includes a resource that could not be resolved, so no metrics could be returned. '
                       f'Resource: {members[0]}. TraceId: fixture.')
            body = io.BytesIO(json.dumps({'error': {'code': 'NotFound', 'message': message}}).encode())
            raise HTTPError('fixture', 404, 'fixture', {}, body)
        raise final

    def delay(seconds):
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(azure, 'monotonic', lambda: now[0])
    monkeypatch.setattr(azure, 'sleep', delay)
    with pytest.raises(HTTPError) as caught:
        read(native, ids=ids)
    assert caught.value is final and waits == [50]
    assert requests == [ids, ids, ids[1:], ids[2:]] and timeouts == [30, 30, 30, 20]


@pytest.mark.parametrize('phase', ['credential', 'backoff', 'response'])
def test_overrun_never_accepts_late_success_or_sends_another_request(monkeypatch, phase):
    now, calls = [0], []
    error = HTTPError('fixture', 429, 'fixture', {}, io.BytesIO())

    def expire(*args):
        now[0] = 121

    class SlowCredential(Credential):
        def get_token(self, scope):
            if phase == 'credential':
                expire()
            return super().get_token(scope)

    def native(request, *, timeout):
        calls.append(1)
        if phase == 'backoff':
            raise error
        expire()
        return Response(json.dumps(native_response()).encode())

    monkeypatch.setattr(azure, 'monotonic', lambda: now[0])
    monkeypatch.setattr(azure, 'sleep', expire)
    with pytest.raises(HTTPError if phase == 'backoff' else TimeoutError) as caught:
        read(native, credential=SlowCredential())
    if phase == 'backoff':
        assert caught.value is error
    assert len(calls) == (0 if phase == 'credential' else 1)


def test_unsafe_status_and_dynamic_class_or_body_are_never_logged(caplog):
    class Hostile:
        def __str__(self):
            raise AssertionError('formatted unsafe status')

        __repr__ = __str__

    class SecretError(HTTPError):
        pass

    SecretError.__name__ = 'SECRET_DYNAMIC_CLASS'
    error = SecretError('SECRET_URL', 599, 'SECRET_REASON', {'X-Test': 'SECRET_HEADER'}, io.BytesIO(b'SECRET_SQL'))
    error.code = Hostile()

    def native(request, *, timeout):
        raise error

    with pytest.raises(HTTPError) as caught:
        read(native)
    assert caught.value is error and error.closed
    assert 'error=HTTPError status=None' in caplog.text and 'SECRET' not in caplog.text
