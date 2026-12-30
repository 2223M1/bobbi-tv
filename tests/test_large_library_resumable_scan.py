"""Regression suite for R11 (SRC-R2-02 & REV-07): leaf separation and resumable frontier."""
from contextlib import closing, nullcontext
from threading import Event
import pytest

from bobbi_platform import catalog_service as cs_mod
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_service import PanService
from bobbi_platform.server_accounts import Accounts
from bobbi_platform.server_emby import Client
from test_server_descriptions import scene, scan


class _EmbyScanWire:
    base = 'https://synthetic.example/emby'
    operation = None

    def __init__(self, count: int, *, mixed: bool = False, real_folders: int = 0, on_page=None):
        self.count = count
        self.mixed = mixed
        self.real_folders = real_folders
        self.on_page = on_page
        self.calls = []
        self.id_prefix = 'movie'

    def budget(self, seconds):
        return nullcontext()

    def headers(self):
        return {'User-Agent': 'Bobbi-MediaServer/1', 'X-Emby-Token': 'synthetic-token'}

    def request(self, path, **kw):
        self.calls.append((path, kw.get('query')))
        if self.operation:
            self.operation.consume_request()
            self.operation.check()
        if path == '/System/Info/Public':
            return {'Id': 'srv-r11'}
        if path in ('/Users/Me', '/Users/usr-r11'):
            return {'Id': 'usr-r11'}
        if path.endswith('/Views'):
            return {'Items': [{'Id': 'movies', 'Name': 'Movies', 'IsFolder': True}], 'TotalRecordCount': 1}
        if path == '/Users/usr-r11/Items':
            parent = kw['query']['ParentId']
            offset, limit = kw['query']['StartIndex'], kw['query']['Limit']
            if self.on_page is not None:
                self.on_page(parent, offset, limit)
            if parent == 'movies' and self.real_folders > 0:
                total = self.real_folders + self.count
                items = []
                for idx in range(offset, min(total, offset + limit)):
                    if idx < self.count:
                        items.append({'Id': f'{self.id_prefix}{idx:05d}', 'Name': f'Film {idx:05d}', 'IsFolder': False})
                    else:
                        fidx = idx - self.count
                        items.append({'Id': f'sub{fidx:04d}', 'Name': f'Sub {fidx:04d}', 'IsFolder': True})
                return {'Items': items, 'TotalRecordCount': total}
            if parent.startswith('sub'):
                return {'Items': [], 'TotalRecordCount': 0}
            return {
                'Items': [
                    {'Id': f'{self.id_prefix}{i:05d}', 'Name': f'Film {i:05d}', 'IsFolder': False}
                    for i in range(offset, min(self.count, offset + limit))
                ],
                'TotalRecordCount': self.count,
            }
        if '/Users/usr-r11/Items/' in path:
            entry = path.rsplit('/', 1)[-1]
            sources = [{
                'Id': entry + '_file',
                'Protocol': 'File',
                'Path': f'/movies/{entry}.mkv',
                'Size': 4096,
                'SupportsDirectPlay': True,
            }]
            if self.mixed:
                sources.append({
                    'Id': entry + '_http',
                    'Protocol': 'Http',
                    'Path': f'{self.base}/media/{entry}.mkv',
                    'Size': 4096,
                    'SupportsDirectPlay': True,
                })
                sources.append({
                    'Id': entry + '_live',
                    'Protocol': 'File',
                    'Path': f'/movies/{entry}_live.mkv',
                    'Size': 4096,
                    'RequiresOpening': True,
                })
            return {'Id': entry, 'PartCount': 1, 'Name': f'Title {entry}', 'Type': 'Movie', 'MediaSources': sources}
        raise AssertionError(path)


def _setup_env(tmp_path, wire):
    factory = lambda key, saved: Client(key, saved, wire)
    accounts = Accounts(tmp_path)
    expected = accounts.register('emby', 'R11 Emby', wire.base, 'synthetic-token', client_factory=factory)
    pans = PanService(tmp_path, AccountManager(tmp_path / '115.json'), servers=accounts, client_factory=factory)
    reg = Registry(tmp_path / 'libraries.sqlite3')
    directory = reg.save_directory('Movies', expected, 'root')
    reg.close()
    catalog = CatalogService(tmp_path, pans)
    return accounts, expected, pans, directory, catalog


def _run_once(catalog, expected, dir_id, timeout=60):
    task = catalog.start_scan(expected, dir_id)['task_id']
    catalog.worker.join(timeout)
    assert not catalog.worker.is_alive()
    job = catalog.index.jobs(expected, task=task)['items'][0]
    obs = catalog.index.source_observation(expected, dir_id)
    return job, obs


def _films_root(scene):
    with closing(Registry(scene.root / 'libraries.sqlite3')) as registry:
        return registry.save_directory('Films', scene.expected, 'root')['id']


def test_server_scan_only_withdraws_a_movie_after_consistent_pages(scene):
    """Both pages can be individually valid even as the server changes the total."""
    plex = scene.provider == 'plex'
    listing = '/library/sections/1/all' if plex else '/Users/user1/Items'
    detail = '/library/metadata/' if plex else listing + '/'
    request = scene.wire.request
    source = _films_root(scene)

    def respond(path, **kwargs):
        if path == listing:
            scene.wire.operation.consume_request()
            offset = kwargs['query']['X-Plex-Container-Start' if plex else 'StartIndex']
            total = last_total if offset else first_total
            keys = list(range(offset + 1, min(total, offset + 20) + 1))
            if offset and repeat:
                keys[-1] = 1
            if plex:
                rows = [dict(ratingKey=str(i), title=f'Film {i}') for i in keys]
                return dict(MediaContainer=dict(librarySectionID=1, offset=offset, totalSize=total, Metadata=rows))
            return dict(Items=[dict(Id=str(i), Name=f'Film {i}', IsFolder=False) for i in keys], TotalRecordCount=total)
        if path.startswith(detail):
            scene.wire.operation.consume_request()
            key = path.rsplit('/', 1)[-1]
            if plex:
                row = dict(ratingKey=key, type='movie', title='Film ' + key, Media=scene.wire.media,
                           Guid=[dict(id='tmdb://' + key)])
                return dict(MediaContainer=dict(librarySectionID=1, Metadata=[row]))
            return dict(Id=key, Type='Movie', Name='Film ' + key, MediaSources=scene.wire.media, ProviderIds=dict(Tmdb=key))
        return request(path, **kwargs)

    scene.wire.request = respond
    for first_total, last_total, repeat in [(22, 22, False), (22, 21, False), (22, 22, True), (21, 21, False)]:
        job, obs = _run_once(scene.service, scene.expected, source)
        if first_total != last_total or repeat:
            assert (job['state'], job['result_summary'], obs['coverage']) == ('interrupted', 'PAN_PAGE_EXPIRED', 'partial')
        else:
            assert (job['state'], obs['coverage']) == ('completed', 'complete')
        assert (obs['present_count'], obs['absent_count']) == (first_total, 22 - first_total)
        cards = scene.service.dispatch('catalog_wall', dict(query=dict(text='Film 22')))['items']
        assert [card['metadata_key'] for card in cards] == (['tmdb:movie:22'] if first_total == 22 else [])


def test_server_movies_are_leaves_but_library_sections_count_as_directories(scene, monkeypatch):
    source = _films_root(scene)
    monkeypatch.setattr(cs_mod, 'MAX_DIRECTORIES', 2)
    job, obs = _run_once(scene.service, scene.expected, source)
    assert (job['state'], obs['present_count']) == ('completed', 1)
    monkeypatch.setattr(cs_mod, 'MAX_DIRECTORIES', 1)
    job, obs = _run_once(scene.service, scene.expected, source)
    assert (job['result_summary'], obs['present_count']) == ('SCAN_DIRECTORY_LIMIT', 1)


def _add_versions(scene, count):
    for i in range(200, 200 + count):
        if scene.provider == 'plex':
            part = dict(id=str(i), key=f'/library/parts/{i}/456/file.mkv', size=8, file=f'/movies/{i}.mkv')
            scene.wire.media.append(dict(id=str(i), Part=[part]))
        else:
            scene.wire.media.append(dict(Id=str(i), Protocol='File', Path=f'/movies/{i}.mkv', Size=8))


@pytest.mark.parametrize('overlap', [False, True])
def test_rich_server_listing_skips_details_without_hiding_another_version(scene, overlap):
    source = _films_root(scene)
    plex = scene.provider == 'plex'
    listing = '/library/sections/1/all' if plex else '/Users/user1/Items'
    detail = '/library/metadata/9' if plex else listing + '/item1'
    request = scene.wire.request
    reads = []

    def respond(path, **kwargs):
        value = request(path, **kwargs)
        if path == detail:
            reads.append(path)
        elif path == listing:
            # A list response can be thinner than the original item.
            if plex:
                value['MediaContainer']['Metadata'][0].update(
                    scene.wire.claims, librarySectionID=1, Media=scene.wire.media[:1])
            else:
                fields = kwargs['query']['Fields'].split(',')
                assert 'MediaSources' in fields and 'ParentId' in fields
                assert ('AlternateMediaSources' in fields) == (scene.provider == 'emby')
                value['Items'][0].update(scene.wire.claims, ParentId='library1', ServerId='server1',
                                         MediaSources=scene.wire.media[:1])
        return value

    _add_versions(scene, 1)
    original = scene.directory['id'] if overlap else source
    job, obs = _run_once(scene.service, scene.expected, original)
    assert (job['state'], obs['present_count']) == ('completed', 2)
    scene.wire.request = respond
    job, obs = _run_once(scene.service, scene.expected, source)
    assert obs['present_count'] == 2 and reads == [detail]
    if overlap:
        scene.service.dispatch('catalog_remove', dict(expected=scene.expected, source_id=original))
        card, = scene.service.dispatch('catalog_wall', {})['items']
        assert card['variant_count'] == 2
    scene.wire.media.pop()
    job, obs = _run_once(scene.service, scene.expected, source)
    assert obs['present_count'] == 1 and reads == [detail, detail]
    reads.clear()
    job, obs = _run_once(scene.service, scene.expected, source)
    assert (job['state'], job['counts']['pages'], obs['present_count']) == ('completed', 2, 1)
    assert not reads and not scene.pans.play_tickets


@pytest.mark.parametrize('scene', ['jellyfin', 'emby'], indirect=True)
def test_nested_detail_keeps_listing_folder_across_version_page_and_restart(scene, monkeypatch):
    with closing(Registry(scene.root / 'libraries.sqlite3')) as registry:
        source = registry.save_directory('Library', scene.expected, 'folder:library1')['id']
    _add_versions(scene, 20)
    request = scene.wire.request
    parent = 'child'

    def respond(path, **kwargs):
        if path == '/Users/user1/Items' and kwargs['query']['ParentId'] == 'library1':
            return dict(Items=[dict(Id='child', Name='Child', IsFolder=True)], TotalRecordCount=1)
        if path == '/Items/item1/Ancestors':
            return [dict(Id='other', IsFolder=True, ServerId='server1')]
        row = request(path, **kwargs)
        if path.endswith('/Items/item1'):
            row['ParentId'] = parent
        return row

    scene.wire.request = respond
    with monkeypatch.context() as gate:
        gate.setattr(cs_mod, 'MAX_PAGES', 3)
        job, obs = _run_once(scene.service, scene.expected, source)
        assert job['result_summary'] == 'PAN_BUDGET_EXHAUSTED' and obs['present_count'] == 20
    scene.service.close()
    parent = 'other'
    with closing(CatalogService(scene.root, scene.pans)) as reopened:
        job, obs = _run_once(reopened, scene.expected, source)
        assert job['result_summary'] == 'PAN_PAGE_EXPIRED' and obs['present_count'] == 20
        assert not reopened.index.completed_server_scans(scene.expected, [source])


def test_listed_item_with_no_files_keeps_previous_versions(scene):
    source = _films_root(scene)
    assert _run_once(scene.service, scene.expected, source)[1]['present_count'] == 1
    scene.wire.media.clear()
    job, obs = _run_once(scene.service, scene.expected, source)
    assert (job['result_summary'], obs['present_count']) == ('SERVER_VERSIONS_EXCLUDED', 1)


@pytest.mark.parametrize('scene', ['jellyfin', 'emby'], indirect=True)
def test_virtual_collection_and_show_are_checked_once_then_forgotten(scene):
    """Jellyfin 12.4 lists a physical ParentId and only the episode's own TMDb."""
    with closing(Registry(scene.root / 'libraries.sqlite3')) as registry:
        source = registry.save_directory('Movies', scene.expected, 'folder:library1')['id']
    request = scene.wire.request
    evidence = []

    def respond(path, **kwargs):
        if path == '/Users/user1/Items':
            page = request(path, **kwargs)
            page['Items'] = [
                dict(Id=f'ep{n}', IsFolder=False, ServerId='server1', Type='Episode',
                     Name=f'Episode {n}', ParentId='physical', SeriesId='show1', ParentIndexNumber=0,
                     IndexNumber=n, ProviderIds=dict(Tmdb=str(600+n)), MediaSources=scene.wire.media)
                for n in (1, 2)]
            page['TotalRecordCount'] = len(page['Items'])
            return page
        if path.endswith('/Ancestors'):
            evidence.append('folder')
            return [dict(Id='library1', ServerId='server1', IsFolder=True, Type='CollectionFolder')]
        if path == '/Users/user1/Items/show1':
            evidence.append('show')
            return dict(Id='show1', Type='Series', ServerId='server1', ProviderIds=dict(Tmdb=series))
        return request(path, **kwargs)

    scene.wire.request = respond
    for series in ('42', '43'):
        evidence.clear()
        job, obs = _run_once(scene.service, scene.expected, source)
        assert (job['state'], job['counts']['pages'], obs['present_count']) == ('completed', 1, 2)
        assert evidence == ['folder', 'show']
        files = scene.index.query(scene.expected, query=dict(view='files'))['items']
        assert {f['metadata_key'] for f in files} == {'tmdb:tv:' + series}
        assert {(f['season'], f['episode']) for f in files} == {(0, 1), (0, 2)}


@pytest.mark.parametrize('change', ['server', 'id', 'kind', 'forbidden', 'absent'])
def test_episode_cannot_inherit_an_unverified_series(change):
    from types import SimpleNamespace
    from bobbi_platform.pan_accounts import PanError

    calls = []
    def read(path):
        calls.append(path)
        if change in ('forbidden', 'absent'):
            raise PanError('PAN_SERVER_FORBIDDEN' if change == 'forbidden' else 'PAN_SERVER_NOT_FOUND')
        return dict(Type='Movie' if change == 'kind' else 'Series', Id='other' if change == 'id' else 'show',
                    ServerId='wrong' if change == 'server' else 'srv', ProviderIds={'Tmdb': '42'})

    client = Client('jellyfin', dict(server_id='srv', user_id='guest'),
                    SimpleNamespace(operation=SimpleNamespace(), request=read))
    for index in (1, 2):
        row = client._description(dict(Type='Episode', Id='entry', SeriesId='show', IndexNumber=index,
                                       ParentIndexNumber=1, ProviderIds={'Tmdb': '603'}))
        assert row['ids'] == {'tmdb': '603'}
    assert calls == ['/Users/guest/Items/show']


def test_added_movie_publishes_all_versions_from_one_detail_response(scene):
    scan(scene)
    _add_versions(scene, 20)
    scene.wire.calls.clear()
    item = (scene.item_id,)
    assert scene.service.observe_server(scene.expected['source_id'], scene.expected['generation'], item, item)
    scene.service.worker.join(5)
    assert not scene.service.worker.is_alive()
    card, = scene.service.dispatch('catalog_wall', {})['items']
    assert card['variant_count'] == 21
    detail = '/library/metadata/9' if scene.provider == 'plex' else '/Users/user1/Items/item1'
    assert sum(path == detail for path, _ in scene.wire.calls) == 1
    assert not scene.pans.play_tickets


def test_server_leaf_version_pages_must_describe_the_same_movie_files(scene):
    source = _films_root(scene)
    _add_versions(scene, 21)
    request = scene.wire.request
    detail = '/library/metadata/9' if scene.provider == 'plex' else '/Users/user1/Items/item1'

    def respond(path, **kwargs):
        nonlocal reads
        value = request(path, **kwargs)
        if path == detail:
            reads += 1
            media = (value['MediaContainer']['Metadata'][0]['Media'] if scene.provider == 'plex'
                     else value['MediaSources'])
            if reads == 2 and fault == 'reorder':
                media[0], media[-1] = media[-1], media[0]
            if reads == 2 and fault == 'shrink':
                media.pop()
        return value

    scene.wire.request = respond
    for fault in (None, 'shrink', 'reorder'):
        reads = 0
        job, obs = _run_once(scene.service, scene.expected, source)
        assert reads == 2
        assert (obs['present_count'], obs['absent_count']) == (22, 0)
        if fault:
            assert (job['state'], job['result_summary']) == ('interrupted', 'PAN_PAGE_EXPIRED')
        else:
            assert job['state'] == 'completed'


def test_interleaved_version_pages_release_each_finished_movie():
    from types import SimpleNamespace
    from bobbi_platform.pan_tokens import local_listing
    session = SimpleNamespace(operation=SimpleNamespace(kind='scan'))
    for page in (1, 2):
        for i in range(20):
            rows = [dict(file_id=f'file-{i}-{j}') for j in range(21)]
            result = local_listing(session, f'item:{i}', rows, page, 20)
            assert result['has_more'] == (page == 1)
            assert len(session.operation._version_pages) == (i + 1 if page == 1 else 19 - i)


@pytest.mark.parametrize('count', [1022, 1023])
def test_r11_01_1022_and_1023_movies_complete_in_single_run(tmp_path, count):
    wire = _EmbyScanWire(count)
    _, expected, pans, directory, catalog = _setup_env(tmp_path, wire)
    try:
        job, obs = _run_once(catalog, expected, directory['id'])
        assert job['state'] == 'completed'
        assert obs['coverage'] == 'complete'
        assert obs['indexed_count'] == count
        assert obs['present_count'] == count
    finally:
        catalog.close()
        pans.close()


def test_r11_02_10000_movies_resumable_across_restart_and_preserves_unseen_without_snapshot(tmp_path):
    wire = _EmbyScanWire(1)
    wire.id_prefix = 'legacy'
    accounts, expected, pans, directory, catalog = _setup_env(tmp_path, wire)
    try:
        # Seed 1 legacy movie from an earlier closed generation
        job0, obs0 = _run_once(catalog, expected, directory['id'])
        assert job0['state'] == 'completed' and obs0['present_count'] == 1

        # Switch library content to 10,000 movies (legacy00000 absent upstream)
        wire.id_prefix = 'movie'
        wire.count = 10000

        # Run 1 hits request budget, commits >1000 movies immediately visible
        job1, obs1 = _run_once(catalog, expected, directory['id'])
        assert job1['state'] in ('failed', 'interrupted')
        assert job1['result_summary'] == 'PAN_BUDGET_EXHAUSTED'
        assert obs1['indexed_count'] > 1000
        assert obs1['present_count'] == obs1['indexed_count']
    finally:
        catalog.close()

    # Simulate Host/service restart before continuing remaining runs
    catalog = CatalogService(tmp_path, pans)
    try:
        runs = 1
        while True:
            runs += 1
            assert runs <= 12
            job, obs = _run_once(catalog, expected, directory['id'])
            if job['result_summary'] != 'PAN_BUDGET_EXHAUSTED':
                break

        # All 10,000 movies + 1 legacy movie are present with 0 duplicates;
        # multi-run non-snapshot scan marks SCAN_RESUMED_PARTIAL and never deletes legacy00000!
        assert obs['indexed_count'] == 10001
        assert obs['present_count'] == 10001
        assert obs['absent_count'] == 0
        assert obs['coverage'] == 'partial'
        assert job['result_summary'] == 'SCAN_RESUMED_PARTIAL'

        # Now shrink library to 5 movies so a single-run closed generation proves absence
        wire.count = 5
        job_closed, obs_closed = _run_once(catalog, expected, directory['id'])
        assert job_closed['state'] == 'completed'
        assert obs_closed['coverage'] == 'complete'
        assert obs_closed['present_count'] == 5
        assert obs_closed['absent_count'] == 9996
    finally:
        catalog.close()
        pans.close()


def test_r11_03_cancel_resumes_cleanly_and_total_change_invalidates_frontier(tmp_path):
    hit_gate = [False]
    catalog_ref = [None]

    def on_page(parent, offset, limit):
        if parent == 'movies' and offset >= 60 and not hit_gate[0]:
            hit_gate[0] = True
            catalog_ref[0].cancel_event.set()

    wire = _EmbyScanWire(120, on_page=on_page)
    _, expected, pans, directory, catalog = _setup_env(tmp_path, wire)
    catalog_ref[0] = catalog
    try:
        job_cancel, obs_cancel = _run_once(catalog, expected, directory['id'])
        assert job_cancel['state'] == 'canceled'
        assert 40 <= obs_cancel['present_count'] < 120

        # Resume completes all 120 items without losing committed batches
        wire.on_page = None
        job_resumed, obs_resumed = _run_once(catalog, expected, directory['id'])
        assert obs_resumed['present_count'] == 120
        assert job_resumed['result_summary'] == 'SCAN_RESUMED_PARTIAL'

        # Now test upstream total change mid-resume: invalidates frontier instead of trusting stale offset
        cancel_second = [False]
        def cancel_at_40(parent, offset, limit):
            if parent == 'movies' and offset >= 40 and not cancel_second[0]:
                cancel_second[0] = True
                catalog.cancel_event.set()

        wire.on_page = cancel_at_40
        j1, _ = _run_once(catalog, expected, directory['id'])
        assert j1['state'] == 'canceled'

        wire.on_page = None
        wire.count = 119  # Upstream total mutated while paused!
        j2, obs2 = _run_once(catalog, expected, directory['id'])
        assert j2['state'] == 'interrupted'
        assert j2['result_summary'] == 'SCAN_TOTAL_CHANGED'
        assert obs2['present_count'] == 119 or obs2['present_count'] == 120
    finally:
        catalog.close()
        pans.close()


def test_r11_04_05_real_directory_limit_and_mixed_versions_stay_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(cs_mod, 'MAX_DIRECTORIES', 6)
    wire = _EmbyScanWire(25, mixed=False, real_folders=10)
    _, expected, pans, directory, catalog = _setup_env(tmp_path, wire)
    try:
        job, obs = _run_once(catalog, expected, directory['id'])
        assert job['state'] == 'interrupted'
        assert job['result_summary'] == 'SCAN_DIRECTORY_LIMIT'
        assert obs['coverage'] == 'partial'
        assert obs['present_count'] == 20
    finally:
        catalog.close()
        pans.close()

    # R11-05: Mixed File + Http + RequiresOpening keeps File version and marks partial
    wire_mixed = _EmbyScanWire(4, mixed=True)
    _, exp_m, pans_m, dir_m, cat_m = _setup_env(tmp_path / 'mixed', wire_mixed)
    try:
        job_m, obs_m = _run_once(cat_m, exp_m, dir_m['id'])
        assert job_m['state'] == 'interrupted'
        assert job_m['result_summary'] == 'SERVER_VERSIONS_EXCLUDED'
        assert obs_m['coverage'] == 'partial'
        assert obs_m['present_count'] == 4
        assert cat_m.index.db.execute('PRAGMA main.user_version').fetchone()[0] == 4
    finally:
        cat_m.close()
        pans_m.close()
