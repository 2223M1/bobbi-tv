"""Search the real SQLite catalog through the TV entry point, with Kodi and discovery offline."""
from copy import deepcopy
import sys
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from bobbi_core import typed_ref
from test_catalog_file_projection_contract import describe
from test_media_library_index import index, insert, ref, scope
from test_personal_catalog import catalog, plugin


TERM = '两京十五日'
SEARCH = dict(mode='search_scopes', text=TERM, view='works')


def params(url):
    return dict(parse_qsl(urlsplit(url).query))


class Library:
    """Only discovery and the RPC boundary are simulated. Unlisted operations fail."""

    def __init__(self, ui, store):
        self.ui, self.store = ui, store
        self.accounts, self.paths = {}, {}
        self.queries, self.properties = [], {}
        self.failed = set()
        self.page_limit = 32
        self.after = None

    def cloud(self, provider='115'):
        expected = scope(provider=provider)
        self.accounts[provider] = expected
        return expected

    def mount(self, kind='mounted_path'):
        source = format(len(self.paths) + 1, '032x')
        expected = dict(reference_kind=kind, source_id=source, namespace='e' * 64, generation='f' * 64)
        if kind == 'local_path':
            expected['root_signature'] = dict(device=1, inode=1)
        self.paths[source] = expected
        return expected

    def seed(self, expected, names, kind=None):
        if 'provider' in expected:
            files = [ref(i + 1, expected=expected, name=name) for i, name in enumerate(names)]
            insert(self.store, files, source='a' * 32, expected=expected)
        else:
            info = SimpleNamespace(st_size=8192, st_ino=2, st_dev=1, st_mtime_ns=1, st_ctime_ns=1)
            if expected['reference_kind'] == 'network_path':
                info = dict(size=8192, modified='2025-01-01T00:00:00Z')
            files = [typed_ref.observed(expected, name, info) for name in names]
            task = self.store.start(expected['source_id'], expected)
            self.store.begin(task)
            self.store.mounted_batch(task, files, dict(page=1), len(files))
            self.store.finish(task, 'completed')
        if kind:
            for file in files:
                describe(self.store, file, 'Cut', expected=expected, kind=kind, title=TERM)

    def observation(self, expected, source):
        from bobbi_platform.catalog_service import CatalogService
        return CatalogService.source_observation(SimpleNamespace(index=self.store), expected, source)

    def rpc(self, action, body):
        if action == 'pan_status':
            return dict(providers=[dict(account=dict(v), provider=k) for k, v in self.accounts.items()])
        if action == 'catalog_sources':
            expected = self.accounts[body['expected']['provider']]
            assert expected == body['expected']
            return dict(items=[dict(id='a' * 32, name='Films',
                                    observation=self.observation(expected, 'a' * 32))])
        if action.endswith('_sources'):
            assert action in {typed_ref.action_prefix(kind) + 'sources' for kind in typed_ref.KINDS}
            rows = []
            for source, expected in self.paths.items():
                kind = expected['reference_kind']
                if action == typed_ref.action_prefix(kind) + 'sources':
                    obs = self.observation(expected, source)
                    rows.append(dict(name='Library', id=source, reference_kind=kind, available=True,
                                     has_jobs=obs['latest_state'] != 'none', has_items=bool(obs['indexed_count']),
                                     observation=obs))
            return dict(items=rows)
        if action == 'catalog_query':
            key = body['expected']['provider']
            expected = self.accounts[key]
            assert body['expected'] == expected
        else:
            assert action.endswith(('_scope', '_query')), action
            key = body['source_id']
            expected = self.paths[key]
            prefix = typed_ref.action_prefix(expected['reference_kind'])
            if action == prefix + 'scope':
                return deepcopy(expected)
            assert action == prefix + 'query'
            assert typed_ref.request_scope(expected).items() <= body.items()
        self.queries.append((key, deepcopy(body)))
        if key in self.failed:
            raise OSError('offline-test')
        page = self.store.query(expected, query=body.get('query'), cursor=body.get('cursor'),
                                limit=min(body['limit'], self.page_limit))
        if self.after:
            self.after(key)
        return page

    def render(self, request=None):
        self.ui.rows.clear()
        self.ui.ended.clear()
        self.properties.clear()
        self.ui.catalog.execute(dict(SEARCH if request is None else request), 17, self.rpc)
        assert not self.ui.resolved
        assert not any(op in ('listdir', 'play') for op, _ in self.ui.calls)
        assert self.ui.ended and self.ui.ended[-1][1].get('cacheToDisc') is False
        return [(params(url), item, folder) for url, item, folder in self.ui.rows]


@pytest.fixture
def library(catalog, index, monkeypatch):
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata',
                        SimpleNamespace(apply=lambda *a, **kw: None, flush=lambda: None))
    case = Library(catalog, index)
    def set_property(handle, name, value):
        assert handle == 17
        case.properties[name] = value
    monkeypatch.setattr(sys.modules['xbmcplugin'], 'setProperty', set_property, raising=False)
    return case


def works(rows):
    return [(target, item, folder) for target, item, folder in rows if target.get('parent_entity_id')]


def test_configured_sources_search_returns_same_title_in_each_private_scope(library, monkeypatch):
    from lib.cinema import search_groups
    monkeypatch.setattr(search_groups, '_text', str)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '17', ''])
    search_groups.listing(dict(group='sources', query=TERM))
    route = next(params(url) for url, _, folder in library.ui.rows
                 if folder and params(url).get('action') == 'personal_catalog')
    assert SEARCH.items() <= route.items()
    cloud, mount = library.cloud(), library.mount()
    library.seed(cloud, ['opaque.mkv'], 'tv')
    library.seed(mount, ['other.mkv'], 'movie')
    rows = library.render(route)
    assert {key for key, _ in library.queries} == {'115', mount['source_id']}
    for _, body in library.queries:
        assert body['query']['view'] == 'works' and body['query']['text'] == TERM
        assert 0 < body['limit'] <= 12
    results = works(rows)
    assert len(results) == 2
    assert len({item.properties['Bobbi.CardKey'] for _, item, _ in results}) == 2
    for expected, view, source in ((cloud, 'seasons', '115'), (mount, 'files', 'Library')):
        bound = library.ui.catalog.scope_params(expected)
        target, item, folder = next(row for row in results if bound.items() <= row[0].items())
        if expected is mount:
            assert not folder and target['action'] == 'personal_catalog_open'
            variants = params(item.properties['Bobbi.Catalog.Variants'])
            assert variants['view'] == view and variants['parent_entity_id'] == target['parent_entity_id']
            assert bound.items() <= variants.items() and variants['text'] == TERM
        else:
            assert folder and target['action'] == 'personal_catalog' and target['view'] == view
        assert target['text'] == TERM and TERM in item.label
        assert source in item.properties['Bobbi.Search.Source']
        assert source in item.properties['Bobbi.Library.Location']
        assert target['parent_entity_id'] == library.store.query(expected)['items'][0]['entity_id']
    assert all(cloud['account_id'] not in url for url, _, _ in library.ui.rows)
    assert not any('plugin.video.bobbi.library/' in url for url, _, _ in library.ui.rows)
    assert all(target.get('action') not in ('personal_catalog_manage', 'bobbi_library') for target, _, _ in rows)
    assert TERM in library.ui.category


def test_single_cloud_movie_keeps_exact_handoff_and_variants(library):
    cloud = library.cloud()
    library.seed(cloud, ['release.mkv'], 'movie')
    [(target, item, folder)] = works(library.render())
    assert not folder and target['action'] == 'personal_catalog_open'
    assert int(target['projection_revision']) == library.store.query(cloud)['projection_revision']
    variants = params(item.properties['Bobbi.Catalog.Variants'])
    assert variants['view'] == 'files' and variants['parent_entity_id'] == target['parent_entity_id']
    for route in (target, variants):
        assert library.ui.catalog.scope_params(cloud).items() <= route.items()
        assert route['text'] == TERM


@pytest.mark.parametrize('kind', typed_ref.KINDS)
def test_single_registered_path_matches_indexed_filename_without_live_browsing(library, kind):
    path = library.mount(kind)
    library.seed(path, [TERM + '.S01E01.mkv', 'other.mkv'])
    [(target, item, folder)] = works(library.render())
    assert folder and target['view'] == 'files' and target['text'] == TERM
    assert library.ui.catalog.scope_params(path).items() <= target.items()
    assert TERM in item.label and all(key == path['source_id'] for key, _ in library.queries)


def test_account_changed_during_search_cannot_publish_old_cards(library):
    cloud = library.cloud()
    library.seed(cloud, [TERM + '.mkv'])
    library.after = lambda key: cloud.update(epoch=cloud['epoch'] + 1)
    assert not works(library.render())
    assert library.queries and all(TERM + '.mkv' not in item.label for _, item, _ in library.ui.rows)


def test_hidden_previous_account_cannot_supply_a_result_or_an_index_hit(library):
    library.cloud()
    previous = scope(provider='115', account='b')
    insert(library.store, [ref(expected=previous, name=TERM + '.mkv')], source='b' * 32, expected=previous)
    assert not library.render()
    assert library.properties['Bobbi.Search.State'] == 'unindexed'


def test_scope_is_rechecked_after_another_source_finishes(library):
    cloud, path = library.cloud(), library.mount()
    library.seed(cloud, [TERM + '-115.mkv'])
    library.seed(path, [TERM + '-CD2.mkv'])
    original = {k: library.ui.catalog.scope_key(v) for k, v in [('115', cloud), (path['source_id'], path)]}

    def change_earlier_scope(key):
        if key != library.queries[0][0]:
            if key == '115':
                path['namespace'] = 'c' * 64
            else:
                cloud['epoch'] += 1

    library.after = change_earlier_scope
    rows = library.render()
    assert {key for key, _ in library.queries} == {'115', path['source_id']}
    retired = '-115.mkv' if library.queries[0][0] == '115' else '-CD2.mkv'
    assert all(retired not in item.label for _, item, _ in rows)
    assert all(target.get('scope') != original[library.queries[0][0]] for target, _, _ in rows)


@pytest.mark.parametrize('kind', ['mounted_path', 'network_path'])
def test_replaced_source_cannot_publish_old_cards(library, kind):
    path = library.mount(kind)
    library.seed(path, [TERM + '.mkv'])
    field = 'generation' if kind == 'network_path' else 'namespace'
    library.after = lambda key: path.update({field: 'b' * 64})
    assert not works(library.render())
    assert library.queries and all(TERM + '.mkv' not in item.label for _, item, _ in library.ui.rows)


@pytest.mark.parametrize('case, state', [
    ('no_sources', 'unindexed'),
    ('no_index', 'unindexed'),
    ('other_title', 'empty'),
    ('all_failed', 'error'),
    ('one_failed_one_empty', 'error'),
])
def test_no_results_describes_the_reason_without_management_or_fake_cards(library, case, state):
    if case != 'no_sources':
        cloud, path = library.cloud(), library.mount()
        if case != 'no_index':
            library.seed(cloud, ['another.mkv'])
        if case == 'all_failed':
            library.failed.add('115')
        if 'failed' in case:
            library.failed.add(path['source_id'])
    assert not library.render()
    assert library.properties['Bobbi.Search.State'] == state
    assert TERM in library.ui.category
    assert library.ui.ended[-1][1].get('succeeded', True)
    if case == 'no_sources':
        assert not library.queries
    if case in ('no_index', 'other_title'):
        probes = [(key, body) for key, body in library.queries if not body.get('query', {}).get('text')]
        assert probes and all(body['limit'] == 1 for _, body in probes)
        assert len({key for key, _ in probes}) == len(probes)


def test_manage_empty_indexes_keeps_the_mount_alongside_the_only_cloud_account(library):
    library.cloud()
    path = library.mount()
    assert not library.render()
    assert library.properties['Bobbi.Search.State'] == 'unindexed'
    library.queries.clear()
    rows = library.render(dict(mode='index_sources'))
    assert rows[0][0]['provider'] == '115'
    assert rows[1][0]['source'] == path['source_id']
    assert all(r[2] for r in rows)
    assert any(url == 'plugin://plugin.video.bobbi.library/' for url, _, _ in library.ui.rows)
    assert not library.queries


@pytest.mark.parametrize('bad_registration', [None, 'not-json'])
def test_search_can_retry_a_missing_or_unready_local_service(library, monkeypatch, tmp_path, bad_registration):
    from bobbi_platform import paths
    from bobbi_platform.emby_dynamic import _profile_tag
    binding = paths.ProfileBinding(lambda key: tmp_path / key)
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: binding)
    if bad_registration:
        binding.root().mkdir(parents=True, exist_ok=True)
        (binding.root() / 'runtime.json').write_text(bad_registration, encoding='utf-8')
    library.ui.catalog.execute(dict(SEARCH, profile=_profile_tag(binding.root())), 17)
    assert library.properties['Bobbi.Search.State'] == 'error'
    assert not library.ui.rows and TERM in library.ui.category
    assert library.ui.ended[-1][1].get('succeeded', True)
    assert not library.ui.ended[-1][1]['cacheToDisc']


def test_missing_container_setter_notifies_without_fake_rows(library, monkeypatch):
    monkeypatch.delattr(sys.modules['xbmcplugin'], 'setProperty')
    assert not library.render()
    assert library.ui.notices


@pytest.mark.parametrize('broken', ['account', 'mount'])
def test_failed_source_keeps_other_results_and_notifies(library, broken):
    cloud, path = library.cloud(), library.mount()
    for expected in (cloud, path):
        library.seed(expected, [TERM + '.mkv'])
    library.failed.add('115' if broken == 'account' else path['source_id'])
    [(target, _, _)] = works(library.render())
    healthy = path if broken == 'account' else cloud
    assert library.ui.catalog.scope_params(healthy).items() <= target.items()
    assert library.ui.notices and 'offline-test' not in str(library.ui.notices)
    assert library.properties.get('Bobbi.Search.State') not in ('empty', 'unindexed')


def test_pagination_keeps_separate_query_cursors_and_source_scope(library):
    cloud, path = library.cloud(), library.mount()
    for expected in (cloud, path):
        library.seed(expected, [TERM + '-A.mkv', TERM + '-B.mkv'])
    library.page_limit = 1  # A real SQLite cursor for each of the two partitions.
    rows = library.render()
    continuations = [target for target, _, folder in rows if folder and target.get('cursor')]
    assert len({target['cursor'] for target in continuations}) == 2
    for key, expected in [('115', cloud), (path['source_id'], path)]:
        bound = library.ui.catalog.scope_params(expected)
        first = next(target for target, _, _ in works(rows) if bound.items() <= target.items())
        page = next(target for target in continuations if bound.items() <= target.items())
        assert page['action'] == 'personal_catalog' and page['view'] == 'works' and page['text'] == TERM
        library.queries.clear()
        [(second, _, _)] = works(library.render(page))
        assert bound.items() <= second.items() and second['text'] == TERM
        assert second['parent_entity_id'] != first['parent_entity_id']
        assert [(k, body.get('cursor')) for k, body in library.queries] == [(key, page['cursor'])]


def test_profile_change_rejects_a_stale_personal_search_before_reading_indexes(library):
    library.seed(library.cloud(), [TERM + '.mkv'])
    assert not library.render(dict(SEARCH, profile='previous-profile'))
    assert not library.queries and library.ui.ended[-1][1]['succeeded'] is False


@pytest.mark.parametrize('field, value', [
    ('provider', '115'), ('scope', 'e' * 64), ('source', '1' * 32),
    ('namespace', 'e' * 64), ('cursor', 'b' * 32), ('view', 'files'),
])
def test_conflicting_scope_never_expands_to_an_account_wide_search(library, field, value):
    library.seed(library.cloud(), [TERM + '.mkv'])
    assert not library.render(dict(SEARCH, **{field: value}))
    assert not library.queries and library.ui.ended[-1][1]['succeeded'] is False


def remaining_sources(library):
    rows = library.render()
    assert not works(rows)
    continuation = next(target for target, _, folder in rows if folder and target.get('offset'))
    assert continuation['text'] == TERM and continuation['mode'] == 'search_scopes'
    assert continuation['profile'] and continuation['partition'] and continuation['seen'] in ('0', '1')
    assert int(continuation['offset']) == 8
    assert len({key for key, _ in library.queries}) <= 8
    library.queries.clear()
    return continuation


@pytest.mark.parametrize('change', [
    None, 'removed', 'epoch', 'account', 'namespace', 'generation', 'no_profile', 'no_partition',
    'seen', 'offset', 'text',
])
def test_remaining_sources_continue_only_within_original_partition(library, change):
    cloud = library.cloud()
    mounts = [library.mount() for _ in range(7)]
    last = library.mount('network_path' if change == 'generation' else 'mounted_path')
    library.seed(last, [TERM + '.mkv'])
    continuation = remaining_sources(library)
    if change == 'removed':
        del library.paths[mounts[0]['source_id']]
    elif change == 'epoch':
        cloud['epoch'] += 1
    elif change == 'account':
        cloud['account_id'] = scope(provider='115', account='b')['account_id']
    elif change in ('namespace', 'generation'):
        last[change] = 'c' * 64
    elif change in ('no_profile', 'no_partition'):
        del continuation[change[3:]]
    elif change in ('seen', 'offset', 'text'):
        continuation[change] = {'seen': '1', 'offset': '7', 'text': TERM[:2]}[change]
    remaining = library.render(continuation)
    if change:
        assert not remaining and not library.queries and library.ui.ended[-1][1]['succeeded'] is False
    else:
        [(target, _, _)] = works(remaining)
        assert library.ui.catalog.scope_params(last).items() <= target.items()
        assert {key for key, _ in library.queries} == {last['source_id']}


@pytest.mark.parametrize('populated, state', [(None, 'unindexed'), (0, 'empty'), (8, 'empty')])
def test_last_batch_distinguishes_no_index_from_no_match_across_batches(library, populated, state):
    paths = [library.mount() for _ in range(9)]
    if populated is not None:
        library.seed(paths[populated], ['other.mkv'])
    continuation = remaining_sources(library)
    assert continuation['seen'] == ('1' if populated == 0 else '0')
    assert not library.render(continuation)
    assert library.properties['Bobbi.Search.State'] == state
    assert TERM in library.ui.category


@pytest.mark.parametrize('last_batch', ['unindexed', 'miss', 'hit', 'altered_flag'])
def test_failure_in_previous_batch_survives_continuation_without_hiding_hits(library, last_batch):
    paths = [library.mount() for _ in range(9)]
    library.failed.add(paths[0]['source_id'])
    last = paths[-1]
    if last_batch == 'miss':
        library.seed(last, ['other.mkv'])
    elif last_batch in ('hit', 'altered_flag'):
        library.seed(last, ['release.mkv'], 'tv')
    continuation = remaining_sources(library)
    assert continuation['incomplete'] == '1'
    if last_batch == 'altered_flag':
        assert not library.render(dict(continuation, incomplete='0'))
        assert not library.queries and library.ui.ended[-1][1]['succeeded'] is False
        return

    rows = library.render(continuation)
    assert {key for key, _ in library.queries} == {last['source_id']}
    assert TERM in library.ui.category
    if last_batch == 'hit':
        [(target, item, folder)] = works(rows)
        assert TERM in item.label and folder and target['view'] == 'seasons'
        assert library.ui.catalog.scope_params(last).items() <= target.items()
        assert library.properties.get('Bobbi.Search.State') not in ('empty', 'unindexed', 'error')
    else:
        assert not rows and library.properties['Bobbi.Search.State'] == 'error'
