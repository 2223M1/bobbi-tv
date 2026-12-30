"""Two independently registered server libraries, real catalog DB and picker pool."""
from contextlib import closing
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
from test_media_library_index import index, insert, command, scope
from test_catalog_file_projection_contract import describe
from test_catalog_service import Pans
from test_catalog_wall import wall
from test_local_catalog_source import local, scan as scan_local
from test_network_catalog_source import network, scan as scan_network
from test_scan_source_ports import cd2, mounted_ui, scan as scan_mount
from test_library_plugin import plugin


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


@pytest.mark.parametrize('difference', ['', 'content', 'unknown', 'size', 'cut', 'review'])
def test_only_independently_reviewed_identical_115_copies_can_share_an_auto_choice(index, difference):
    account = scope(provider='115')
    def copy(key):
        return from_selected(account, dict(file_id=key, name='Film 1080p.mkv', size=100,
                              directory=False, sha1='a'*40), 'folder')
    first, second = copy('1'), copy('2')
    if difference == 'content':
        second['fingerprint']['value'] = 'b'*40
    elif difference == 'unknown':
        second['fingerprint'] = None
    elif difference == 'size':
        second['size'] += 1
    elif difference == 'review':
        second['name'] = 'Film {tmdb-42} 1080p.mkv'
    insert(index, [first, second], expected=account)
    for raw in (first, second):
        if raw is second and difference == 'review':
            continue
        edit = command(raw, title='Film')
        cut = 'Extended' if difference == 'cut' and raw is second else 'Theatrical'
        edit['mapping'].update(kind='movie', tmdb_id=42, version=cut)
        index.apply(account, uuid4().hex, [edit])
    target = owned.target_for({'tmdb_id': 42}, 'movies', {})
    page = cp.project(index, account, target, {'a'*32: 'Films'})
    assert len(page['items']) == 2 and not page['truncated']
    assert bool(page['auto_group']) == (not difference)
    assert all('fingerprint' not in item and 'sha1' not in item for item in page['items'])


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
        SimpleNamespace(is_current=lambda:False),None,None)))
    assert not owned.play_selected(window,row)


def search(owner, tmdb=10):
    client = SimpleNamespace(_catalog=lambda: owner)
    calls = []
    def query(action, body, timeout):
        calls.append((action, body))
        return cp.discover(client, **body)
    target = owned.target_for({'tmdb_id': tmdb}, 'movies', {})
    result = owned.candidates((None, None, query), None, target)
    assert calls == [('catalog_picker_variants', {'target': target})]
    return result


def test_one_lookup_covers_every_server_and_drive_without_remote_io(tmp_path):
    from bobbi_platform.pan_accounts import ALL_NAMES, SERVER_PROVIDERS
    accounts = {p: scope(provider=p) for p in ALL_NAMES}
    for p, _ in SERVER_PROVIDERS:
        accounts[p].update(source_id='a' * 32, generation='b' * 64, epoch=0)
    pans = Pans(accounts['115'], lambda *_: pytest.fail('network lookup'))
    pans.accounts.snapshot = lambda provider: dict(accounts[provider])
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        sources = {p: store.save_directory('Library', a, 'original-private-folder')['id'] for p, a in accounts.items()}
    with closing(CatalogService(tmp_path, pans)) as owner:
        for p, expected in accounts.items():
            identifier = file_id('film', 'version', 'part') if p in dict(SERVER_PROVIDERS) else '12'
            if p == 'aliyun':
                identifier = 'drv:12'
            reference = from_selected(expected, dict(file_id=identifier, server_id='srv', directory=False,
                name='Movie.2024.1080p.mkv', size=1234), 'original-private-folder')
            insert(owner.index, [reference], sources[p], expected)
            describe(owner.index, reference, 'Cut', expected=expected)
        trace = []
        owner.index.db.set_trace_callback(trace.append)
        rows = search(owner)
        assert len(ALL_NAMES) == len(rows) == len({row.guid for row in rows}) == 13
        assert {row.indexer for row in rows} == set(ALL_NAMES.values())
        assert {row.indexed_params['provider'] for row in rows} == set(accounts)
        assert not pans.calls
        assert sum('group_concat(wm.source)' in sql for sql in trace) == 1
        assert 'original-private-folder' not in repr(rows)
        assert all(a['account_id'] not in repr(rows) for a in accounts.values())
        assert all(not row.url and row.reviewed for row in rows)


def test_joint_picker_has_one_row_per_active_file_and_revokes_during_assembly(wall, monkeypatch):
    rows = search(wall.owner)
    assert {r.indexed_params['object_id'] for r in rows} == {r['id'] for r in wall.files[:2]}
    assert wall.files[-1]['id'] not in repr(rows)
    project = cp._variants
    def rotate(*args, **kwargs):
        items = project(*args, **kwargs)
        wall.live['quark'] = scope('c', epoch=7)
        return items
    monkeypatch.setattr(cp, '_variants', rotate)
    with pytest.raises(ValueError, match='AUTHORITY_CHANGED'):
        search(wall.owner)


def test_local_autolink_can_be_selected_but_cannot_replace_a_file_or_auto_play(local):
    owner, source, media, _ = local
    (media / 'Movie.nfo').write_bytes(b'<movie><title>Movie</title><tmdbid>77</tmdbid></movie>')
    scan_local(local)
    row, = search(owner, 77)
    assert row.indexed_params['source'] == source.id and row.indexer == '本地' and not row.reviewed
    assert not row.url and str(media) not in repr(row)
    (media / 'Movie.mkv').write_bytes(b'replacement')
    with pytest.raises(ValueError, match='CATALOG_FILE_CHANGED'):
        owner.dispatch('catalog_local_prepare', dict(source_id=source.id,
            object_id=row.indexed_params['object_id'], intent='play', picker_match=row.match, request_id=uuid4().hex))
    assert not owner.mounted.tickets


def test_nas_picker_never_lists_files_and_hides_rotated_credential(network):
    from dataclasses import replace
    owner, source, upstream, _ = network
    scan_network(network)
    active = owner.mounted.network_port.scope(source.id)
    chosen = next(row for row in owner.query(active, query={'view': 'files'})['items']
                  if row['display_title'] == 'Movie.mkv')
    reference = owner.index.trusted_mounted_file(active, chosen['entity_id'])
    describe(owner.index, reference, 'Original', expected=active)
    upstream.calls.clear()
    row, = search(owner)
    assert row.indexer == 'NAS' and row.reviewed
    assert all(s not in repr(row) for s in (source.location, 'private-user', 'secret-password'))
    with closing(Registry(owner.root / 'libraries.sqlite3')) as store:
        store.save(replace(source, password='changed'))
    assert not search(owner)
    assert not upstream.calls


@pytest.mark.parametrize('change', ['none', 'after_prepare', 'after_claim'])
def test_mount_picker_uses_original_host_and_rechecks_the_work_at_each_step(cd2, mounted_ui, change):
    from bobbi_platform.paths import ProfileBinding
    owner, source, media, _ = cd2
    scan_mount(cd2)
    active = owner.mounted.authority(source.id)
    chosen = next(row for row in owner.query(active, query={'view': 'files'})['items']
                  if row['display_title'] == 'Movie.mkv')
    reference = owner.index.trusted_mounted_file(active, chosen['entity_id'])
    describe(owner.index, reference, 'Original', expected=active)
    row, = search(owner)
    assert row.indexer == 'CD2' and row.indexed_params['source'] == source.id
    def change_mapping(action, body):
        if action == {'after_prepare': 'catalog_mount_prepare', 'after_claim': 'catalog_mount_claim'}.get(change):
            describe(owner.index, reference, 'Not this work', expected=active, tmdb=11)
    mounted_ui.after_action = change_mapping
    binding = ProfileBinding(lambda _: owner.root)
    transport = (binding, None, mounted_ui.dispatch)
    sink = {}
    result = mounted_ui.playback.indexed(row.indexed_params, single={'picker_match': row.match},
        transport=transport, request_sink=sink)
    played = [args for op, args in mounted_ui.plugin.calls if op == 'play']
    assert bool(result) == bool(played) == (change == 'none')
    assert not mounted_ui.plugin.resolved and len(sink['request_id']) == 32
    assert not any(action.startswith('pan_') for action, _ in mounted_ui.calls)
    if played:
        (url, item), = played
        assert item.properties['bobbi.standard.request'] == sink['request_id']
        assert mounted_ui.owner.observe(sink['request_id'], url, 1, 120)
        assert not mounted_ui.history
