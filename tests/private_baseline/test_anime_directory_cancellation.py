"""Exercise the real foreground directory and the per-request TMDb cancellation scope."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock

import pytest

from bobbi_core import metadata_transport
from lib.clients.tmdb import anime_fast_catalog as catalog


@pytest.fixture
def page(monkeypatch):
    import xbmcplugin
    st = SimpleNamespace(abort=False, requests=[], logs=[], rows=[], completed=[], scheduled=[])
    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 41)
    monkeypatch.setattr(catalog.xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: st.abort))
    monkeypatch.setattr(catalog.xbmcgui, 'ListItem', MagicMock())
    monkeypatch.setattr(catalog, 'cache', SimpleNamespace(get=lambda _: None, set=lambda *a: None))
    monkeypatch.setattr(catalog, 'kodilog', lambda message, *a: st.logs.append(message))
    monkeypatch.setattr(catalog, '_schedule_plugin_call', lambda *a, **kw: st.scheduled.append(kw))
    def submit(handle, rows):
        assert handle == 41 and not st.completed
        st.rows.extend(rows)
        return True
    monkeypatch.setattr(xbmcplugin, 'addDirectoryItems', submit)
    monkeypatch.setattr(xbmcplugin, 'endOfDirectory', lambda h, **kw: st.completed.append((h, kw)))
    def open_next():
        params = {'category': 'Anime_Current_Quarter', 'mode': 'anime', 'submode': 'tv', 'page': '1'}
        assert catalog.handle_am6b_anime_catalog(params, next_page=True)
        assert metadata_transport.request_remaining(1) == 1
    st.open = open_next
    return st


def test_cancellation_during_first_request_stops_fallback_and_publication(page, monkeypatch):
    def cancel(category, submode, number, language):
        page.requests.append((number, language))
        page.abort = True
        page.remaining = metadata_transport.request_remaining(1)
        error = RuntimeError('secret')
        error.metadata_stage = 'CANCELLED'
        raise error
    monkeypatch.setattr(catalog, '_fetch_catalog', cancel)
    page.open()
    assert page.remaining == 0
    assert page.requests == [(2, 'zh-CN')]
    assert not page.rows and not page.scheduled
    assert not any('failed' in line for line in page.logs)
    assert page.completed == [(41, dict(succeeded=False, cacheToDisc=False))]


@pytest.mark.parametrize('restored', [True, False])
def test_recovery_or_explicit_retry_keeps_the_requested_page(page, monkeypatch, restored):
    def fetch(category, submode, number, language):
        page.requests.append((number, language))
        if restored and language == 'zh-TW':
            return {'results': [], 'page': number, 'total_pages': 3}
        raise RuntimeError('secret')
    monkeypatch.setattr(catalog, '_fetch_catalog', fetch)
    page.open()
    expected = ['zh-CN', 'zh-TW'] if restored else ['zh-CN', 'zh-TW', 'en-US']
    assert page.requests == [(2, lang) for lang in expected]
    assert len(page.completed) == 1 and page.completed[0][1].get('succeeded', True)
    assert len(page.rows) == 1 and page.rows[0][2] is True
    url, card, _ = page.rows[0]
    values = parse_qs(urlsplit(url).query)
    assert values['page'] == ['2']
    if restored:
        assert values['action'] == ['next_page_anime']
        assert len(page.scheduled) == 1
    else:
        assert values['action'] == ['search_item'] and values['api'] == ['tmdb']
        card.setProperty.assert_any_call('AM6B.Directory.error', 'provider_unavailable')
        assert not page.scheduled
    assert not any('secret' in line for line in page.logs)
