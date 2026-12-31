"""End-to-end standard player timeout or EOF to a single explicit choice."""
import json
from queue import Queue
import re
import sys
from types import SimpleNamespace as NS

import pytest
import xbmc
import xbmcgui

from bobbi_platform import playback_client
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.standard_session import StandardSession
from lib import router, search
from lib.services.standard_playback import StandardPlayback
from lib.utils.kodi import utils
from lib.utils.player import next_source_picker as picker
from lib.utils import tmdb_init
from test_ce2095_next_picker_flow import metadata, current


@pytest.fixture
def scene(tmp_path, monkeypatch):
    state = NS(profile='A', active={'account_id': 'fixture', 'epoch': 1, 'authenticated': True},
               view=10025, card='movie-row-2', folder='fixture', modal=False, playing=False,
               prompts=[], commands=[], searches=[], clock=10., confirm=True,
               on_answer=lambda: None, allow_next=True, abort=False)
    binding = ProfileBinding(lambda addon: tmp_path / state.profile / addon)
    owner = state.owner = StandardPlayback.__new__(StandardPlayback)
    owner.host = NS(check_profile=binding.is_current)
    owner.closed = False
    owner.bound, owner.bound_epoch = '', 0
    owner.stream_revision = 0
    owner.last_seek = (0, None)
    owner.player = NS(isPlaying=lambda: state.playing, isPlayingVideo=lambda: False, getPlayingFile=lambda: '')
    owner.session = StandardSession(NS(is_current=lambda a: state.active == a,
                                       require_current=lambda *a, **k: None),
                                    next_loader=lambda *_: None, clock=lambda: state.clock)
    owner.events = Queue()
    owner._subtitles = owner.clear_subtitle_state = owner._publish_next_summary = lambda: None

    def call(action, body, **kw):
        assert action == 'standard_playback'
        if body.get('step') == 'confirm':
            state.on_answer()
            if not state.confirm:
                state.abort = True
        binding.require_current()
        return owner.dispatch(body)

    transport = binding, object(), call
    monkeypatch.setattr(playback_client, 'capture_transport', lambda: transport)
    monkeypatch.setattr(xbmcgui, 'getCurrentWindowId', lambda: state.view, raising=False)
    monkeypatch.setattr(xbmc, 'getInfoLabel', lambda k: state.folder if k == 'Container.FolderPath' else state.card)
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda k: state.modal)
    monkeypatch.setattr(xbmc, 'Monitor', lambda: NS(abortRequested=lambda: state.abort))
    monkeypatch.setattr(xbmc, 'executebuiltin', state.commands.append)
    monkeypatch.setattr(tmdb_init, 'ensure_tmdb_init', lambda: None)
    monkeypatch.setattr(utils, 'get_setting', lambda *a: state.allow_next)

    def answer(title, message, **options):
        assert options['nolabel'] == '返回' and options['yeslabel'] == '选择片源'
        state.prompts.append(message)
        state.on_answer()
        return state.confirm

    monkeypatch.setattr(xbmcgui, 'Dialog', lambda: NS(yesno=answer))
    monkeypatch.setattr(search, 'run_search_entry', lambda params, **kw: state.searches.append(params) or True)

    data = current(_account=dict(state.active), request_id='a'*32, direct_playback_handoff=True,
                   url='https://fixture.invalid/source?private=never', subtitles_path=['private'])
    owner.session.select(data['request_id'], state.active)
    assert owner.session.register(data['request_id'], data)['accepted']
    picker.watch_submission(transport, data['request_id'], data, picker.current_view())
    state.data = data
    def open_ticket():
        cmd, = state.commands
        assert re.fullmatch(r'RunPlugin\(plugin://plugin.video.bobbi/\?action=bobbi_retry_sources&ticket=[0-9a-f]{32}\)', cmd)
        monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?' + cmd.partition('?')[2][:-1]])
        return router.addon_router()
    state.open = open_ticket
    try:
        yield state
    finally:
        owner.session.close()


def expire_start(scene):
    scene.clock += StandardSession.START_TIMEOUT + .1
    scene.owner.tick()
    scene.owner.tick()


def finish_episode(scene, *, eligible=True):
    owner = scene.owner
    assert owner.session.observe(scene.data['request_id'], scene.data['url'], 99, 100)
    owner.bound, owner.bound_epoch = scene.data['request_id'], owner.session.generation
    owner.event('ENDED')
    owner.tick()
    if eligible:
        owner.session.worker.join(2)
    else:
        assert owner.session.worker is None  # A one-file grant cannot start a lookup.
    scene.clock += .5
    owner.tick()
    owner.tick()


@pytest.mark.parametrize('finish', [expire_start, finish_episode])
def test_approved_prompt_reenters_a_fresh_manual_search_once(scene, metadata, finish):
    finish(scene)
    assert not scene.searches and not scene.prompts
    assert scene.open() is True
    assert not scene.open()
    assert not scene.prompts and len(scene.searches) == 1
    selected, = scene.searches
    assert selected['force_select'] is selected['skip_cancel_on_back'] is True
    assert json.loads(selected['tv_data'])['episode'] == (2 if finish == finish_episode else 1)
    assert json.loads(selected['ids']) == {'tmdb_id': 123}
    assert 'private' not in json.dumps(selected) and '_account' not in selected
    assert 'ticket=' in scene.commands[0] and len(scene.commands) == 1


@pytest.mark.parametrize('when', ['before_issue', 'queued', 'answer'])
@pytest.mark.parametrize('change', ['profile', 'account', 'logout_login', 'view', 'card', 'modal',
                                    'playing', 'selection', 'stop'])
def test_captured_selection_rights_never_follow_a_changed_user_or_view(scene, when, change):
    def replace():
        if change == 'profile':
            scene.profile = 'B'
        elif change == 'account':
            scene.active['account_id'] = 'other'
        elif change == 'logout_login':
            scene.active['epoch'] += 2
        elif change == 'view':
            scene.view = 10000
        elif change == 'card':
            scene.card = 'different'
        elif change == 'selection':
            scene.owner.session.select('b'*32, scene.active)
        elif change == 'stop':
            scene.owner.event('STOPPED')
            scene.owner.tick()
        else:
            setattr(scene, change, True)

    if when == 'before_issue':
        replace()
    expire_start(scene)
    if when == 'before_issue':
        assert not scene.commands
    else:
        if when == 'queued':
            replace()
        else:
            scene.on_answer = replace
        assert not scene.open()
        assert not scene.prompts
    assert not scene.searches


@pytest.mark.parametrize('choice', ['no', 'expired', 'abort', 'wrong_ticket'])
def test_denial_or_an_unprovable_offer_never_runs_a_search(scene, choice):
    expire_start(scene)
    if choice == 'no':
        scene.confirm = False
    elif choice == 'expired':
        scene.clock += 30
    elif choice == 'abort':
        scene.abort = True
    else:
        scene.commands[0] = scene.commands[0][:-33] + 'f' * 32 + ')'
    assert not scene.open()
    assert not scene.prompts
    assert not scene.searches


@pytest.mark.parametrize('change', ['no_next', 'disabled', 'unverified', 'stopped'])
def test_no_automatic_popup_without_verified_eligible_eof(scene, metadata, change):
    if change == 'no_next':
        metadata.rows.clear()
    elif change == 'disabled':
        scene.allow_next = False
    elif change == 'unverified':
        from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
        scene.owner.session.current.data['file_evidence'] = next(iter(PLAY_ONCE_EVIDENCE))
    elif change == 'stopped':
        scene.owner.event('STOPPED')
        scene.owner.tick()
    finish_episode(scene, eligible=change != 'unverified')
    if scene.commands:
        assert not scene.open()
    assert not scene.searches and not scene.prompts


def test_short_foreign_playback_permanently_suppresses_a_delayed_prompt(scene):
    assert not scene.owner.session.observe_other('c' * 32, 'https://other.invalid/video')
    assert scene.owner.session.current_request(scene.data['request_id'])
    expire_start(scene)
    assert not scene.commands and not scene.prompts


def test_queued_offer_expires_without_a_new_request_or_worker(scene):
    expire_start(scene)
    assert len(scene.commands) == 1
    scene.clock += 16
    scene.owner.tick()
    assert not scene.open() and not scene.commands[1:]
    assert not scene.owner.session.worker and not scene.prompts


@pytest.mark.parametrize('code', ['share_revoked', 'identity_changed'])
def test_confirmed_local_share_failure_immediately_offers_a_fresh_manual_search(scene, code):
    row = scene.owner.session.current
    row.data['_share_selection'] = 'e' * 64
    seen = []
    def failed(scope, key, url):
        seen.append((scope, key, url))
        return code
    scene.owner.host.streams = NS(failed_start=failed)
    scene.owner.tick()
    scene.owner.tick()
    assert scene.clock == 10 and len(scene.commands) == 1
    assert seen == [(scene.active, 'e' * 64, scene.data['url'])]
    assert scene.open() and len(scene.searches) == 1
    if code == 'share_revoked':
        from bobbi_core.share_failure import recovery_hint
        hint = scene.searches[0]['_revoked_hint']
        assert hint == recovery_hint(scene.active, 'e' * 64)
        assert hint != recovery_hint(dict(scene.active, epoch=2), 'e' * 64)
    else:
        assert '_revoked_hint' not in scene.searches[0]
    assert scene.searches[0]['force_select'] is True
    assert all('private' not in prompt for prompt in scene.prompts)
    assert not scene.prompts and scene.searches[0]['_picker_message']


def test_transient_or_unrelated_share_failure_never_opens_a_picker_early(scene):
    scene.owner.session.current.data['_share_selection'] = 'e' * 64
    scene.owner.host.streams = NS(failed_start=lambda *args: None)
    scene.owner.tick()
    assert not scene.commands and scene.owner.session.current.state == 'submitted'


@pytest.mark.parametrize('decision', ['accept', 'hidden', 'end', 'foreign', 'invalidated'])
def test_only_resident_order_can_route_an_eof_offer_to_a_special(scene, metadata, monkeypatch, decision):
    row = scene.owner.session.current
    metadata.rows[0] = [NS(episode_number=1, name='Special', air_date='2010-01-01')]
    metadata.rows[1].pop()
    row.data.update(following=[[1, 2]], _continuation_order=[[1, 2]])
    def resolve(current, cancelled):
        assert current['_continuation_final'] and not cancelled()
        current['_continuation_order'] = [] if decision == 'end' else [[0, 1]]
    scene.owner.session.next_loader = resolve
    if decision == 'foreign':
        row.data['tv_data']['season'] = 2
    if decision == 'hidden':
        monkeypatch.setattr(utils, 'get_setting', lambda key, *_: key != 'include_tvshow_specials')
    finish_episode(scene)
    if decision in ('hidden', 'end', 'foreign'):
        assert not scene.commands and not scene.searches and not metadata.calls
        return
    if decision == 'invalidated':
        scene.on_answer = lambda: scene.active.update(epoch=scene.active['epoch'] + 2)
        assert not scene.open() and not scene.searches
        return
    assert scene.open()
    selected, = scene.searches
    assert json.loads(selected['tv_data']) == dict(season=0, episode=1, name='Special')
    assert selected['force_select'] and 'following' not in selected and not scene.open()
