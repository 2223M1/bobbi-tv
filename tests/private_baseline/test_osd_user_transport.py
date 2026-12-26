"""Stock sidebar controls and saved keymaps execute against the observed Kodi item."""
import sys
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'


@pytest.fixture
def sidebar(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    from lib.services import osd_playback
    from bobbi_platform import kodi, playback_client
    state = SimpleNamespace(proof='a' * 64, current=True, filename='/movie-A.mkv', calls=[], notices=[],
                            answer='62', confirm=True, paused=False, on_dialog=lambda: None)
    def rpc(method, body):
        if method == 'Player.GetActivePlayers':
            return [dict(type='video', playerid=1)]
        if method == 'Player.GetItem':
            return dict(item=dict(file=state.filename))
        state.calls.append((method, body))
    def call(action, body):
        assert action == 'standard_playback' and body == {'operation': 'video_context'}
        return dict(proof=state.proof)
    def numeric(*a):
        state.on_dialog()
        return state.answer
    def confirm(*a):
        state.on_dialog()
        return state.confirm
    binding = SimpleNamespace(is_current=lambda: state.current, require_current=lambda: None)
    monkeypatch.setattr(playback_client, 'capture_transport', lambda: (binding, None, call))
    monkeypatch.setattr(kodi, 'rpc', rpc)
    monkeypatch.setattr(osd_playback, '_notice', state.notices.append)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(executebuiltin=state.calls.append,
        getCondVisibility=lambda name: name.startswith('Player.Paused') and state.paused))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: SimpleNamespace(
        numeric=numeric, yesno=confirm)))
    state.run = osd_playback.run
    return state


@pytest.mark.parametrize('action', ['seek', 'confirm_stop'])
@pytest.mark.parametrize('field,value', [('filename', '/movie-B.mkv'), ('proof', 'c' * 64), ('current', False)])
def test_choice_does_not_rebase_after_dialog(sidebar, action, field, value):
    sidebar.on_dialog = lambda: setattr(sidebar, field, value)
    sidebar.run(action)
    assert sidebar.notices == ['rejected']
    assert not any(isinstance(item, tuple) for item in sidebar.calls)


def test_cancelled_confirmation_and_empty_seek_leave_the_player_untouched(sidebar):
    sidebar.confirm = False
    sidebar.answer = ''
    sidebar.run('confirm_stop')
    sidebar.run('seek')
    assert sidebar.calls == ['Dialog.Close(1126,true)'] and not sidebar.notices


def test_seek_uses_absolute_time_and_resume_never_pauses(sidebar):
    sidebar.run('resume')
    assert not sidebar.calls
    sidebar.paused = True
    sidebar.run('resume')
    sidebar.run('seek')
    assert sidebar.calls == [('Player.PlayPause', dict(playerid=1, play=True)),
                             ('Player.Seek', dict(playerid=1, value={'time':
                                 dict(hours=0, minutes=1, seconds=2, milliseconds=0)}))]


def test_saved_action_and_resident_paths_are_exclusive():
    root = ET.parse(SKIN / 'custom_1126_Confirm.xml').getroot()
    actions = root.findall('onload')
    assert actions[0].get('condition') == '!$EXP[StockOSD] | !Player.HasVideo'
    assert actions[1].get('condition') == '$EXP[StockOSD] + Player.HasVideo'
    assert 'BobbiConfirm' in actions[1].text
    assert 'Skin.ResetSettings' not in ET.tostring(root, encoding='unicode')
    for name in ('PlayerControls.xml', 'Includes_Compatibility.xml'):
        nodes = list(ET.parse(SKIN / name).iter('onclick'))
        for action in ('stop', 'toggle_pause'):
            assert any(n.text == 'RunScript(plugin.video.bobbi,bobbi_osd=' + action + ')'
                       and n.get('condition') == 'Player.HasVideo' for n in nodes)
        for builtin in ('PlayerControl(Play)', 'PlayerControl(Stop)'):
            assert any(n.text == builtin and n.get('condition') == '!Player.HasVideo' for n in nodes)
            assert any(n.text == builtin and n.get('condition') is None for n in nodes)


@pytest.mark.parametrize('multi,boundaries,expected', [
    (True,'0.00000,50.00000','PlayerControl(Next)'),
    (False,'','PlayerControl(Next)'),
    (False,'0.00000,50.00000',('Player.Seek',dict(playerid=1,value={'time':dict(hours=0,minutes=0,seconds=12,milliseconds=0)}))),
])
def test_saved_chapter_command_uses_stock_queue_or_the_bound_file(sidebar,multi,boundaries,expected):
    kodi = sys.modules['xbmc']
    kodi.Player=lambda: SimpleNamespace(getTotalTime=lambda:24.,getTime=lambda:3.,
                                       getPlayingFile=lambda:sidebar.filename)
    kodi.getCondVisibility=lambda cond: multi and 'Playlist.Length(video)' in cond
    kodi.getInfoLabel={'Player.Chapters':boundaries, 'Player.ChapterCount':'02'}.__getitem__
    sidebar.run('chapter_next')
    assert sidebar.calls==[expected]


@pytest.mark.parametrize('changed', [None, 'proof', 'filename'])
def test_single_native_seek_keeps_subseconds_and_rechecks_the_bound_file(sidebar, monkeypatch, changed):
    from bobbi_platform import local_sidecars
    kodi = sys.modules['xbmc']
    kodi.Player = lambda: SimpleNamespace(getTotalTime=lambda: 24.021, getTime=lambda: 2.918,
                                         getPlayingFile=lambda: sidebar.filename)
    kodi.getInfoLabel = {'Player.Chapters': '0.00000,41.63024', 'Player.ChapterCount': '02'}.__getitem__
    def refine(path, seconds, points):
        assert (path, seconds, points) == ('/movie-A.mkv', 24.021, (10000,))
        if changed:
            setattr(sidebar, changed, 'b' * 64 if changed == 'proof' else '/movie-B.mkv')
        return (10500,)
    monkeypatch.setattr(local_sidecars, 'local_chapters', refine)
    sidebar.run('chapter_next')
    target = dict(hours=0, minutes=0, seconds=10, milliseconds=500)
    assert sidebar.calls == ([] if changed else [('Player.Seek', dict(playerid=1, value={'time': target}))])
    assert sidebar.notices == (['unavailable'] if changed else [])
