"""Real history reservations and Range gateway, including servers that ignore If-Match."""
from http.client import IncompleteRead
import re
import sys
from types import SimpleNamespace

import pytest
from bobbi_core import file_ref, server_ref
from bobbi_platform import pan_stream, server_emby
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.pan_service import PanService
from bobbi_platform.server_accounts import Accounts
from bobbi_platform.libraries import Registry
from test_ce2096_pan_playback import entry
from test_ce2096_pan_stream import Upstream, read
from test_ce2097_file_history import history, playback, database
from test_media_servers import EmbyWire, BASE


def test_pinned_range_checks_actual_response_and_will_not_renew_to_a_replacement(tmp_path):
    wire = EmbyWire('emby')
    wire.tag = '"first"'
    factory = lambda key, saved: server_emby.Client(key, saved, wire)
    accounts = Accounts(tmp_path)
    a = accounts.register('emby', 'A', BASE, 'fixture-secret', client_factory=factory)
    pans = PanService(tmp_path, AccountManager(tmp_path/'115.json'), servers=accounts, client_factory=factory)
    class Origin(Upstream):
        def get(self, url, headers, **kw):
            result = super().get(url, headers, **kw)
            assert headers['If-Match'] == '"first"'
            result.headers['ETag'] = wire.tag  # This origin ignores the precondition.
            return result
    try:
        row = pans.list_files(a, 'item:item1', 1)['items'][0]
        first = pans.open_stream(a, row, 'a'*32)
        assert re.fullmatch('[0-9a-f]{64}', first['resume_stamp'])
        pans.streams.session_factory = lambda: Origin([])
        assert read(first['url'])[0::2] == (206, b'cdef')
        wire.tag = '"different"'
        try:
            status, _, body = read(first['url'])
            assert status >= 400 and b'cdef' not in body
        except IncompleteRead as exc:
            assert not exc.partial
        bound = pans.streams.records['a'*32]
        with pytest.raises(ValueError, match='RANGE_IDENTITY'):
            bound.grant(rejected=bound.address)
        new = pans.open_stream(a, row, 'b'*32)
        assert new['resume_stamp'] != first['resume_stamp']
        wire.tag = ''
        weak = pans.open_stream(a, row, 'c'*32)
        assert re.fullmatch('[0-9a-f]{64}', weak['resume_stamp'])
        assert weak['resume_stamp'] not in (first['resume_stamp'], new['resume_stamp'])
        assert weak['resume_stamp'] == pans.open_stream(a, row, 'd'*32)['resume_stamp']
    finally:
        pans.close()


@pytest.mark.parametrize('scenario', ['resume', 'restart', 'cancel', 'replaced', 'other_cut', 'eof', 'late',
                                      'missing', 'switched_during_prompt'])
def test_catalog_file_reopen_uses_only_claimed_file_record(entry, database, monkeypatch, scenario):
    files = history.FileHistory(database[0].PickleDatabase())
    stamp = 'e'*64
    account = dict(provider='emby', account_id='emby:'+'a'*64, epoch=0, authenticated=True,
                   source_id='b'*32, generation='c'*64)
    def select(mid):
        item = dict(file_id=server_ref.file_id('movie', mid, mid), server_id='serverA',
                    directory=False, name='clip.mkv', size=8)
        return item, file_ref.from_selected(account, item, 'item:movie')
    row, ref = select('original')
    first = files.begin(ref)
    assert files.save(dict(playback(first, position=68.909, reason='NATURAL_EOF' if scenario=='eof' else 'STOP'),
                           _file_resume_stamp=stamp))
    if scenario == 'other_cut':
        row, ref = select('other')
    current = files.begin(ref)
    if scenario == 'late':
        files.begin(ref)
    entry.expected, entry.file = account, row
    entry.body = pan_stream.body('emby', row, entry.ticket)
    entry.claim_extra = dict(file_ref=ref, history={k: current[k] for k in ('generation', 'session_id')})
    prior = entry.module.call
    def call(action, body, **kw):
        if action == 'pan_status':
            return dict(providers=[dict(provider='emby', account=(
                dict(account, generation='0'*64) if scenario=='switched_during_prompt' else account))])
        result = prior(action, body, **kw)
        if action == 'pan_open_stream':
            result['resume_stamp'] = '0'*64 if scenario=='replaced' else stamp
        return result
    choices = []
    def choose(title, items):
        choices.append(items)
        return {'resume': 0, 'restart': 1, 'cancel': -1, 'switched_during_prompt': 0}[scenario]
    monkeypatch.setattr(entry.module, 'call', call)
    def read_record(ident, _):
        if scenario == 'missing':
            raise OSError('history temporarily unavailable')
        return files.get(ident)
    monkeypatch.setattr(entry.module, '_history_record', read_record)
    monkeypatch.setattr(sys.modules['lib.utils.kodi.utils'], 'get_setting',
                        lambda key, default: key == 'ask_before_resume', raising=False)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(
        ok=lambda *args: entry.errors.append(args), select=choose))
    entry.module.play(dict(ticket=entry.ticket), dict(account=account,
                      object_id=ref['id'], position=0))
    assert bool(entry.errors) == (scenario == 'switched_during_prompt')
    assert bool(choices) == (scenario in ('resume', 'restart', 'cancel', 'switched_during_prompt'))
    if scenario in ('cancel', 'switched_during_prompt'):
        assert not entry.played and any(a=='pan_close_stream' for a, _ in entry.calls)
    else:
        data, = entry.played
        assert data['_file_resume_position'] == (68.909 if scenario=='resume' else 0)
        assert data.get('_bobbi_start_over', False) == (scenario!='resume')
