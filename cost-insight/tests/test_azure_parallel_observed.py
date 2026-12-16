"""Raw Decimal oracle and missing-versus-zero contract, without external files."""
import io
import json
from datetime import date
from urllib.error import HTTPError

import pytest

from cost_insight.utilization import azure, azure_parallel
from test_azure_parallel import offline
from test_azure_utilization import HTTP, VMSS, Credential, Response, native_response

__all__ = ['offline']
DAY = date(2026, 12, 7)


def observed(payload=None, *, opener=None):
    return azure_parallel.ObservedReader(azure.AzureReader(
        credential=Credential(), opener=opener or HTTP(payload or native_response())))


def read(reader):
    return reader.daily(DAY, 'westus3', 'azure_vmss', [VMSS])[VMSS]


def test_decimal_oracle_and_native_values_independently_agree():
    reader = observed()
    assert read(reader) == {'cpu_avg_percent': 2.2132847222222223, 'cpu_peak_percent': 3.5,
                            'memory_avg_percent': 14, 'memory_peak_percent': 14}
    assert reader.oracle_comparisons == 4 and reader.fresh_complete == 1
    read(reader)
    assert len(reader.payloads) == 1  # Reset per call, counters accumulate.
    assert reader.oracle_comparisons == 8 and reader.fresh_complete == 2


@pytest.mark.parametrize('cpu,memory_available,expected_memory', [(0, 0, 100), (100, 100, 0)])
def test_measured_zero_and_hundred_are_valid_not_missing(cpu, memory_available, expected_memory):
    payload = native_response()
    for metric, value in zip(payload['values'][0]['value'], (cpu, memory_available), strict=True):
        metric['timeseries'][0]['data'][0].update(average=value, minimum=value, maximum=value)
    reader = observed(payload)
    assert read(reader) == {'cpu_avg_percent': cpu, 'cpu_peak_percent': cpu,
                            'memory_avg_percent': expected_memory, 'memory_peak_percent': expected_memory}
    assert reader.oracle_comparisons == 4 and reader.fresh_complete == 1


@pytest.mark.parametrize('shape', ['no_series', 'no_points', 'null_points'])
def test_missing_native_values_never_become_measured_zero(shape):
    payload = native_response()
    for metric in payload['values'][0]['value']:
        if shape == 'no_series':
            metric['timeseries'] = []
        elif shape == 'no_points':
            metric['timeseries'][0]['data'] = []
        else:
            metric['timeseries'][0]['data'][0].update(average=None, minimum=None, maximum=None)
    reader = observed(payload)
    assert read(reader) == {'cpu_avg_percent': None, 'cpu_peak_percent': None,
                            'memory_avg_percent': None, 'memory_peak_percent': None}
    assert reader.oracle_comparisons == reader.fresh_complete == 0


@pytest.mark.parametrize('wrong', [None, 99.0])
def test_oracle_rejects_parser_or_complement_drift(wrong):
    native = azure.AzureReader(credential=Credential(), opener=HTTP(native_response()))
    daily = native.daily

    def corrupted(*args):
        values = daily(*args)
        values[VMSS]['memory_avg_percent'] = wrong
        return values

    native.daily = corrupted
    with pytest.raises(ValueError, match='Decimal oracle mismatch'):
        read(azure_parallel.ObservedReader(native))


@pytest.mark.parametrize('kind', ['status', 'oversized', 'malformed'])
def test_raw_response_boundary_is_bounded_and_closed(kind):
    response = Response(b'x' * (azure.MAX_RESPONSE_BYTES + 1) if kind == 'oversized'
                        else b'{' if kind == 'malformed' else b'{}')
    if kind == 'status':
        response.status = 503
    reader = observed(opener=lambda *args, **kwargs: response)
    with pytest.raises(ValueError):
        read(reader)
    assert response.closed and reader.fresh_complete == 0


def test_confirmed_unavailable_member_has_no_fabricated_raw_oracle_value():
    body = {'error': {'code': 'NotFound', 'message': (
        'The request includes a resource that could not be resolved, so no metrics could be returned. '
        f'Resource: {VMSS}. TraceId: {{offline}}.')}}

    def unavailable(request, **kwargs):
        raise HTTPError('https://offline', 404, 'Not Found', {}, io.BytesIO(json.dumps(body).encode()))

    reader = observed(opener=unavailable)
    assert all(value is None for value in read(reader).values())
    assert reader.payloads == [] and reader.oracle_comparisons == reader.fresh_complete == 0
