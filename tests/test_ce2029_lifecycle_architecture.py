"""Exercise preparation checkpoints and cancellation on the original stock session."""
import socket
from threading import Event

import pytest

from test_ce2029_lifecycle_audit import stock_prepare
from bobbi_core import preparation_client
import bobbi_platform.runtime as runtime


@pytest.mark.parametrize('response', ['absent', 'late', 'pending', 'unknown', 'cancelled'])
def test_only_original_negative_receipt_authorizes_retry(response):
    cancel = Event()
    intent = {'request_id': 'a'*32}
    calls = []
    class Session:
        def call(self, method, body):
            calls.append(method)
            if len(calls) == 1:
                raise TimeoutError('lost reply')
            if method == 'status':
                if response == 'cancelled':
                    cancel.set()
                if response == 'unknown':
                    return None
                return dict(request_id='b'*32 if response == 'late' else intent['request_id'],
                            state='pending' if response == 'pending' else 'absent')
            return dict(request_id=intent['request_id'], state='queued')
    assert preparation_client.submit_verified(Session(), intent, cancel) is (response == 'absent')
    assert calls.count('prepare') == (2 if response == 'absent' else 1)
    assert calls[1] == 'status'


@pytest.mark.parametrize('scoped', [False, True])
def test_explicit_unix_path_is_rejected_without_any_transport(stock_prepare, monkeypatch, scoped):
    def forbidden(*args, **kwargs):
        pytest.fail('legacy request must not open a socket or silently use current host')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(runtime, 'call', forbidden)
    kwargs = {'expected_account': stock_prepare.initial} if scoped else {}
    with pytest.raises(ValueError, match='host transport'):
        preparation_client.call('status', {}, socket_path='fixture-unused.sock', **kwargs)


def test_preparation_transport_has_no_unix_socket_implementation():
    assert 'socket' not in vars(preparation_client)
