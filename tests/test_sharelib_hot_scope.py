"""The hot read route must honor the already captured catalogue owner."""
import pytest

from test_sharelib_incident_receipt import GOOD, client, isolate_hot_cache, loopback, search


@pytest.mark.parametrize('same_endpoint', [True, False])
def test_uncached_catalogue_never_reuses_another_owners_hot_search(tmp_path, monkeypatch, same_endpoint):
    endpoint_a = 'https://fixture-a.invalid'
    endpoint_b = endpoint_a if same_endpoint else 'https://fixture-b.invalid'
    with loopback([(200, GOOD, 0)]) as (port_a, calls_a), loopback([(403, b'', 0)]) as (port_b, calls_b):
        a = client(tmp_path / 'scope-a', port_a, monkeypatch, endpoint=endpoint_a)
        b = client(tmp_path / 'scope-b', port_b, monkeypatch, endpoint=endpoint_b)
        first, _, _ = search(a)
        second, _, _ = search(b)
        cached, _, _ = search(a)
    assert first.completion.succeeded == cached.completion.succeeded == 2
    assert calls_a == [('GET', '/videos/search')] * 2
    assert calls_b == [('GET', '/videos/search')] * 2
    assert second.completion.succeeded == 0 and second.completion.failed == 2
