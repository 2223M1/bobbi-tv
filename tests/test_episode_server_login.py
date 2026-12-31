"""Exercise an explicit episode sign-in through the stock OSD and a real local registry."""
from contextlib import closing, nullcontext
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import sys

import pytest

from bobbi_core.next_episode_summary import NextResolution
from bobbi_core.ui_properties import OsdProperties as K
from bobbi_platform import plex_link_ui, server_ui
from bobbi_platform.emby_directory_fence import profile_tag, resolve_emby_source
from bobbi_platform.libraries import Registry, Source
from bobbi_platform.owned_playback import emby_source_scope, episode_group
from bobbi_platform.playback_accounts import PlaybackAccounts
from test_episode_recovery import episodes, failures, pad, product, pump
from test_plex_link import PMS, app


@pytest.fixture
def login(episodes, product, app, tmp_path, monkeypatch):
    from lib.utils.player import next_source_picker
    e = episodes
    e.actor.host.root = tmp_path
    e.folder = 'original'
    monkeypatch.setattr(next_source_picker, 'current_view', lambda **kwargs: e.folder)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda path: str(tmp_path)))
    monkeypatch.setattr(e.view.osd.gui, 'ALPHANUM_HIDE_INPUT', 3, raising=False)
    e.messages, e.steps = [], []
    e.view.dialog.notification = lambda *a: e.messages.append(a)
    e.view.dialog.ok = lambda *a: e.messages.append(a)
    e.view.dialog.select = lambda title, labels, *a, **kw: int(title in ('Emby 登录', 'Jellyfin 登录'))
    e.verified = ('server1', '1')

    def interrupt(event):
        if event == 'stop':
            e.state.playing = False
            e.actor.player.onPlayBackStopped()
        elif event == 'other':
            e.state.playing, e.state.url = True, 'https://foreign.invalid/other.mkv'
        elif event == 'profile':
            e.view.profile = False
        elif event == 'view':
            e.folder = 'elsewhere'
        elif event == 'new_av':
            e.actor.player.onAVStarted()
        elif event == 'hide':
            e.view.osd.notify('bobbi.osd', 'Other.BobbiHide')
        elif event in ('switch', 'switch_back'):
            with closing(Registry(app.store.path)) as db:
                active = db.get(e.source.id)
                other = replace(e.source, id='d' * 32, metadata=dict(e.source.metadata, user_id='2'))
                db.save(other, activate_server=db.server_binding(e.source.metadata['provider'])[1])
                if event == 'switch_back':
                    db.save(active, activate_server=db.server_binding(e.source.metadata['provider'])[1])
        elif event == 'renew':
            with closing(Registry(app.store.path)) as db:
                db.save(replace(e.source, password='fixture-other'))
    e.interrupt = interrupt

    def register(action, body, timeout):
        assert action == 'pan_server_register' and body['expected_source'] == e.source.id
        e.steps.append('register')
        client = SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext()), verify=lambda: e.verified)
        receipt = app.accounts.register(**body, client_factory=lambda *_: client)
        return None if e.lost_reply else receipt

    def link(action, body, timeout):
        assert action == 'pan_plex_link'
        e.steps.append(body['step'])
        return app.host.dispatch(action, body)

    monkeypatch.setattr(server_ui, 'call', register)
    monkeypatch.setattr(plex_link_ui, 'bind_call', lambda path: link)
    monkeypatch.setattr(plex_link_ui, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))

    def start(provider, *, idle=False, error='PAN_SERVER_UNAUTHORIZED', before=None, paused=False):
        def token(*args, **kwargs):
            interrupt(before)
            if before == 'back':
                return ''
            return 'fixture-old' if before == 'same_token' else 'fixture-new'

        def operation(fn, **kwargs):
            if fn.__name__ == 'wait':
                interrupt(before)
                if before == 'back':
                    return None
            return fn(180, lambda: False)

        e.view.dialog.input = token
        e.view.dialog.yesno = lambda *_: pytest.fail('Unexpected second sign-in prompt')
        monkeypatch.setattr(plex_link_ui, 'operation', operation)
        e.lost_reply = before == 'lost_reply'
        if before == 'wrong_user':
            e.verified = ('server1', '2')
        if before == 'wrong_server':
            e.verified = ('server2', '1')
        metadata = dict(schema=2 if provider == 'plex' else 1, provider=provider, server_id='server1', user_id='1')
        e.source = Source('c' * 32, 'Family', 'media_server', PMS if provider == 'plex' else 'https://fixture.invalid',
                          password='fixture-old', metadata=metadata)
        app.store.save(e.source, activate_server=app.store.server_binding(provider)[1])
        e.old = app.store.source_snapshot(e.source.id)[1]
        product.account.clear()
        product.account.update(emby_source_scope(provider=provider, source_id=e.source.id,
            generation=e.old, server_id='server1', user_id='1'))
        e.session.accounts = PlaybackAccounts(e.actor.host.accounts, lambda: None,
                                              registry_root=tmp_path, current=e.actor.host.check_profile)
        spec = dict(resolver='emby_same_season', profile_root=str(tmp_path), season_id='s1', series_id='show',
                    season=1, episode=1)
        meta = dict(source_id=e.source.id, source_generation=e.old, provider=provider, server_id='server1',
                    user_id='1', item_id='ep1', media_source_id='cut1')
        e.state.opened.clear()
        e.manual('c', _owned_source=meta, _owned_next=spec, _emby_season_ref=episode_group(e.source.id, spec))
        e.row = e.session.current
        e.lookups = failures(e, NextResolution('auth', detail=error))
        if paused:
            e.state.paused = True
            e.actor.player.onPlayBackPaused()
            e.actor.tick()
        if idle:
            e.move(999)
            e.state.playing = False
            e.actor.player.onPlayBackEnded()
            e.actor.tick()
            pump(e, .1, .3, .1)
        else:
            e.view.open()
            e.view.tap('transport_next')
            pump(e)
            assert K.NEXT_EPISODE in e.props
            if error == 'PAN_SERVER_UNAUTHORIZED':
                assert ('短码登录' if provider == 'plex' else '重新登录') in e.props[K.NEXT_EPISODE]
            e.view.tap('transport_next')
        return e

    return start


@pytest.mark.parametrize('provider', ['emby', 'jellyfin', 'plex'])
@pytest.mark.parametrize('idle', [False, True])
def test_login_only_opens_the_original_season_under_the_saved_revision(login, app, tmp_path, provider, idle):
    e = login(provider, idle=idle)
    pump(e)
    source, revision = app.store.source_snapshot(e.source.id)
    assert source.password != e.source.password and revision != e.old
    assert not e.session.current_request(e.row.request_id)
    assert e.lookups == [None if idle else 1] and len(e.state.opened) == 1
    commands = [c for c in e.view.actions if c != 'Dialog.Close(videoosd)']
    assert len(commands) == 1, (e.steps, e.messages, e.view.notices)
    url = commands[0].split('"')[1]
    assert url.startswith('plugin://plugin.video.bobbi.library/?')
    params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert params == dict(action='emby_page', source=source.id, revision=revision,
                          profile=profile_tag(tmp_path), parent='folder:s1')
    assert resolve_emby_source(app.store, 'emby_page', params, profile_tag(tmp_path))[:2] == (source, revision)
    assert e.steps == (['start', 'poll', 'user', 'probe', 'save'] if provider == 'plex' else ['register'])


@pytest.mark.parametrize('provider', ['emby', 'plex'])
@pytest.mark.parametrize('idle', [False, True])
@pytest.mark.parametrize('event', ['back', 'other', 'stop', 'profile', 'new_av', 'switch', 'switch_back', 'renew'])
def test_navigation_and_registration_are_cancelled_before_confirmation(login, provider, idle, event):
    e = login(provider, idle=idle, before=event)
    pump(e)
    assert not e.view.actions and len(e.state.opened) == 1
    assert not {'save', 'register'}.intersection(e.steps)


@pytest.mark.parametrize('provider', ['emby', 'jellyfin'])
@pytest.mark.parametrize('identity', ['wrong_user', 'wrong_server'])
def test_registration_must_verify_original_account_and_server(login, app, provider, identity):
    e = login(provider, before=identity)
    pump(e)
    assert e.steps == ['register'] and not e.view.actions and len(e.state.opened) == 1
    assert app.store.source_snapshot(e.source.id) == (e.source, e.old)


@pytest.mark.parametrize('idle', [False, True])
@pytest.mark.parametrize('event', ['stop', 'profile', 'new_av', 'other', 'switch', 'switch_back', 'renew', 'leave'])
def test_completed_login_does_not_take_over_a_new_context(login, app, idle, event):
    e = login('emby', idle=idle)
    e.view.osd.worker.join(2)
    assert not e.view.osd.worker.is_alive()
    assert app.store.source_snapshot(e.source.id)[1] != e.old
    if event == 'leave':
        event = 'view' if idle else 'hide'
    e.interrupt(event)
    pump(e)
    assert not e.view.actions and len(e.state.opened) == 1


@pytest.mark.parametrize('provider', ['emby', 'jellyfin', 'plex'])
def test_permission_error_does_not_sign_in_or_open_episodes(login, provider):
    e = login(provider, error='PAN_SERVER_FORBIDDEN')
    pump(e)
    assert '检查账号' in e.props[K.NEXT_EPISODE]
    assert e.view.actions == ['Dialog.Close(videoosd)', 'RunScript(script.bobbi.setup,accounts,servers)']
    assert not e.steps and len(e.state.opened) == 1


@pytest.mark.parametrize('wrong', ['request', 'generation'])
def test_stale_stop_cannot_dismiss_a_confirmed_login(login, wrong):
    e = login('emby', idle=True)
    e.view.osd.worker.join(2)
    assert not e.view.osd.worker.is_alive()
    request = 'e' * 32 if wrong == 'request' else e.row.request_id
    epoch = e.row.generation - 1 if wrong == 'generation' else e.row.generation
    e.actor.events.put((request, epoch, 'STOPPED'))
    pump(e)
    assert not e.row.recovery.blocked
    assert len(e.view.actions) == 1 and 'emby_page' in e.view.actions[0]


@pytest.mark.parametrize('before', ['same_token', 'lost_reply'])
def test_no_navigation_on_an_unconfirmed_or_unchanged_login(login, before):
    e = login('emby', before=before)
    pump(e)
    assert e.steps == ['register'] and not e.view.actions
    assert len(e.messages) == 1 and '登录失败' in e.messages[0][1]
    assert len(e.state.opened) == 1


def test_a_paused_renewal_returns_to_episodes_without_resuming_or_reselecting(login):
    e = login('jellyfin', paused=True)
    pump(e)
    assert e.state.paused and e.state.playing and e.lookups == [1]
    assert len(e.view.actions) == 2 and 'emby_page' in e.view.actions[1]
    assert len(e.state.opened) == 1


@pytest.mark.parametrize('stopped', [False, True])
def test_consent_to_a_tv_code_survives_the_auto_next_timer_but_not_stop(login, app, stopped):
    waiting, release = Event(), Event()

    def hold(path):
        if path == '/api/v2/pins/785':
            waiting.set()
            assert release.wait(5)
    app.wire.before = hold
    e = login('plex', idle=True)
    try:
        assert waiting.wait(2)
        e.clock[0] += 30
        e.actor.tick()
        assert e.row.state == 'retired'
        if stopped:
            e.interrupt('stop')
            e.actor.tick()
    finally:
        release.set()
    pump(e)
    assert e.steps.count('save') == int(not stopped)
    assert len(e.view.actions) == int(not stopped)
    if not stopped:
        assert 'emby_page' in e.view.actions[0]
    assert len(e.state.opened) == 1


@pytest.mark.parametrize('provider,name,action', [
    ('emby', 'Emby', 'Sign in again'), ('jellyfin', 'Jellyfin', 'Sign in again'), ('plex', 'Plex', 'Link TV code')])
def test_english_login_action_names_the_right_provider(product, provider, name, action):
    from lib.utils.player.next_source_picker import episode_action
    result = NextResolution('auth', detail='PAN_SERVER_UNAUTHORIZED')
    assert episode_action(result, 1, {'_owned_source': {'provider': provider}}, True) == (
        'login', name + ' sign-in expired', action)
