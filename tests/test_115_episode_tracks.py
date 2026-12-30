"""A stock player can restore a user-picked stream that also happens to be the default."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bobbi_core.prepared_transport import verified_playback
from bobbi_platform import kodi
from fake_kodi_host import ListItem
from test_115_episode_resume import episode
from test_startup_track_preferences import handoff, pad, product, tracks


@pytest.fixture
def chain(tracks, product, monkeypatch):
    p, actor = tracks, product.actor
    actor.session.next_loader = None
    product.account.clear()
    product.account.update(episode()['_account'])
    p.settings['auto_audio'] = False
    p.audio_rows = [dict(index=i, language=code, isdefault=not i, isoriginal=bool(i))
                    for i, code in enumerate(('eng', 'jpn'))]
    p.sub_rows = [dict(index=i, language=code, isdefault=not i) for i, code in enumerate(('eng', 'chi'))]
    p.qualification = 'a' * 64
    actor.host.preparation = SimpleNamespace(claim_video=lambda *_: (p.qualification, uuid4().hex, ()))
    original = kodi.rpc

    def rpc(method, params):
        result = original(method, params)
        if method == 'Player.SetSubtitle':
            target = params['subtitle']
            p.visible = target != 'off'
            if type(target) is int:
                p.sub = target
        return result

    p.osd.rpc = rpc
    monkeypatch.setattr(kodi, 'rpc', rpc)

    def play(number, *, audio=0, subtitle=0, visible=True, fresh=False, replace=False, cut='b', **changes):
        p.audio, p.sub, p.visible = audio, subtitle, visible
        p.actions.clear()
        data = dict(episode(number, cut=cut), _account=product.account.copy(), request_id=uuid4().hex, **changes)
        if replace:
            data.update(autoplay=False, playnext_context=False, _episode_bookmark=None)
            actor.dispatch(dict(operation='select', account=product.account, request_id=data['request_id'],
                                replace_request=p.row.request_id))
            handoff(product, data)
        elif fresh:
            actor.session.select(data['request_id'], product.account)
            handoff(product, data)
        else:
            direction = 1 if number > p.row.data['tv_data']['episode'] else -1
            assert actor.open_next(data, direction=direction, require_current=lambda: None) == 'submitted'
            p.state.url, p.state.item = p.state.opened[-1]
            actor.tick()  # The actual stream table can be available before onAVStarted.
        p.start()
        p.row = actor.session.current
        assert verified_playback(p.row)

    def choose(kind, slot, *, confirm=True):
        p.open()
        p.panel(kind)
        p.pick(slot)
        assert getattr(p.row.tracks, 'manual_' + kind)
        p.active.clear()
        p.notify('Other.BobbiHide')
        actor.player.onAVChange()
        actor.tick()
        if confirm:
            for _ in range(2):
                product.clock[0] += 1.1
                actor.tick()

    p.play, p.choose = play, choose
    play(12, fresh=True)
    assert (p.audio, p.sub, p.visible) == (0, 1, True)
    return p


@pytest.mark.parametrize('change', ['url', 'off', 'episode', 'account', 'epoch', 'fresh', 'qualification'])
def test_selecting_original_edition_after_a_direct_source_change(chain, product, change):
    p = chain
    p.choose('audio', '1')
    p.choose('subtitle', 'toggle' if change == 'off' else '0')
    p.play(13 if change == 'episode' else 12, cut='c', replace=True,
           prepared_resource_id='a' * 64, _resume_offset_seconds=2)
    assert (p.audio, p.sub, p.visible) == (0, 1, True)
    if change == 'account':
        product.account['account_id'] = '115:' + 'e' * 64
    elif change == 'epoch':
        product.account['epoch'] += 1
    elif change == 'qualification':
        p.qualification = 'e' * 64
    p.play(12, fresh=change == 'fresh', replace=change != 'fresh', _resume_offset_seconds=39,
           url='http://127.0.0.1:24002/play/rotated')
    assert p.row.tracks.replacement is None
    if change in ('url', 'off'):
        assert p.audio == 1 and p.visible == (change != 'off')
        if p.visible:
            assert p.sub == 0
    else:
        assert p.audio == 0 and p.visible and p.sub == 1


@pytest.mark.parametrize('hidden', [False, True])
def test_osd_pick_survives_the_stock_player_restoring_the_same_episode(chain, hidden):
    p = chain
    p.choose('audio', '1')
    p.choose('subtitle', 'toggle' if hidden else '0')
    assert (p.audio, p.visible) == (1, not hidden)
    p.play(13)
    assert (p.audio, p.sub, p.visible) == (0, 1, True)
    p.play(12, audio=1, visible=not hidden, _resume_offset_seconds=39)
    assert (p.audio, p.sub, p.visible) == (1, 0, not hidden)
    assert not p.changes()
    assert all('_file_track_choices' not in row for row in p.state.saved)


@pytest.mark.parametrize('change', ['automatic', 'epoch', 'account', 'qualification', 'cut',
                                    'fresh', 'changed_track', 'ambiguous', 'unconfirmed'])
def test_an_unproven_pick_never_suppresses_automatic_chinese(chain, product, change):
    p = chain
    if change != 'automatic':
        p.choose('subtitle', '0', confirm=change != 'unconfirmed')
    p.play(13)
    if change == 'epoch':
        product.account['epoch'] += 1
    if change == 'account':
        product.account['account_id'] = '115:' + 'd' * 64
    if change == 'qualification':
        p.qualification = 'f' * 64
    if change == 'changed_track':
        p.sub_rows[0]['language'] = 'fra'
    if change == 'ambiguous':
        p.sub_rows.append(dict(p.sub_rows[0], index=2))
    p.play(12, fresh=change == 'fresh', cut='d' if change == 'cut' else 'b', _resume_offset_seconds=39)
    assert p.visible and p.sub == 1


def test_two_episodes_can_each_keep_their_own_choices_on_repeated_returns(chain):
    p = chain
    p.settings['auto_audio'] = True
    p.choose('audio', '0')
    p.choose('subtitle', '0')
    p.play(13)
    assert (p.audio, p.sub, p.visible) == (1, 1, True)
    p.choose('subtitle', 'toggle')
    for _ in range(2):
        p.play(12)
        assert (p.audio, p.sub, p.visible) == (0, 0, True) and not p.changes()
        p.play(13)
        assert (p.audio, p.visible) == (1, False)
        assert [params['subtitle'] for method, params in p.changes() if method == 'Player.SetSubtitle'] == ['off']


def test_explicit_tracks_follow_unique_descriptions_on_a_new_url_with_new_indices(chain):
    p = chain
    p.sub_rows.append(dict(index=2, language='spa'))
    p.choose('audio', '1')
    p.choose('subtitle', '2')
    p.play(13)
    p.audio_rows[1:] = [dict(index=1, language='fra'), dict(p.audio_rows[1], index=2)]
    p.sub_rows[1:] = [dict(p.sub_rows[2], index=1), dict(p.sub_rows[1], index=2)]
    p.play(12, _resume_offset_seconds=39, url='http://127.0.0.1:24002/play/renewed')
    assert (p.audio, p.sub, p.visible) == (2, 1, True) and len(p.changes()) == 2


@pytest.mark.parametrize('during', ['refused', 'changed', 'stale_av', 'old_receipt'])
def test_a_setter_needs_two_independent_observations_of_the_osd_target(chain, product, during):
    p = chain
    p.choose('subtitle', '0', confirm=False)
    if during == 'refused':
        p.sub = 1
    product.clock[0] += 1.1
    p.actor.tick()
    if during == 'changed':
        p.sub = 1
    if during == 'stale_av':
        p.actor.player.onAVStarted()
    if during == 'old_receipt':
        p.row.preparation.binding = p.row.preparation.binding._replace(qualification='e' * 64)
    product.clock[0] += 1.1
    p.actor.tick()
    p.play(13)
    p.play(12)
    assert p.visible and p.sub == 1


@pytest.mark.parametrize('during', ['before', 'during', 'lost', 'revoked', 'attachment'])
def test_a_phone_change_or_a_lost_reply_during_restore_cannot_trigger_a_second_setter(chain, monkeypatch, during):
    p = chain
    p.choose('subtitle', 'toggle')
    p.play(13)
    original = kodi.rpc
    reads = []

    def rpc(method, params):
        if method == 'Player.GetProperties':
            reads.append(method)
            if len(reads) == 2:
                if during == 'during':
                    p.sub = 1
                if during == 'revoked':
                    current = p.actor.session.current.preparation
                    current.binding = current.binding._replace(qualification='e' * 64)
                if during == 'attachment':
                    p.sub_rows.append(dict(index=2, name='new.srt', language='eng'))
        result = original(method, params)
        if method == 'Player.SetSubtitle' and during == 'lost':
            raise OSError('lost reply')
        return result

    monkeypatch.setattr(kodi, 'rpc', rpc)
    p.play(12, subtitle=int(during == 'before'))
    p.actor.player.onAVChange()
    p.actor.tick()
    assert len(p.changes()) == (1 if during == 'lost' else 0)
    assert p.visible == (during != 'lost')


def test_a_new_manual_sidecar_overrides_the_previous_off(chain):
    p = chain
    p.choose('subtitle', 'toggle')
    p.play(13)
    p.play(12, subtitles_path=['manual.ass'])
    assert p.visible and not p.changes()


@pytest.mark.parametrize('visible', [True, False])
def test_a_late_table_preserves_the_english_default_and_a_new_phone_off(chain, visible):
    p = chain
    p.choose('subtitle', '0')
    p.play(13)
    p.actor.start_discovery = lambda *_: False
    rows, p.sub_rows = p.sub_rows, []
    p.play(12, subtitle=None)
    p.sub_rows, p.sub, p.visible = rows, 0, visible
    p.actor.player.onAVChange()
    p.actor.tick()
    assert p.visible == visible and p.sub == 0 and not p.changes()


def test_a_late_audio_table_is_independent_of_an_already_restored_subtitle(chain):
    p = chain
    p.choose('audio', '1')
    p.choose('subtitle', '0')
    p.play(13)
    rows, p.audio_rows = p.audio_rows, []
    p.play(12, _resume_offset_seconds=39)
    p.audio_rows = rows
    p.actor.player.onAVChange()
    p.actor.tick()
    assert (p.audio, p.sub, p.visible) == (1, 0, True) and len(p.changes()) == 1


def test_a_queryless_rpc_label_still_requires_the_exact_live_player_item(chain, monkeypatch):
    p = chain
    original = kodi.rpc
    monkeypatch.setattr(ListItem, 'getPath', lambda item: item.path, raising=False)

    def rpc(method, params):
        result = original(method, params)
        if method == 'Player.GetItem':
            result['item']['file'] = p.state.url.partition('?')[0]
        return result

    p.osd.rpc = rpc
    monkeypatch.setattr(kodi, 'rpc', rpc)
    base = 'http://127.0.0.1:24001/static/http/member'
    p.play(13, url=base + '?first')
    p.choose('subtitle', '0')
    p.play(12)
    assert p.sub == 1
    p.play(13, url=base + '?new')
    assert p.visible and p.sub == 0 and not p.changes()


def test_a_long_chain_only_keeps_the_last_eight_manually_selected_files(chain):
    p = chain
    for number in range(12, 21):
        if number > 12:
            p.play(number)
        p.choose('subtitle', '0')
    assert len(p.row.tracks.precise) == 8
    p.play(12)
    assert p.sub == 1
    p.play(13)
    assert p.sub == 0


@pytest.mark.parametrize('case', ['native', 'different', 'ambiguous', 'already_active', 'later_change',
                                  'not_restored', 'revoked'])
def test_a_fast_pick_can_only_protect_an_independently_observed_native_restoration(chain, product, case):
    p = chain
    if case == 'ambiguous':
        p.sub_rows.append(dict(index=2, language='eng', name='Another English track'))
    if case == 'already_active':
        p.sub = 0
    if case == 'not_restored':
        p.sub_rows.append(dict(index=2, language='spa'))

    def decoder():
        if case == 'revoked':
            p.row.preparation.binding = p.row.preparation.binding._replace(qualification='e' * 64)
        return 'chi' if case == 'different' else p.sub_rows[p.sub]['language']

    p.actor.player.getSubtitles = decoder
    p.choose('subtitle', '2' if case == 'not_restored' else '0', confirm=False)
    product.clock[0] += .5
    p.actor.tick()
    if case == 'later_change':
        p.sub = 1
        product.clock[0] += .7
        p.actor.tick()
    p.play(13)
    assert p.visible and p.sub == 1
    p.play(12, _resume_offset_seconds=39)
    assert p.visible and p.sub == (0 if case == 'native' else 1)
    assert len(p.changes()) == (0 if case == 'native' else 1)
