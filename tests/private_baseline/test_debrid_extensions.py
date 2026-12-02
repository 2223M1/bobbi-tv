import pytest
from types import SimpleNamespace
from lib.clients.debrid.common import is_direct_playable_file
from lib.utils.general import utils
from lib.clients.debrid.realdebrid import RealDebridHelper


@pytest.mark.parametrize('suffix', ['', '|', '||'])
def test_last_video_is_selectable_and_nonvideo_does_not_match_empty_suffix(monkeypatch, suffix):
    monkeypatch.setattr(utils, 'getSupportedMedia', lambda _: '.mkv|.ZIP|.M2TS' + suffix)
    assert utils.supported_video_extensions() == ['.mkv', '.m2ts']
    assert is_direct_playable_file('feature.M2TS')
    assert not is_direct_playable_file('notes.nfo') and not is_direct_playable_file('archive.ZIP')
    selected = []
    helper = SimpleNamespace(client=SimpleNamespace(select_files=lambda *args:selected.append(args)))
    RealDebridHelper.handle_file_selection(helper, {'id': 9, 'files': [
        {'id': 1, 'path': 'notes.nfo'}, {'id': 7, 'path': 'movie.M2TS'}]}, is_pack=True)
    assert selected == [(9, '7')]
