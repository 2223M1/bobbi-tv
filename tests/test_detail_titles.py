"""Exercise the cards and the existing detail reader with a local Kodi host."""
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bobbi_platform import emby_dynamic
from test_personal_catalog import card, catalog, plugin

READER = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/scripts/detail_plot.py'
WIDE = 'Bobbi.Title.Wide'


@pytest.mark.parametrize('name,wide', [
    ('Night Run', False), ('海'*18, False), ('海'*19, True),
    ('a'*36, True), ('i'*48, False), ('W'*21, True),
    ('A Wonderful Walk Across the World', False),
    ('WALKING WITH WOLVES UNDER THE MOON', True),
    ('THE MOUNTAINS WE CROSSED TOGETHER', True),
    ('THE WONDERFUL WORLD OF WATERWAYS', True),
    ('海风吹过夏日山谷的时候我们约好在下一次天亮以前一起回到灯塔', True),
])
def test_detail_layout_follows_the_same_headline_across_sources(catalog, name, wide):
    from lib.catalog_cards import paint

    public = Mock()
    paint(public, dict(kind='movie', dbtype='movie', id=42, trailer='', original='',
        work=name, title=name, zh='', en='', year=2026, genres=[], plot='', score=None))
    flags = dict(call.args for call in public.setProperty.call_args_list)
    assert bool(flags.get(WIDE)) == wide
    public.getVideoInfoTag().setTitle.assert_called_once_with(name)

    catalog.page['items'] = [dict(card(), display_title=name)]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    _, personal, _ = catalog.rows[0]
    assert personal.info['title'] == name and bool(personal.getProperty(WIDE)) == wide

    for provider in ('emby', 'jellyfin', 'plex'):
        source = SimpleNamespace(id='a'*32, name='Fixture', metadata={'provider': provider})
        for row in (dict(Type='Movie', Name=name), dict(Type='Episode', Name='Pilot', SeriesName=name)):
            row.update(Id='b'*32, IsFolder=False)
            projected = emby_dynamic.projection(row)
            target, _, props, *_ = emby_dynamic._card_playback(row, projected, source, 1, 'profile')
            (url, home, _), _ = emby_dynamic._home_card(
                row, projected, source, 1, 'profile', None, resume=False, multi_source=False)
            assert target == url and name not in url
            assert home.info['title'] == row['Name']
            assert bool(props.get(WIDE)) == bool(home.getProperty(WIDE)) == wide


@pytest.mark.parametrize('wide,plot', [(True, ''), (True, 'hidden'), (True, 'Plot'), (False, 'Plot')])
def test_reader_uses_the_full_labels_and_only_the_visible_plot(monkeypatch, wide, plot):
    title = '海'*35 + '末'
    english = 'The Wonderful Adventures of Two Young Astronomers and the Island at the Top of the World'
    fields = {'ListItem.Property(Bobbi.Title.Wide)': 'true' if wide else '',
              '$VAR[TitlePrimary]': title, '$VAR[TitleSecondary]': english,
              '$VAR[EpisodeTitle]': title, 'ListItem.Plot': plot, 'Control.GetLabel(986)': 'Read'}
    kodi = SimpleNamespace(getInfoLabel=fields.__getitem__, getLocalizedString={20370: 'hidden'}.__getitem__,
                           getCondVisibility=lambda key: key == 'Control.HasFocus(986)')
    dialog = Mock()
    gui = SimpleNamespace(getCurrentWindowDialogId=lambda: 12003, Dialog=lambda: dialog)
    monkeypatch.setitem(sys.modules, 'xbmc', kodi)
    monkeypatch.setitem(sys.modules, 'xbmcgui', gui)
    runpy.run_path(str(READER))
    expected = title + '\n' + english if wide else ''
    if plot == 'Plot':
        expected += ('\n\n' if wide else '') + plot
    dialog.textviewer.assert_called_once_with('Read', expected)
    gui.getCurrentWindowDialogId = lambda: 10000
    runpy.run_path(str(READER))
    assert dialog.textviewer.call_count == 1
