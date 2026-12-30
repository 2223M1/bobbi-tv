"""Chapter evidence only defers an existing, read-only next episode notice."""
import sys

import pytest

from bobbi_core.ui_properties import OsdProperties as K
from bobbi_platform.osd_media import server_projection
from test_next_episode_prompt import episodes, pad, product


@pytest.fixture
def chapters(episodes, monkeypatch):
    e = episodes
    e.labels = {'Player.ChapterCount': '03', 'Player.Chapter': '03',
                'Player.Chapters': '0.00000,75.00000,75.00000,96.50000'}
    e.reads = []

    def read(key):
        if key.startswith('Player.Chapter'):
            e.reads.append(key)
        return e.labels.get(key, '')

    monkeypatch.setattr(sys.modules['xbmc'], 'getInfoLabel', read)
    return e


def test_clock_delays_even_a_demuxer_already_reporting_the_last_chapter(chapters):
    e = chapters
    e.move(880)
    assert len(e.calls) == 1 and not e.reads  # Prefetch still follows its own clock.
    e.move(950)
    e.move(964.99)
    assert K.NEXT_CARD not in e.props and e.props[K.NEXT_CHOICE] == 'auto'
    e.move(965)
    assert e.props[K.NEXT_CARD] == 'notice'
    e.move(974.99)
    assert e.props[K.NEXT_CARD] == 'notice'
    e.move(975)
    assert K.NEXT_CARD not in e.props
    e.move(990)
    assert e.props[K.NEXT_CARD] == 'countdown'
    assert e.reads.count('Player.Chapters') == e.reads.count('Player.ChapterCount') == 1
    assert len(e.calls) == len(e.state.opened) == 1 and not e.view.actions
    e.actor.player.onPlayBackSeek(960000, -30000)
    e.move(960)
    assert K.NEXT_CARD not in e.props
    e.move(970)
    assert e.props[K.NEXT_CARD] == 'notice'
    # Natural playback after the backward seek must move in the last chapter.
    e.clock[0] += 28
    e.move(998)
    e.clock[0] += 1.5
    e.finish()
    assert len(e.state.opened) == 2 and len(e.calls) == 2 and e.calls[-1]['_continuation_final']


@pytest.mark.parametrize('count,current,hidden', [
    ('03', '2', True), ('3', '03', False), ('00', '00', False), ('', '', False),
    ('x', '02', False), ('3', '00', False), ('3', '4', False), ('3', '2.0', False),
])
def test_kodi_index_fallback_without_a_usable_range_table(chapters, count, current, hidden):
    e = chapters
    e.labels.update({'Player.Chapters': '0,90,80,92', 'Player.ChapterCount': count,
                     'Player.Chapter': current})
    e.move(950)
    assert (K.NEXT_CARD not in e.props) == hidden
    e.labels['Player.Chapter'] = '03'
    e.move(970)
    if hidden:
        assert e.props[K.NEXT_CARD] == 'notice'
    assert len(e.calls) == 1 and len(e.state.opened) == 1


@pytest.mark.parametrize('cut,seconds,delayed', [('A', 1000, True), ('B', 1000, False), ('A', 1200, False)])
def test_only_selected_edit_can_delay_for_a_post_credits_chapter(chapters, cut, seconds, delayed):
    e = chapters
    e.labels.clear()
    hints = server_projection(dict(MediaSources=[
        dict(Id='A', RunTimeTicks=seconds * 10**7, Chapters=[
            dict(MarkerType='CreditsStart', StartPositionTicks=960 * 10**7),
            dict(Name='After credits', StartPositionTicks=996 * 10**7)]),
        dict(Id='B')]), cut)
    e.manual('c', _osd=hints)
    e.move(990)
    assert (K.NEXT_CARD not in e.props) == delayed
    e.move(996)
    assert e.props[K.NEXT_CARD] == 'countdown'
    assert not e.view.actions and len(e.calls) == 1
    e.state.playing = False
    e.actor.player.onPlayBackStopped()
    e.actor.tick()
    assert not e.state.saved[-1]['completed'] and len(e.state.opened) == 2


def test_stop_choice_while_hidden_still_cancels_the_handoff(chapters):
    e = chapters
    e.move(952)
    assert K.NEXT_CARD not in e.props
    e.view.open()
    e.view.tap('stop_after')
    e.move(993)
    assert K.NEXT_CARD not in e.props and e.props[K.NEXT_CHOICE] == 'stop'
    e.finish()
    assert len(e.calls) == len(e.state.opened) == 1 and not e.view.actions


@pytest.mark.parametrize('confirm', [True, False])
def test_stale_index_never_grants_or_denies_continuation(chapters, confirm):
    e = chapters
    e.labels.update({'Player.Chapters': '', 'Player.Chapter': '02'})
    e.finish()
    e.child(1)
    e.move(998)
    assert K.NEXT_CARD not in e.props and e.props[K.NEXT_CHOICE] == 'ask'
    if confirm:
        e.view.open()
        e.view.tap('continue_next')
        assert e.props[K.NEXT_CHOICE] == 'confirmed' and len(e.state.opened) == 2
    e.finish()
    assert len(e.state.opened) == 2 + int(confirm)
    assert not e.view.actions


def test_another_episode_cannot_inherit_chapters_or_the_previous_decision(chapters):
    e = chapters
    e.move(951)
    assert K.NEXT_CARD not in e.props
    e.labels.clear()
    e.manual('c')
    e.move(951)
    assert e.props[K.NEXT_CARD] == 'notice'
    e.actor.host.accounts.is_current = lambda _: False
    e.move(997)
    assert not any(k.startswith(K.NEXT_PREFIX) for k in e.props)
    assert len(e.state.opened) == 2 and not e.view.actions


def test_unavailable_labels_preserve_selected_credits_and_user_timing(chapters, monkeypatch):
    e = chapters

    def unavailable(key):
        if key.startswith('Player.Chapter'):
            raise RuntimeError('no chapter API')
        return ''

    monkeypatch.setattr(sys.modules['xbmc'], 'getInfoLabel', unavailable)
    hints = dict(duration_ms=1000000, markers=dict(credits=970000))
    e.manual('c', _osd=hints)
    e.move(950)
    assert K.NEXT_CARD not in e.props
    e.move(970)
    assert e.props[K.NEXT_CARD] == 'notice'
    e.settings.update(playnext_time=20)
    e.manual('d', _osd=hints)
    e.move(970)
    assert K.NEXT_CARD not in e.props
    e.move(980)
    assert e.props[K.NEXT_CARD] == 'notice'


def test_no_chapter_reads_for_a_disabled_prompt_even_with_prefetch(chapters):
    e = chapters
    e.settings.update(autoscrape_next_episode=True, playnext_dialog_enabled=False)
    e.manual('c')
    e.move(997)
    assert len(e.calls) == 1 and not e.reads and K.NEXT_CARD not in e.props


def test_changing_stream_while_reading_discards_the_old_table(chapters, monkeypatch):
    e = chapters
    kodi = sys.modules['xbmc']
    read = kodi.getInfoLabel

    def changing(key):
        if key == 'Player.Chapters':
            e.actor.player.onAVChange()
            return '0,15,15,80'
        return read(key)

    e.move(880)
    with monkeypatch.context() as replaced:
        replaced.setattr(kodi, 'getInfoLabel', changing)
        e.move(951)
        assert K.NEXT_CARD not in e.props
    e.move(952)
    assert K.NEXT_CARD not in e.props
    e.move(965)
    assert e.props[K.NEXT_CARD] == 'notice'
    assert len(e.calls) == len(e.state.opened) == 1
