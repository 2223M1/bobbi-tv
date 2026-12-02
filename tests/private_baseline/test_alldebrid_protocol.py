"""Check the outgoing prepared requests against the published AllDebrid v4 contract."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from requests import Response
from requests.adapters import BaseAdapter
from lib.api.debrid import alldebrid


@pytest.fixture
def wire(monkeypatch):
    calls, logs = [], []
    monkeypatch.setattr(alldebrid, 'kodilog', logs.append)

    class Endpoint(BaseAdapter):
        def send(self, req, **kwargs):
            parts = urlsplit(req.url)
            assert parts.hostname == 'api.alldebrid.com'
            assert req.headers['Authorization'] == 'Bearer fixture'
            calls.append((req.method, parts.path, parts.query, req.body))
            data = {'magnets': [{'id': 71, 'files': [{'n': 'Feature.mkv', 'l': 'fixture-file'}]}],
                    'activated': True, 'apikey': 'fixture-private-account-key',
                    'links': ['fixture-private-link']}
            res = Response()
            res.request, res.url, res.status_code = req, req.url, 200
            res._content = json.dumps({'status': 'success', 'data': data}).encode()
            return res
        def close(self):
            pass

    client = alldebrid.AllDebrid('fixture')
    client.session.trust_env = False
    client.session.mount('https://', Endpoint())
    try:
        yield client, calls, logs
    finally:
        client.session.close()


def test_list_files_and_refresh_do_not_switch_each_others_api(wire):
    client, calls, _ = wire
    client.get_user_torrent_list()
    assert client.get_files_and_links(71)[0]['files'][0]['n'] == 'Feature.mkv'
    client.get_torrent_info(71)
    assert [(m, path, query) for m,path,query,_ in calls] == [
        ('POST','/v4.1/magnet/status',''), ('POST','/v4/magnet/files',''),
        ('POST','/v4.1/magnet/status','')]
    assert parse_qs(calls[1][3]) == {'id[]':['71']}
    assert parse_qs(calls[2][3]) == {'id':['71']}


def test_redirect_and_delete_use_the_official_form_not_get_or_json(wire):
    client, calls, logs = wire
    assert client.get_redirected_link('file+&part') == 'fixture-private-link'
    client.delete_torrent(71)
    assert [(m, path, query, parse_qs(body)) for m,path,query,body in calls] == [
        ('POST','/v4/link/redirector','',{'link':['file+&part']}),
        ('POST','/v4/magnet/delete','',{'id':['71']})]
    assert 'fixture-private-link' not in repr(logs)


def test_pin_key_is_returned_to_login_without_being_logged(wire):
    client, calls, logs = wire
    client.get_ping()
    assert client.poll_auth('fixture-check', 'fixture-pin')['apikey'] == 'fixture-private-account-key'
    assert 'fixture-private-account-key' not in repr(logs)
    assert [(m,p,q) for m,p,q,_ in calls] == [
        ('GET','/v4.1/pin/get',''), ('POST','/v4/pin/check','')]


@pytest.mark.parametrize('links', [[], ['first','second'], [None], [''], 'single'])
def test_redirect_never_substitutes_an_ambiguous_or_invalid_file(wire, monkeypatch, links):
    client, _, _ = wire
    monkeypatch.setattr(client, '_make_request', lambda *a, **k: {'data': {'links': links}})
    assert client.get_redirected_link('selected') is None
