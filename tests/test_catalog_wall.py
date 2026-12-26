"""Two providers and one local library through the real Registry and SQLite owner."""
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
import sys
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import pytest

from bobbi_core.catalog_query import wire, work_id
from bobbi_platform.catalog_navigation import public_holdings
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
from test_catalog_service import Pans
from test_catalog_file_projection_contract import describe
from test_local_catalog_source import local, scan
from test_media_library_index import command, insert, ref, scope
from test_network_catalog_source import network, scan as remote_scan
from test_personal_catalog import catalog, plugin


@pytest.fixture
def wall(tmp_path):
    accounts = [scope(), scope('b', 'uc'), scope('c')]
    live = {account['provider']: account for account in accounts[:2]}
    pans = Pans(accounts[0], lambda *_: pytest.fail('Wall must not contact any server'))
    pans.accounts.snapshot = lambda provider: dict(live[provider])
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        roots = [store.save_directory('Source ' + str(i), account, 'private-root-' + str(i))['id']
                 for i, account in enumerate(accounts)]
    with closing(CatalogService(tmp_path, pans)) as owner:
        files = []
        for i, (account, source) in enumerate(zip(accounts, roots)):
            original = ref(1, expected=account, name='Film.%s.2160p.DV.Atmos.mkv' % i)
            files.append(original)
            insert(owner.index, [original], expected=account, source=source)
            describe(owner.index, original, 'Edition ' + str(i), expected=account,
                     title='A hidden title' if i == 2 else 'Film')
        yield SimpleNamespace(owner=owner, accounts=accounts, live=live, roots=roots,
                              files=files, page=lambda **args: owner.dispatch('catalog_wall', args))


def versions(work):
    return dict(view='files', parent_entity_id=work['entity_id'])


def test_authorized_versions_are_projected_once_including_public_holdings(wall):
    page = wall.page()
    work, = page['items']
    assert work['entity_id'] == work_id('tmdb:movie:10')
    assert work['variant_count'] == work['source_count'] == work['available_count'] == 2
    assert work['display_title'] == 'Film'
    assert all(value not in repr(page) for value in ('private-root', 'account_id', 'provider', 'A hidden title'))
    assert wall.owner.visible_sources(page['stamp']).groups() == tuple(
        (account, {root: 'Source ' + str(i)}) for i, (account, root) in enumerate(zip(wall.accounts[:2], wall.roots)))
    details = wall.page(query=versions(work), stamp=page['stamp'])
    assert [row['owner'] for row in details['items']] == wall.accounts[:2]
    assert [row['entity_id'] for row in details['items']] == [file['id'] for file in wall.files[:2]]
    assert all('file_ref' not in row and 'private-root' not in repr(row) for row in details['items'])
    assert len(wire(details)) < 15000
    overlay = public_holdings(wall.owner, wall.owner.pans, ['tmdb:movie:10', 'tmdb:movie:11'])
    assert overlay['stamp'] == page['stamp']
    assert [row['file_count'] for row in overlay['items']] == [2, 0]
    assert wall.owner.pans.calls == []
    assert not wall.owner.single_tickets and not wall.owner.mounted.tickets


def test_old_wall_links_expire_across_logout_relogin_profile_switch_and_removal(wall):
    page = wall.page()
    args = dict(query=versions(page['items'][0]), stamp=page['stamp'])
    wall.live['quark'] = scope('c', epoch=2)
    with pytest.raises(ValueError, match='AUTHORITY_CHANGED'):
        wall.page(**args)
    wall.live['quark'] = scope(epoch=3)
    with pytest.raises(ValueError, match='AUTHORITY_CHANGED'):
        wall.page(**args)
    with closing(Registry(wall.owner.root / 'libraries.sqlite3')) as registry:
        registry.remove_directory(wall.roots[0])
    fresh = wall.page()
    assert fresh['items'][0]['variant_count'] == 1
    assert wall.page(**dict(args, stamp=fresh['stamp']))['items'][0]['owner']['provider'] == 'uc'
    wall.owner.profile_current = lambda: False
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        wall.page()
    wall.owner.profile_current = lambda: True
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        wall.page()


def test_late_switch_during_sql_does_not_publish_the_old_snapshot(wall, monkeypatch):
    query = wall.owner.index.query
    def switched(*args, **kwargs):
        page = query(*args, **kwargs)
        wall.live['quark'] = scope('c', epoch=2)
        return page
    monkeypatch.setattr(wall.owner.index, 'query', switched)
    with pytest.raises(ValueError, match='AUTHORITY_CHANGED'):
        wall.page()


def test_review_rename_paging_visibility_and_reclassification_do_not_cross_files(wall):
    file, current = wall.files[0], wall.accounts[0]
    first = wall.page()
    args = dict(query=versions(first['items'][0]), stamp=first['stamp'], limit=1)
    part = wall.page(**args)
    cursor = part['next_cursor']
    assert cursor and wall.page(**args, cursor=cursor)['items'][0]['entity_id'] == wall.files[1]['id']
    renamed = dict(file, name='Renamed.mkv')
    insert(wall.owner.index, [renamed], source=wall.roots[0], expected=current)
    with pytest.raises(ValueError, match='CURSOR_STALE'):
        wall.page(**args, cursor=cursor)
    assert wall.page()['items'][0]['variant_count'] == 2
    describe(wall.owner.index, renamed, 'User correction', tmdb=12, expected=current, title='Different')
    assert len(wall.page()['items']) == 2
    wall.owner.index.apply(current, uuid4().hex, [command(renamed, 2, 'undo')])
    assert wall.page()['items'][0]['variant_count'] == 2
    wall.owner.index.apply(current, uuid4().hex, [command(renamed, 3, 'ignore')])
    assert wall.page()['items'][0]['variant_count'] == 1
    assert wall.page(**args)['items'][0]['owner'] == wall.accounts[1]


def test_untrusted_request_cannot_supply_an_account_or_stale_scope(wall):
    for body in (dict(query=dict(view='files')), dict(query=dict(parent_entity_id='a' * 64)),
                 dict(stamp='x'), dict(owners=wall.accounts), dict(expected=wall.accounts[2])):
        with pytest.raises(ValueError):
            wall.page(**body)


def test_offline_local_files_remain_browsable_without_a_probe_or_play_permission(local, monkeypatch):
    owner, source, media, _ = local
    (media / 'Movie.nfo').write_bytes(b'<movie><title>Film</title><tmdbid>77</tmdbid></movie>')
    scan(local)
    media.rename(media.with_name('offline'))
    monkeypatch.setattr(owner.mounted.local_port, 'describe', lambda *_: pytest.fail('No directory probes'))
    page = owner.dispatch('catalog_wall', {})
    movie, = [r for r in page['items'] if r['media_kind'] == 'movie']
    result = owner.dispatch('catalog_wall', dict(query=versions(movie), stamp=page['stamp']))
    row, = result['items']
    assert row['owner']['source_id'] == source.id and row['owner']['reference_kind'] == 'local_path'
    assert 'history_key' not in row and 'relative' not in row and 'root_signature' not in row['owner']


def test_network_credential_change_hides_prior_membership_and_never_contacts_the_nas(network):
    from dataclasses import replace
    owner, source, wire, _ = network
    assert remote_scan(network)['state'] == 'completed'
    wire.calls.clear()
    initial = owner.dispatch('catalog_wall', {})
    assert len(initial['items']) == 2
    with closing(Registry(owner.root / 'libraries.sqlite3')) as registry:
        registry.save(replace(source, password='another credential'))
    with pytest.raises(ValueError, match='AUTHORITY_CHANGED'):
        owner.dispatch('catalog_wall_check', dict(stamp=initial['stamp']))
    assert not owner.dispatch('catalog_wall', {})['items']
    assert not wire.calls


def params(url):
    return dict(parse_qsl(urlsplit(url).query))


def test_real_wall_to_version_directory_has_inline_targets_and_exact_private_progress(wall, catalog, monkeypatch):
    history = {ref['id']: dict(id=ref['id'], file_ref=ref, position=i * 10, duration=100)
               for i, ref in enumerate(wall.files, start=1)}
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='records', record=deepcopy,
        FileHistory=lambda: SimpleNamespace(database=SimpleNamespace(get_key_checked=lambda _: history))))
    calls = []
    def rpc(action, body):
        calls.append(action)
        return wall.owner.dispatch(action, body)
    catalog.catalog.execute(dict(wall='1'), 17, rpc)
    target, item, folder = catalog.rows.pop()
    assert folder and item.properties['Bobbi.Catalog.Variants'] == target
    assert params(target)['view'] == 'files' and params(target)['wall'] == '1'
    assert not {'account_id', 'provider', 'source', 'namespace'} & set(params(target))
    catalog.catalog.execute(params(target), 17, rpc)
    assert len(catalog.rows) == 2
    for i, (route, item, folder) in enumerate(catalog.rows):
        assert not folder and params(route)['action'] == 'personal_catalog_play'
        assert params(route)['scope'] == catalog.catalog.scope_key(wall.accounts[i])
        assert params(route)['object_id'] == wall.files[i]['id']
        assert item.properties['PercentPlayed'] == str((i + 1) * 10)
        assert '4K' in item.properties['Bobbi.Catalog.FilenameSpecs']
    assert calls == ['catalog_wall', 'catalog_wall_check'] * 2
    assert not catalog.resolved


def test_late_account_switch_while_rendering_discards_all_mixed_cards(wall, catalog, monkeypatch):
    def switched(*args):
        wall.live['quark'] = scope('c', epoch=2)
    monkeypatch.setattr(catalog.catalog, 'decorate', switched)
    catalog.catalog.execute(dict(wall='1'), 17, wall.owner.dispatch)
    assert not catalog.rows and catalog.ended[-1][1]['succeeded'] is False


def test_home_rail_is_hidden_when_any_contributing_account_is_revoked(wall, catalog):
    catalog.catalog.execute(dict(wall='1', mode='rail'), 17, wall.owner.dispatch, rail_cache={})
    _, item, _ = catalog.rows[0]
    gate = item.properties['node.visible']
    assert ' + ' in gate
    for account in wall.accounts[:2]:
        assert catalog.catalog.scope_key(account) in gate
    assert catalog.catalog.scope_key(wall.accounts[2]) not in gate
