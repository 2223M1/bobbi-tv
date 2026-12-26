"""Candidate production modules/methods, not a simplified Web model."""
import ast
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace, MethodType
from threading import Thread
import time
import pytest

ROOT = Path(__file__).resolve().parents[1]
for name in ('script.module.bobbi.core', 'plugin.video.bobbi.torrent'):
    sys.path.insert(0, str(ROOT / 'addons' / name / 'lib'))
from bobbi_platform.standard_session import StandardSession
from bobbi_torrent.resolver import Resolver, metadata_files, manual_candidates
from bobbi_torrent.backend import Backend, BackendError
from test_bobbi_torrent_adapter import (Clock, FakeOwner, Session, Response,
    request, config, status, HASH, RID)


def test_unknown_file_choice_is_rechecked_and_not_published_for_preparation():
    file = dict(id=4, path='video.mkv', length=1000000)
    other = dict(file, id=5, path='main.mkv')
    info = dict(status(file), file_stats=[other, file])
    clock, prompts = Clock(), []
    owner = FakeOwner(clock)
    owner.choose_file = lambda files: prompts.append(files) or files[1]
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(info),
                       Response(info), Response(b''), Response(info)])
    result = Resolver(Backend(config(), session, clock), owner, Session([]), clock).resolve(request())
    assert result['file_evidence'] == 'USER_CONFIRMED_FILE'
    assert result['file'] == file and prompts == [[other, file]]
    assert owner.targets == []  # No early preparation target for a manual choice.
    assert sum(c[2].get('json', {}).get('action') == 'add' for c in session.calls) == 1


def test_changed_file_after_manual_dialog_cannot_open():
    file = dict(id=4, path='video.mkv', length=1000000)
    clock = Clock()
    owner = FakeOwner(clock)
    owner.choose_file = lambda files: files[0]
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(status(file)),
                       Response(status(dict(file, length=2000000)))])
    with pytest.raises(BackendError, match='SELECTED_FILE_CHANGED'):
        Resolver(Backend(config(), session, clock), owner, Session([]), clock).resolve(request())
    assert not owner.bindings and not owner.targets


@pytest.mark.parametrize('path', ['/a.mkv', '../a.mkv', 'dir/../a.mkv', 'C:/a.mkv',
                                  'dir//a.mkv', 'dir\\..\\a.mkv', 'a\r.mkv'])
def test_metadata_paths_rejected_before_any_file_dialog(path):
    with pytest.raises(BackendError):
        metadata_files(status(dict(id=1, path=path, length=100)))


def test_manual_does_not_offer_explicit_other_episode_or_season():
    rows = [dict(id=i+1, path=name, length=1000) for i, name in enumerate(
        ['video.mkv', 'Series.S01E02.mkv', 'Series.S02E01.mkv', 'Series - 03.mkv'])]
    protocol = SimpleNamespace(validate_torrent_resolution=lambda *a: 'bt:' + HASH)
    assert manual_candidates(dict(file_stats=rows), request(), HASH, {}, protocol) == rows[:1]


def test_manual_cannot_bypass_validated_wrong_work_binding():
    from bobbi_core.episode_identity import bind_transport_episode
    from bobbi_core.playback_request import digest
    locator = 'https://example.test/pack.torrent'
    identity = 'transport:' + digest(locator)
    proof = bind_transport_episode({'tmdb_id': '68272'}, {'season': 1, 'episode': 1},
        RID, identity, locator, catalog={'tmdb_id': 68272, 'aliases': ['Flip Flappers'], 'year': 2016})
    protocol = SimpleNamespace(validate_torrent_resolution=lambda *a: identity)
    assert manual_candidates(status(), request(episode_binding=json.dumps(proof)), HASH, {}, protocol) == []


@pytest.mark.parametrize('evidence', ['USER_CONFIRMED_FILE', 'SOLE_ELIGIBLE_FILE'])
def test_play_once_binding_has_no_continuation_and_cannot_be_upgraded_by_rebinding(evidence):
    account = {}
    session = StandardSession(SimpleNamespace(require_current=lambda *a, **kw: None, is_current=lambda _: True))
    session.select(RID, account)
    data = dict(request_id=RID, _account=account, url='http://127.0.0.1/selected.mkv', file_evidence=evidence)
    assert session.register(RID, data)['accepted']
    assert not session.register(RID, dict(data, file_evidence='AUTO_VERIFIED_FILE'))['accepted']
    assert session.dispatch({'operation':'snapshot'})['desired']['file_evidence'] == evidence
    assert session.observe(RID, data['url'], 100., 100.)
    assert session.terminal(RID, 'ENDED')
    assert not session.current['next_data']
    session.close()


def test_high_progress_error_keeps_real_resume_and_order():
    path = ROOT / 'addons/plugin.video.bobbi/lib/cinema/frontend_contract.py'
    spec = importlib.util.spec_from_file_location('ce_frontend', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = [(str(i), dict(ids={'tmdb_id':i}, mode='movies', progress=p, **extra))
            for i, p, extra in [(1,97,{'completed':False}), (2,100,{'completed':True}),
                                 (3,50,{}), (4,99,{}), (5,2,{'completed':False})]]
    result = module.history_rows(rows, lambda item: int(item[0]))
    assert [r[0] for r in result] == ['5', '3', '1']
    assert result[-1][1]['progress'] == 97


@pytest.mark.parametrize('reason,completed', [('ERROR', False), ('UNKNOWN', False),
    ('STOPPED', False), ('SUPERSEDED', False), ('CANCEL', False), ('ENDED', True)])
def test_actual_stop_method_cannot_report_error_as_watched(reason, completed):
    saved = []
    account = {}
    session = StandardSession(SimpleNamespace(require_current=lambda *a, **kw: None, is_current=lambda _: True),
                              history=saved.append)
    session.select(RID, account)
    data = dict(request_id=RID, _account=account, url='http://127.0.0.1/selected.mkv')
    assert session.register(RID, data)['accepted']
    assert session.observe(RID, data['url'], 100., 100.)
    assert session.terminal(RID, reason) is completed
    assert saved[-1]['completed'] is completed
    session.close()


@pytest.mark.parametrize('evidence,request_id,cancelled,allowed', [
    ('AUTO_VERIFIED_FILE', RID, False, True),
    ('USER_CONFIRMED_FILE', RID, False, False),
    ('SOLE_ELIGIBLE_FILE', RID, False, False),
    ('AUTO_VERIFIED_FILE', 'e' * 32, False, False),
    ('AUTO_VERIFIED_FILE', RID, True, False),
])
def test_preparation_checks_real_actor_snapshot(tmp_path, evidence, request_id, cancelled, allowed):
    from bobbi_platform.host import Host
    from bobbi_core.capabilities import IPC_PROTOCOL
    from test_accounts import credential
    host, calls, replies = Host(tmp_path), [], []
    host.start()
    scope = host.accounts.install(credential('42'), host.accounts.snapshot())
    from bobbi_core.preparation_client import playback_intent
    session = StandardSession(host.accounts)
    session.select(RID, scope)
    data = dict(request_id=RID, _account=scope, url='http://127.0.0.1/movie.mkv',
        title='Movie', source_title='Movie', ids=dict(tmdb_id=42), mode='movies',
        _torrent=dict(info_hash=HASH, file=dict(id=1, path='Movie.mkv', length=1000)),
        file_id=1, torrent_path='Movie.mkv', info_hash=HASH, resolved_backend='local_torrserver',
        selection_policy='exact', file_evidence=evidence)
    assert session.register(RID, data)['accepted']
    assert session.observe(RID, data['url'], 1, 100)
    if cancelled:
        session.retire('STOPPED')
    target = playback_intent(dict(data, file_evidence='AUTO_VERIFIED_FILE'))
    assert target
    target['request_id'] = request_id
    host.bind_owner(session.dispatch)
    host.bind_preparation(SimpleNamespace(
        request=lambda *args: calls.append(args) or {'accepted': True}, close=lambda: None))
    def invoke():
        try:
            replies.append(host.dispatch('preparation', dict(method='prepare', protocol=IPC_PROTOCOL,
                account=scope, body=target)))
        except ValueError as error:
            replies.append(str(error))
    try:
        worker = Thread(target=invoke)
        worker.start()
        end = time.monotonic() + 1
        while host.calls.empty() and time.monotonic() < end:
            time.sleep(.005)
        host.tick()
        worker.join(1)
        assert not worker.is_alive()
        assert bool(calls) is allowed
        assert replies == ([{'accepted': True}] if allowed else
                           ['PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED'])
    finally:
        host.close()
