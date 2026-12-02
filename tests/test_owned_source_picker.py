"""Two independently registered server libraries, real catalog DB and picker pool."""
from types import SimpleNamespace
from uuid import uuid4
from pathlib import Path
import sys
import pytest

from bobbi_core.file_ref import from_selected
from bobbi_core.server_ref import file_id
from bobbi_core.source_list_session import SourceListSession
from bobbi_platform import catalog_picker as cp
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'))
from lib.clients import owned_sources as owned
from lib.utils.general.cinema_source_rank import rank_sources
from lib.utils.general.source_platform import source_libraries
from test_media_library_index import index, insert, command


@pytest.fixture
def scene(index, tmp_path):
    target = owned.target_for({'tmdb_id': 42}, 'movies', {})
    service = SimpleNamespace(index=index, _registry=lambda: Registry(tmp_path/'libraries.sqlite3'))
    rows = {}
    for provider, res in [('jellyfin', '720p'), ('emby', '1080p')]:
        expected = dict(provider=provider, account_id=provider+':'+'a'*64, authenticated=True,
                        epoch=0, source_id='1'*32, generation='2'*64)
        registry = service._registry()
        try:
            directory = registry.save_directory('收藏', expected, 'folder')['id']
        finally:
            registry.close()
        selected = dict(file_id=file_id('entry','version','part'), server_id='server',
            directory=False, name='Same.Film.'+res+'.mkv', size=100)
        ref = from_selected(expected, selected, 'folder')
        insert(index, [ref], directory, expected)
        rows[provider] = expected, ref, directory

    def confirm(provider, kind='movie', tmdb_id=42):
        expected, ref, _ = rows[provider]
        cmd = command(ref, revision=index.item(expected, ref['id'])['revision'])
        cmd['mapping'].update(kind=kind, title='Same Film', tmdb_id=tmdb_id,
            season=0 if kind=='tv' else None, episode=1 if kind=='tv' else None)
        assert index.apply(expected, uuid4().hex, [cmd])['items'][0]['status']=='applied'

    def cards(provider, target=target):
        expected = rows[provider][0]
        def call(action, body, timeout):
            assert action=='catalog_picker_variants' and body==dict(provider=provider, target=target)
            return cp.project(index, expected, target, cp.registered(service, expected))
        return owned.candidates((None, None, call), provider, target)
    return SimpleNamespace(target=target, rows=rows, service=service, confirm=confirm, cards=cards)


def test_late_higher_quality_and_two_named_scope_filters(scene):
    s = scene
    s.confirm('jellyfin')
    ctx = dict(ids={'tmdb_id':42}, mode='movies', query='Same Film')
    pool = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    pool.publish(pool.epoch, 'jellyfin', s.cards('jellyfin'))
    assert not s.cards('emby')  # Same filename/title is not a binding.
    s.confirm('emby')
    pool.publish(pool.epoch, 'emby', s.cards('emby'))
    sources = [row for _, row in pool.snapshot()['entries']]
    assert [r.indexer for r in sources]==['Emby','Jellyfin']
    assert [list(source_libraries(r).values()) for r in sources]==[['收藏 · Emby'], ['收藏 · Jellyfin']]
    assert set(source_libraries(sources[0])).isdisjoint(source_libraries(sources[1]))
    assert all(not r.url and '://' not in repr(r) for r in sources)
    s.confirm('emby', tmdb_id=43)
    assert not s.cards('emby')
    expected, ref, _ = s.rows['emby']
    with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
        CatalogService._single_selection(s.service, expected, ref['id'], {'picker_match':sources[0].match})


def test_episode_number_and_absent_or_removed_membership_cannot_borrow_other_library(scene):
    s = scene
    p='jellyfin'
    s.confirm(p, kind='tv')
    expected, ref, first = s.rows[p]
    target = owned.target_for({'tmdb_id':42}, 'tv', {'season':0,'episode':1})
    assert not s.cards(p) and not s.cards(p, dict(target, episode=2))
    second_registry=s.service._registry()
    try:
        second=second_registry.save_directory('第二目录', expected, 'other')['id']
    finally:
        second_registry.close()
    insert(s.service.index, [ref], second, expected)
    row, = s.cards(p, target)
    assert set(row.match['libraries'])=={first,second}
    CatalogService._single_selection(s.service, expected, ref['id'], {'picker_match':row.match})
    insert(s.service.index, [], first, expected)
    row2, = s.cards(p, target)
    assert row2.match['libraries']==[second]
    with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
        CatalogService._single_selection(s.service, expected, ref['id'], {'picker_match':row.match})
    registry=s.service._registry()
    try:
        registry.remove_directory(second)
    finally:
        registry.close()
    assert not s.cards(p, target)
    with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
        CatalogService._single_selection(s.service, expected, ref['id'], {'picker_match':row2.match})


def test_foreign_or_revoked_account_cannot_show_or_open_files(scene):
    s=scene
    s.confirm('emby')
    expected, ref, directory=s.rows['emby']
    foreign=dict(expected, account_id='emby:'+'e'*64)
    target=s.target
    assert not cp.project(s.service.index, foreign, target, {directory:'wrong'})['items']
    row,=s.cards('emby')
    window=SimpleNamespace(source_session=SimpleNamespace(indexed_transport=(
        SimpleNamespace(is_current=lambda:False),None,None)), _native_owner=True)
    assert not owned.play_selected(window,row)
