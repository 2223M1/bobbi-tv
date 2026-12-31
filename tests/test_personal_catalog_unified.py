"""One real renderer for native and typed scopes; metadata has no file authority."""
from contextlib import closing, contextmanager
from dataclasses import replace
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from unittest.mock import MagicMock

import pytest

from bobbi_platform.libraries import Registry
from test_library_plugin import plugin
from test_personal_catalog import catalog, card
from test_catalog_query import index, confirm
from test_media_library_index import scope, ref, insert
from test_scan_source_ports import cd2, mounted_ui, scan, movie


@pytest.fixture
def real_metadata(catalog, monkeypatch, tmp_path):
    """Load shipped apply/hydrate; replace only Kodi, cache IO and the HTTP edge."""
    path = Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi/lib/clients/tmdb/frontend_metadata.py'
    spec = importlib.util.spec_from_file_location('_catalog_frontend_metadata', path)
    front = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, front)
    spec.loader.exec_module(front)
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata', front)
    show = dict(id=123, name='作品中文', original_name='Example show', original_language='en',
        translations=dict(translations=[dict(iso_639_1='zh', iso_3166_1='CN', data=dict(name='作品中文'))]),
        poster_path='/work.jpg', backdrop_path='/background.jpg')
    store = {front.PREFIX + 'tv:123': dict(refresh_after=1e20, data=show)}
    cache = SimpleNamespace(get=store.get, set=lambda key, value, ttl: store.update({key: value}))
    from contextlib import nullcontext
    from bobbi_platform.paths import ProfileBinding
    monkeypatch.setitem(sys.modules, 'lib.db.cached', SimpleNamespace(cache=cache,
        request_profile=lambda: ProfileBinding(lambda addon: tmp_path / addon), cache_profile=lambda _: nullcontext()))
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='history',
        FileHistory=lambda: SimpleNamespace(database=SimpleNamespace(get_key_checked=lambda key: {}))))
    monkeypatch.setitem(sys.modules, 'lib.utils.tmdb_init', SimpleNamespace(ensure_tmdb_init=lambda: None))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.logging', SimpleNamespace(kodilog=lambda *a: None))
    monkeypatch.setattr(front, '_fetch', lambda key: pytest.fail('Unexpected metadata HTTP: ' + key))
    gui = sys.modules['xbmcgui']
    original = gui.ListItem

    class Item(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.label2, self.tag = '', MagicMock()
        def setLabel(self, value): self.label = value
        def getLabel2(self): return self.label2
        def getVideoInfoTag(self): return self.tag

    monkeypatch.setattr(gui, 'ListItem', Item)
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(xbmc, 'LOGWARNING', 2, raising=False)
    monkeypatch.setattr(xbmc, 'Player', lambda: SimpleNamespace(isPlayingVideo=lambda: False))
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda _: False, raising=False)
    labels = {}
    monkeypatch.setattr(xbmc, 'getInfoLabel', lambda key: labels.get(key, ''), raising=False)
    return SimpleNamespace(front=front, store=store, labels=labels, item=Item, catalog=catalog)


def test_mounted_cards_use_the_same_renderer_and_survive_remount(cd2, mounted_ui):
    service, source, _, mounts = cd2
    scan(cd2)
    params = dict(source=source.id, view='works')
    mounted_ui.catalog.execute(params, 17, mounted_ui.dispatch)
    before = [target for target, _, _ in mounted_ui.plugin.rows]
    assert before and all('plugin://plugin.video.bobbi/' in target for target in before)
    assert not any(action == 'pan_status' for action, _ in mounted_ui.calls)
    mounts[0]['generation'] = 'e' * 64
    mounted_ui.plugin.rows.clear()
    mounted_ui.catalog.execute(params, 17, mounted_ui.dispatch)
    assert [target for target, _, _ in mounted_ui.plugin.rows] == before
    assert all(item.properties['Bobbi.File.State'] == 'unverified' for _, item, _ in mounted_ui.plugin.rows)
    assert not mounted_ui.plugin.resolved


def test_changed_registered_root_cannot_publish_old_cards(cd2, mounted_ui):
    service, source, media, _ = cd2
    scan(cd2)
    def changed(action, body):
        if action == 'catalog_mount_query':
            store = Registry(service.root / 'libraries.sqlite3')
            try:
                store.save(replace(source, location=(media / 'Season 0').as_posix()))
            finally:
                store.close()
    mounted_ui.after_action = changed
    mounted_ui.catalog.execute(dict(source=source.id, view='works'), 17, mounted_ui.dispatch)
    assert not mounted_ui.plugin.rows
    assert mounted_ui.plugin.ended[-1][1]['succeeded'] is False


def test_cancel_at_progress_never_claims_and_single_click_needs_no_confirmation(cd2, mounted_ui, monkeypatch):
    scan(cd2)
    original = sys.modules['xbmcgui'].Dialog()
    monkeypatch.setattr(original, 'yesno', lambda *args: pytest.fail('unexpected confirmation'))
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: original)
    mounted_ui.cancelled = True
    mounted_ui.play(movie(cd2)['entity_id'])
    assert not any(ok for _,ok,_ in mounted_ui.plugin.resolved)
    assert not any(action == 'catalog_mount_claim' for action,_ in mounted_ui.calls)
    mounted_ui.cancelled = False
    mounted_ui.play(movie(cd2)['entity_id'])
    assert mounted_ui.plugin.resolved[-1][:2] == (17, True)
    assert sum(action == 'catalog_mount_claim' for action,_ in mounted_ui.calls) == 1


def test_mounted_menu_exposes_shared_management_and_explicit_scan(cd2, mounted_ui):
    source = cd2[1]
    mounted_ui.catalog.execute(dict(source=source.id), 17, mounted_ui.dispatch)
    routes = [dict(parse_qsl(urlsplit(target).query)) for target, _, _ in mounted_ui.plugin.rows]
    scoped = [row for row in routes if row.get('action') == 'personal_catalog_manage']
    assert mounted_ui.plugin.category == source.name
    assert [row.get('mode') for row in scoped] == ['scan', 'batch', 'search', 'filters', None]
    assert all('display_label' not in route and 'include_label' not in route for route in routes)
    assert [item.properties['Bobbi.Catalog.Glyph'] for _, item, _ in mounted_ui.plugin.rows[:2]] == ['scan', 'edit']
    assert all(not folder for _, _, folder in mounted_ui.plugin.rows[:2])
    assert all(row['source'] == source.id and len(row['namespace']) == 64 for row in scoped)


@pytest.mark.parametrize('action', ['mounted_root', 'mounted_browse', 'mounted_search',
                                  'mounted_play', 'mounted_jobs', 'mounted_scan', 'mounted_cancel'])
def test_legacy_routes_are_small_redirects_without_io(plugin, action):
    from bobbi_platform.mounted_catalog_ui import target
    values = dict(action=action, source='a'*32, object='b'*64, parent='c'*64, task='d'*32)
    url = target(values)
    assert url.startswith('plugin://plugin.video.bobbi/?')
    plugin.module.execute(17, values)
    assert not plugin.rows and not plugin.resolved
    assert plugin.calls == [('builtin', ('RunPlugin' if action in (
        'mounted_play', 'mounted_jobs', 'mounted_scan', 'mounted_cancel') else 'Container.Update') + '(' + url + ')')]


def test_public_metadata_enriches_card_without_searching_or_changing_route(catalog, monkeypatch):
    calls = []
    def apply(item, identifier, mode, data):
        calls.append((identifier, mode, data))
        item.setArt({'poster': 'https://image.tmdb.org/t/p/w342/public.jpg'})
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata', SimpleNamespace(
        apply=apply, flush=lambda: calls.append('flush')))
    catalog.page['items'] = [card(metadata_key='tmdb:tv:123', year=2026)]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    assert len(catalog.rows) == 1 and calls[0][:2] == (123, 'tv')
    target, item, _ = catalog.rows[0]
    assert item.art['poster'].endswith('public.jpg')
    assert item.properties['Bobbi.Metadata.Key'] == 'tv:123'
    assert 'tmdb' not in dict(parse_qsl(urlsplit(target).query))
    assert [a for a, _ in catalog.query_calls] == ['pan_status', 'catalog_query', 'pan_status']


@pytest.mark.parametrize('kind,expected', [('work', ''), ('file', 'true')])
def test_title_size_follows_the_final_work_or_file_name(real_metadata, kind, expected):
    catalog = real_metadata.catalog
    row = dict(card(kind, metadata_key='tmdb:tv:123'), display_title='海'*29)
    catalog.page['items'] = [row]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    _, item, _ = catalog.rows[0]
    assert item.getProperty('Bobbi.Title.zh') == ('作品中文' if kind == 'work' else row['display_title'])
    assert item.getProperty('Bobbi.Title.Wide') == expected


def test_real_apply_keeps_file_name_and_source_detail_in_actual_skin_fields(real_metadata):
    catalog = real_metadata.catalog
    row = card('file', metadata_key='tmdb:tv:123', year=2026)
    row['display_title'] = 'Example.S01E02.2160p.Remux.mkv'
    catalog.page['items'] = [row]
    catalog.catalog.execute(dict(catalog.params, view='files'), 17, catalog.rpc)
    target, item, folder = catalog.rows[0]
    assert not folder and target == catalog.catalog.card_target(row, catalog.account)[0]
    assert item.label == item.properties['Bobbi.Title.zh'] == item.properties['AM6B.Title.zh'] == row['display_title']
    assert item.label2 == item.properties['Bobbi.Library.Location'] == '已收录 · 夸克'
    item.tag.setTitle.assert_called_with(row['display_title'])
    item.tag.setOriginalTitle.assert_called_with('')
    assert all(item.properties[key] == '' for key in ('Bobbi.Title.en', 'AM6B.Title.en', 'AM6B.Title.original'))
    assert item.art['poster'].endswith('/w342/work.jpg')
    assert item.art['fanart'].endswith('/w1280/background.jpg')
    assert not catalog.resolved


@pytest.mark.parametrize('kind', ['season', 'episode'])
@pytest.mark.parametrize('changed', ['', 'directory', 'work', 'season'])
def test_season_hydration_preserves_the_current_card_and_enriches_the_next_visit(
        real_metadata, monkeypatch, kind, changed):
    front, catalog = real_metadata.front, real_metadata.catalog
    catalog.page['items'] = [card(kind, metadata_key='tmdb:tv:123', season=0, episode=2)]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    target, item, _ = catalog.rows[0]
    initial_art = item.art.copy()
    assert item.properties['Bobbi.Metadata.Key'] == 'tv:123'
    assert item.properties['Bobbi.Metadata.SeasonKey'] == 'tv:123:season:0'
    start = 'plugin://plugin.video.bobbi/?action=personal_catalog&scope=first&view=episodes'
    labels = real_metadata.labels
    labels.update({'Container.FolderPath': start,
        'ListItem.Property(Bobbi.Metadata.Key)': item.properties['Bobbi.Metadata.Key'],
        'ListItem.Property(Bobbi.Metadata.SeasonKey)': item.properties['Bobbi.Metadata.SeasonKey']})
    fetched = []
    def fetch(key):
        fetched.append(key)
        if changed == 'directory':
            labels['Container.FolderPath'] = start.replace('first', 'second')
        elif changed == 'work':
            labels['ListItem.Property(Bobbi.Metadata.Key)'] = 'tv:456'
        elif changed == 'season':
            labels['ListItem.Property(Bobbi.Metadata.SeasonKey)'] = 'tv:123:season:1'
        return dict(season_number=0, name='特别篇', poster_path='/specials.jpg',
            episodes=[dict(episode_number=2, name='特别篇二', still_path='/special-2.jpg')])
    monkeypatch.setattr(front, '_fetch', fetch)
    catalog.calls.clear()
    assert front.hydrate()
    assert fetched == ['tv:123:season:0'], 'Hot work data must not be fetched again'
    assert not catalog.calls and item.art == initial_art
    catalog.rows.clear()
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    new_target, refreshed, _ = catalog.rows[0]
    assert new_target == target
    assert refreshed.art['poster'].endswith('/w342/specials.jpg')
    if kind == 'episode':
        assert refreshed.art['thumb'].endswith('/w780/special-2.jpg')


@pytest.mark.parametrize('result', ['changed', 'unchanged', 'offline'])
def test_home_metadata_only_invalidates_stale_public_snapshots(real_metadata, monkeypatch, result):
    from bobbi_core.rail_properties import RailProperties as Rail
    front, catalog = real_metadata.front, real_metadata.catalog
    monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility', lambda cond: cond == 'Window.IsActive(home)')
    catalog.props[Rail.PUBLIC_VISIT] = 'old'
    original = real_metadata.store[front.PREFIX + 'tv:123']
    original['refresh_after'] = 0
    def fetch(key):
        assert key == 'tv:123'
        if result == 'offline':
            raise OSError('offline')
        return dict(original['data'], poster_path='/new.jpg') if result == 'changed' else original['data']
    monkeypatch.setattr(front, '_fetch', fetch)
    front._request('tv:123', True)
    front.flush()
    catalog.calls.clear()
    assert front.hydrate() is (result == 'changed')
    assert not catalog.calls
    assert (catalog.props[Rail.PUBLIC_VISIT] != 'old') is (result == 'changed')
    assert front.describe(123, 'tv')['poster'] == ('/new.jpg' if result == 'changed' else '/work.jpg')


@pytest.mark.parametrize('mounted', [False, True])
@pytest.mark.parametrize('view,kind', [('seasons', 'season'), ('episodes', 'episode')])
def test_catalog_hierarchy_publishes_existing_skin_content(real_metadata, mounted, view, kind):
    catalog = real_metadata.catalog
    expected = dict(reference_kind='mounted_path', source_id='c'*32, namespace='d'*64, generation='e'*64)
    rows = [card(kind, identifier=hex(number)[2:]*64, metadata_key='tmdb:tv:123',
        season=number if kind == 'season' else 1, episode=number if kind == 'episode' else None)
        for number in (1, 2)]
    catalog.page['items'] = rows
    params = dict(catalog.params, view=view, parent_entity_id='f'*64)
    rpc = catalog.rpc
    if mounted:
        params = dict(source=expected['source_id'], view=view, parent_entity_id='f'*64)
        def rpc(action, body):
            catalog.query_calls.append((action, deepcopy(body)))
            if action == 'catalog_mount_scope':
                return deepcopy(expected)
            if action == 'catalog_mount_query':
                return deepcopy(catalog.page)
            pytest.fail('Unexpected private/catalog mutation: '+action)
    catalog.catalog.execute(params, 17, rpc)
    assert len(catalog.rows) == 2
    # Public metadata intentionally gives both rows the same work title. The
    # actual skin chooses SeasonLabel/EpisodeRow from the directory content.
    assert [item.properties['Bobbi.Title.zh'] for _, item, _ in catalog.rows] == ['作品中文'] * 2
    assert catalog.content == view
    assert all(folder for _, _, folder in catalog.rows)
    assert all(item.properties['IsPlayable'] == 'false' for _, item, _ in catalog.rows)
    assert not catalog.resolved


@pytest.mark.parametrize('kind', ['movie', 'tv'])
def test_tv_drilldown_keeps_selected_source_and_filters(catalog, index, monkeypatch, kind):
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='history',
        FileHistory=lambda: SimpleNamespace(database=SimpleNamespace(get_key_checked=lambda key: {}))))
    account = scope()
    catalog.account = account
    files = [ref(1, name='Movie.1080p.mkv'), ref(2, name='Movie.4K.mkv')]
    for source, file in zip(('a'*32, 'b'*32), files):
        insert(index, [file], source=source)
        confirm(index, file, title='Movie', kind=kind,
                season=1 if kind == 'tv' else None, episode=1 if kind == 'tv' else None)
    def rpc(action, body):
        catalog.query_calls.append((action, deepcopy(body)))
        if action == 'pan_status':
            return dict(providers=[dict(provider='quark', account=account)])
        assert action == 'catalog_query'
        return index.query(**body)
    filters = dict(source_id='a'*32, text='Movie', media_kind=kind, review_state='confirmed',
                   availability='observed_present', sort='recent_added')
    params = dict(provider='quark', scope=catalog.catalog.scope_key(account), view='works', **filters)
    for view in (['works', 'seasons', 'episodes'] if kind == 'tv' else ['works']):
        assert params['view'] == view
        catalog.rows.clear()
        catalog.catalog.execute(params, 17, rpc)
        assert len(catalog.rows) == 1 and catalog.rows[0][1].label2.endswith('1 个文件版本')
        params = dict(parse_qsl(urlsplit(catalog.rows[0][0]).query))
    assert params['action'] == 'personal_catalog_open' and not catalog.rows[0][2]
    assert all(params.get(name) == value for name, value in filters.items())
    params = dict(parse_qsl(urlsplit(catalog.rows[0][1].properties['Bobbi.Catalog.Variants']).query))
    catalog.rows.clear()
    assert params['view'] == 'files'
    catalog.catalog.execute(params, 17, rpc)
    assert [item.label for _, item, _ in catalog.rows] == [files[0]['name']]
    for name, value in filters.items():
        assert params.get(name) == value
    reads = [body['query'] for action, body in catalog.query_calls if action == 'catalog_query']
    assert len(reads) == (4 if kind == 'tv' else 2)
    assert all(query['source_id'] == 'a'*32 for query in reads)


@pytest.mark.parametrize('cold', [False, True])
def test_episode_directory_reuses_existing_projection_without_changing_display(real_metadata, monkeypatch, cold):
    front, catalog = real_metadata.front, real_metadata.catalog
    season_key = front.PREFIX + 'tv:123:season:1'
    work_key = front.PREFIX + 'tv:123'
    season = dict(season_number=1, name='第一季', poster_path='/s1.jpg',
        episodes=[dict(episode_number=n, name='分集%d' % n, still_path='/e%d.jpg' % n)
                  for n in range(1, 21)])
    real_metadata.store[season_key] = dict(refresh_after=1e20, data=season)
    if cold:
        real_metadata.store.pop(work_key)
        real_metadata.store.pop(season_key)
    reads = []
    def get(key):
        reads.append(key)
        return real_metadata.store.get(key)
    monkeypatch.setitem(sys.modules, 'lib.db.cached', SimpleNamespace(cache=SimpleNamespace(get=get,
        set=lambda key, value, ttl: real_metadata.store.update({key: value}))))
    cards = [card('episode', identifier='%064x' % number, metadata_key='tmdb:tv:123',
        season=1, episode=number) for number in range(1, 21)]
    catalog.page['items'] = cards
    catalog.catalog.execute(dict(catalog.params, view='episodes', parent_entity_id='f'*64), 17, catalog.rpc)
    assert len(catalog.rows) == 20
    assert reads.count(work_key) == reads.count(season_key) == 1
    for descriptor, (_, rendered, _) in zip(cards, catalog.rows):
        # The existing non-projected decorator is the display-equivalence oracle.
        ordinary = real_metadata.item()
        ordinary.setLabel2(rendered.properties['Bobbi.Library.Location'])
        front.apply(ordinary, 123, 'episode', data=dict(title=descriptor['display_title'],
            year=None, season=1, episode=descriptor['episode']))
        assert {key: rendered.art.get(key) for key in ordinary.art} == ordinary.art
        assert rendered.label == ordinary.label and rendered.label2 == ordinary.label2
        assert rendered.tag.mock_calls == ordinary.tag.mock_calls
        assert all(rendered.properties.get(key) == value for key, value in ordinary.properties.items())


def test_episode_projection_is_rebuilt_for_the_next_directory(real_metadata, monkeypatch):
    front, catalog = real_metadata.front, real_metadata.catalog
    key = front.PREFIX + 'tv:123:season:1'
    def store(poster):
        real_metadata.store[key] = dict(refresh_after=1e20, data=dict(
            season_number=1, name='第一季', poster_path=poster,
            episodes=[dict(episode_number=1, name='分集一')]))
    store('/before.jpg')
    catalog.page['items'] = [card('episode', metadata_key='tmdb:tv:123', season=1, episode=1)]
    params = dict(catalog.params, view='episodes', parent_entity_id='f'*64)
    catalog.catalog.execute(params, 17, catalog.rpc)
    assert catalog.rows[0][1].art['poster'].endswith('/before.jpg')
    store('/after.jpg')
    catalog.rows.clear()
    catalog.catalog.execute(params, 17, catalog.rpc)
    assert catalog.rows[0][1].art['poster'].endswith('/after.jpg')


def test_episode_projection_does_not_mix_adjacent_work_or_season(real_metadata):
    front, catalog = real_metadata.front, real_metadata.catalog
    cards = []
    for identifier in (123, 456):
        for season in (0, 1):
            real_metadata.store[front.PREFIX + 'tv:%d:season:%d' % (identifier, season)] = dict(
                refresh_after=1e20, data=dict(season_number=season, name='Season',
                    poster_path='/work%d-season%d.jpg' % (identifier, season),
                    episodes=[dict(episode_number=2, name='分集二',
                        still_path='/work%d-season%d-episode2.jpg' % (identifier, season))]))
            cards.append(card('episode', identifier='%064x' % (identifier + season),
                metadata_key='tmdb:tv:%d' % identifier, season=season, episode=2))
    catalog.page['items'] = cards
    catalog.catalog.execute(dict(catalog.params, view='episodes', parent_entity_id='f'*64), 17, catalog.rpc)
    for descriptor, (_, item, _) in zip(cards, catalog.rows):
        identifier = int(descriptor['metadata_key'].split(':')[-1])
        assert item.art['poster'].endswith('/work%d-season%d.jpg' % (identifier, descriptor['season']))
        assert item.art['thumb'].endswith('/work%d-season%d-episode2.jpg' % (identifier, descriptor['season']))


def test_rendered_source_name_has_no_authority_and_scan_rechecks_the_local_label(cd2, mounted_ui, monkeypatch):
    owner, source, _, _ = cd2
    calls = []
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(
        notification=lambda title, body: calls.append(title)))
    label = 'Office [CR] Films'
    with closing(Registry(owner.root / 'libraries.sqlite3')) as store:
        store.save(replace(source, name=label))
    raw = owner.dispatch('catalog_mount_scope', dict(source_id=source.id))
    displayed = owner.dispatch('catalog_mount_scope', dict(source_id=source.id,include_label=True))
    assert displayed.pop('display_label') == label and displayed == raw and 'name' not in raw
    mounted_ui.catalog.manage(dict(mode='scan', source=source.id), mounted_ui.dispatch)
    assert len(calls) == 1 and 'Office ［CR］ Films' in calls[0]
    assert str(source.location) not in calls[0]
    assert sum(cmd.endswith('_scan') for cmd, _ in mounted_ui.calls) == 1


def test_personal_page_groups_public_lookups_and_never_sends_private_names(catalog, monkeypatch):
    opened, queued, calls = [], [], []
    @contextmanager
    def catalog_page(works):
        opened.append(list(works))
        yield
    def apply(item, identifier, mode, **kw):
        calls.append((mode,identifier))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata', SimpleNamespace(
        apply=apply, catalog_page=catalog_page, flush=lambda:queued.append('sent')))
    cards = [card(metadata_key=key) for key in (
        'tmdb:tv:123','tmdb:tv:123','tmdb:movie:47','tmdb:tv:123&hidden=Test',None)]
    for i, part in enumerate(cards):
        part['display_title'] = f'Private file {i}'
        part['entity_id'] = f'{i + 1:064x}'
    catalog.page['items'] = cards
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    assert len(catalog.rows) == 5
    assert opened == [[('tv','123'),('movie','47')]]
    assert calls == [('tv',123), ('tv',123), ('movie',47)]
    assert queued == ['sent']
    catalog.rows.clear()
    catalog.page['items'] = cards[-2:]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    assert len(catalog.rows) == 2 and len(opened) == len(queued) == 1
