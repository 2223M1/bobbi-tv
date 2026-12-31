"""Real Host scheduler, account CAS, scan/index, Kodi search and file ticket, offline CD2."""
from copy import deepcopy
from contextlib import closing
import json
import sqlite3
import sys
import time
from threading import Event, Lock
from types import SimpleNamespace
from uuid import uuid4
from urllib.parse import parse_qsl, urlsplit

import pytest

from bobbi_core.file_ref import from_selected
from bobbi_core.preparation_host import Lease, PreparationHost, ScopedProvider, configuration, downloads_enabled
from bobbi_platform import catalog_downloads as downloads, catalog_ui
from bobbi_platform.host import Host
from test_catalog_saved_views import create, database, views
from test_media_library_index import command
from test_pan_115_personal import SELECTED, drive
from test_personal_catalog import catalog, plugin

ROOT = downloads.ROOT


def entry(path, key, directory=False):
    return dict(path=path, name=path.rsplit('/', 1)[-1], file_id=str(key), directory=directory,
                forbidden=False, bytes=0 if directory else 8, hashes={'sha1': 'a' * 40})


@pytest.fixture
def case(tmp_path, drive):
    host = Host(tmp_path)
    host.pans, host.accounts = drive.pans, drive.legacy
    host.idle_probe, host.playing = lambda: True, False
    prep = host.preparation = PreparationHost.__new__(PreparationHost)
    prep.lock, prep.stop = Lock(), Event()
    prep.state, prep.dependency = 'RUNNING', {'ready': True}
    prep.lease = Lease(drive.legacy, drive.legacy.snapshot(), host.check_profile)
    state = SimpleNamespace(host=host, drive=drive, prep=prep, visits=[], closed=[], before=lambda path: None,
                            identity=dict(account_id=drive.expected['account_id'], legacy_scope='x'),
                            rows={'/115open': [entry(ROOT, 42, True)], ROOT: [entry(ROOT + '/Movie.mkv', 101)]})
    def read(path):
        state.visits.append(path)
        state.before(path)
        return deepcopy(state.rows[path])
    def factory():
        raw = SimpleNamespace(identified_files=read, provider_identity=lambda: state.identity,
                              session=SimpleNamespace(close=lambda: state.closed.append(True)))
        return ScopedProvider(raw, prep.lease, 'x')
    prep.lease.download_provider = factory
    host.downloads = downloads.IdleDownloads()
    yield state
    if host.index_worker:
        host.index_worker.join(3)
    if host.catalog:
        host.catalog.close()


def wait(case):
    catalog = case.host.catalog
    catalog.worker.join(4)
    assert not catalog.worker.is_alive()
    return catalog.index.jobs(case.drive.expected, task=catalog.task)['items'][0]


def tick(case, *, force=True, block=True):
    host = case.host
    if force:
        host.downloads.due = 0
    host.idle_check = 0
    previous = host.index_worker
    host._tick_catalog()
    if host.index_worker is None or host.index_worker is previous:
        return
    host.index_worker.join(3)
    assert not host.index_worker.is_alive()
    if block and host.catalog and host.catalog.worker:
        return wait(case)


def test_actual_index_search_and_native_playback_recheck(case, catalog, monkeypatch):
    job = tick(case)
    assert job['state'] == 'completed' and job['counts']['discovered'] == 1
    host, drive = case.host, case.drive
    assert case.visits == ['/115open', ROOT] and len(case.closed) == 2
    assert not drive.wire.calls and not host.pans.play_tickets
    assert not (host.root / 'bobi-prepared.json').exists()
    assert not (host.root / 'preparation').exists()
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata',
                        SimpleNamespace(apply=lambda *a, **kw: None, flush=lambda: None))
    monkeypatch.setattr(sys.modules['xbmcplugin'], 'setProperty', lambda *a: None, raising=False)
    def rpc(action, body):
        return drive.pans.status() if action == 'pan_status' else host.catalog.dispatch(action, body)
    catalog.catalog.execute(dict(mode='search_scopes', text='Movie', view='works'), 17, rpc)
    results = [(dict(parse_qsl(urlsplit(url).query)), item.label) for url, item, _ in catalog.rows]
    assert any(target.get('provider') == '115' and target.get('parent_entity_id') and 'Movie' in label
               for target, label in results)
    assert case.visits == ['/115open', ROOT] and not drive.wire.calls
    assert not any('115open' in url or drive.expected['account_id'] in url for url, _, _ in catalog.rows)
    saved = from_selected(drive.expected, SELECTED, '42')
    result = host.catalog.prepare_play(drive.expected, saved['id'], uuid4().hex, 'play')
    assert drive.wire.calls and host.catalog.claim_play(result['ticket'])['file_ref'] == saved


def test_repeated_observations_are_incremental_and_keep_manual_mapping(case, database):
    tick(case)
    index, expected = case.host.catalog.index, case.drive.expected
    storage, _ = database
    favorites = views.CatalogViews(storage.PickleDatabase())
    create(favorites, expected=expected, query=dict(text='Movie'))
    before = favorites.snapshot()
    file = from_selected(expected, SELECTED, '42')
    index.apply(expected, uuid4().hex, [command(file, title='User title')])
    start = index.scope_revision(expected)
    assert tick(case)['counts']['discovered'] == 0
    assert index.scope_revision(expected) == start
    case.rows[ROOT][0]['name'] = 'Renamed.mkv'
    case.rows[ROOT][0]['path'] = ROOT + '/Renamed.mkv'
    case.rows[ROOT].append(entry(ROOT + '/New.mkv', 102))
    tick(case)
    assert index.scope_revision(expected) > start
    assert index.item(expected, file['id'])['mapping']['title'] == 'User title'
    assert index.item(expected, file['id'])['file']['name'] == 'Renamed.mkv'
    assert index.db.execute('SELECT count(*) FROM objects').fetchone()[0] == 2
    case.rows[ROOT] = []
    assert tick(case)['state'] == 'completed'
    assert not index.query(expected)['items']
    assert {row['availability'] for row in index.query(expected,query=dict(view='files'))['items']} == {'observed_absent'}
    case.rows[ROOT] = [entry(ROOT + '/Movie.mkv', 101)]
    tick(case)
    assert index.item(expected, file['id'])['mapping']['title'] == 'User title'
    assert favorites.snapshot() == before


def test_sparse_listing_preserves_stronger_identity_and_user_source_name(case):
    owner = case.host._catalog()
    expected = case.drive.expected
    owner.dispatch('catalog_add', dict(expected=expected, name='My folder', parent='42'))
    tick(case)
    [source] = owner.dispatch('catalog_sources', dict(expected=expected))['items']
    assert source['name'] == 'My folder'
    case.rows[ROOT][0]['hashes'] = {}
    assert tick(case)['counts']['discovered'] == 0
    saved = from_selected(expected, SELECTED, '42')
    assert owner.index.trusted_file(expected, saved['id']) == saved
    case.rows[ROOT][0]['bytes'] += 1
    case.rows[ROOT].append(entry(ROOT + '/Sibling.mkv', 102))
    assert tick(case)['result_summary'] == 'SCAN_ITEMS_SKIPPED'
    assert owner.index.trusted_file(expected, saved['id']) == saved
    assert len(owner.index.query(expected)['items']) == 2


@pytest.mark.parametrize('stop', ['busy', 'playing', 'unverified', 'revoked', 'stopping', 'delay', 'disabled'])
def test_no_background_io_until_authorized_and_idle(case, stop):
    if stop == 'busy':
        case.host.idle_probe = lambda: False
    elif stop == 'playing':
        case.host.playing = True
    elif stop == 'unverified':
        case.prep.dependency['ready'] = False
    elif stop == 'revoked':
        case.prep.lease.revoked.set()
    elif stop == 'stopping':
        case.host.stopping.set()
    elif stop == 'disabled':
        case.prep.lease.download_provider = None
    tick(case, force=stop != 'delay')
    assert not case.visits and not case.host.catalog and not case.host.index_worker


@pytest.mark.parametrize('failure', ['escape', 'duplicate', 'self_id', 'duplicate_id', 'forbidden_escape',
                                    'mismatch', 'uid', 'network'])
def test_untrusted_or_incomplete_list_never_withdraws_records(case, failure):
    tick(case)
    expected, index = case.drive.expected, case.host.catalog.index
    revision = index.scope_revision(expected)
    rows = [entry(ROOT + '/New.mkv', 103)]
    if failure == 'escape':
        rows[0]['path'] = ROOT + '/../New.mkv'
    elif failure == 'duplicate':
        rows.append(entry(ROOT + '/New.mkv', 104))
    elif failure == 'self_id':
        rows[0]['file_id'] = '42'
    elif failure == 'duplicate_id':
        rows.append(entry(ROOT + '/Other.mkv', 103))
    elif failure == 'forbidden_escape':
        rows[0]['forbidden'] = True
        rows[0]['path'] = '/115open/another/New.mkv'
    def before(path):
        if path == ROOT:
            if failure == 'network':
                raise OSError('fixture-private-name')
            if failure == 'mismatch':
                case.identity['legacy_scope'] = 'changed'
            if failure == 'uid':
                case.identity['account_id'] = '115:' + 'b' * 64
    case.before, case.rows[ROOT] = before, rows
    job = tick(case)
    assert job['state'] == 'failed' and 'fixture-private-name' not in json.dumps(job)
    assert index.scope_revision(expected) == revision and len(index.query(expected)['items']) == 1


def test_idle_turn_resumes_without_reenumerating_committed_children(case, monkeypatch):
    monkeypatch.setattr(downloads, 'DIRECTORIES', 3)
    case.rows[ROOT] = [entry(ROOT + '/' + name, i, True) for i, name in enumerate(('A', 'B', 'C'), 100)]
    for i, name in enumerate(('A', 'B', 'C'), 200):
        path = ROOT + '/' + name
        case.rows[path] = [entry(path + '/' + name + '.mkv', i)]
    job = tick(case)
    assert job['state'] == 'interrupted' and job['result_summary'] == 'SCAN_IDLE_PAUSED'
    assert case.visits == ['/115open', ROOT, ROOT + '/A', ROOT + '/B']
    assert not tick(case, force=False)
    assert tick(case)['result_summary'] == 'SCAN_RESUMED_PARTIAL'
    assert case.visits[4:] == ['/115open', ROOT, ROOT + '/C']
    assert len(case.host.catalog.index.query(case.drive.expected)['items']) == 3


def test_idle_hint_stays_with_latest_scan_of_its_own_directory(case, monkeypatch):
    monkeypatch.setattr(downloads, 'PAGES', 1)
    case.rows[ROOT] = [entry(ROOT + '/%d.mkv' % i, i) for i in range(100, 121)]
    tick(case)
    owner, expected = case.host.catalog, case.drive.expected
    [cloud] = owner.dispatch('catalog_sources', dict(expected=expected))['items']
    # A newer manual task on an identically named folder cannot take over the hint.
    manual = owner.dispatch('catalog_add', dict(expected=expected, name=cloud['name'], parent='43'))['source_id']
    task = owner.index.start(manual, expected)
    owner.index.finish(task, 'failed', 'PAN_BUDGET_EXHAUSTED')
    sources = {r['id']: r for r in owner.dispatch('catalog_sources', dict(expected=expected))['items']}
    paused = sources[cloud['id']]
    assert '空闲时自动续扫' in catalog_ui.source_status(paused)
    assert '请重新扫描' in catalog_ui.source_status(sources[manual])
    assert paused['observation'] == dict(coverage='partial', availability='unverified',
        latest_state='interrupted', recheck_required=True, indexed_count=20, scan_hint='SCAN_IDLE_PAUSED',
        counts=dict(pages=1, scanned=20, discovered=20))
    assert 'scan_hint' not in sources[manual]['observation']
    assert 'scan_hint' not in owner.source_observation(dict(expected, epoch=expected['epoch'] + 1), cloud['id'])
    assert tick(case)['result_summary'] == 'SCAN_RESUMED_PARTIAL'
    checked = owner.source_observation(expected, cloud['id'])
    assert checked['scan_hint'] == 'SCAN_RESUMED_PARTIAL' and checked['indexed_count'] == 21
    assert checked['recheck_required'] and checked['coverage'] == 'partial'
    task = owner.index.start(cloud['id'], expected)
    assert 'scan_hint' not in owner.source_observation(expected, cloud['id'])
    owner.index.finish(task, 'interrupted', 'SERVICE_RESTART')
    stopped = owner.source_observation(expected, cloud['id'])
    assert 'scan_hint' not in stopped and '请重新扫描' in catalog_ui.source_status(dict(observation=stopped))


@pytest.mark.parametrize('bad', ['forbidden', 'no_id', 'wrong_id', 'directory', 'empty', 'oversized', 'sha1'])
def test_skipped_items_preserve_unseen_members_and_admit_valid_siblings(case, bad):
    tick(case)
    index, expected = case.host.catalog.index, case.drive.expected
    item = entry(ROOT + ('/Locked' if bad == 'directory' else '/Unusable.mkv'), 104, bad == 'directory')
    if bad in ('forbidden', 'no_id', 'directory'):
        item['forbidden'] = True
        if bad == 'no_id':
            item['file_id'] = ''
    elif bad == 'wrong_id':
        item['file_id'] = '0'
    elif bad == 'empty':
        item['bytes'] = 0
    elif bad == 'oversized':
        item['bytes'] = 513 * 1024**3
    else:
        item['hashes'] = dict(sha1='invalid')
    case.rows[ROOT] = [item, entry(ROOT + '/Sibling.mkv', 102)]
    job = tick(case)
    assert job['state'] == 'interrupted' and job['result_summary'] == 'SCAN_ITEMS_SKIPPED'
    assert item['path'] not in case.visits and item['name'] not in json.dumps(job)
    assert index.db.execute('SELECT COUNT(*) FROM objects').fetchone()[0] == 2
    assert index.db.execute('SELECT SUM(available) FROM memberships').fetchone()[0] == 2
    assert index.query(expected, query=dict(text='Sibling'))['items']
    case.rows[ROOT] = case.rows[ROOT][1:]
    assert tick(case)['state'] == 'completed'
    assert index.db.execute('SELECT SUM(available) FROM memberships').fetchone()[0] == 1


@pytest.mark.parametrize('excluded', [False, True])
def test_deep_idle_walk_survives_reopen_and_reads_each_of_78_packs_once(case, excluded):
    host = case.host
    case.rows[ROOT] = [entry(ROOT + '/Film%d.mp4' % i, i + 50) for i in range(4)]
    packs = [ROOT + '/Pack%02d' % n for n in range(78)]
    for n, path in enumerate(packs):
        case.rows[ROOT].append(entry(path, n + 100, True))
        case.rows[path] = [entry(path + '/Pack%02d.S01E%02d.mkv' % (n, i + 1), 200 + 4*n + i)
                           for i in range(4)]
    if excluded:
        case.rows[packs[7]][:0] = [dict(entry(packs[7] + '/Notes.txt', 600), forbidden=True),
                                   dict(entry(packs[7] + '/Pending.mkv', 601), bytes=0)]
    for turn in range(14):
        if turn == 3:
            host.catalog.close()
            host.catalog = None
        job = tick(case)
        if job['result_summary'] == ('SCAN_ITEMS_SKIPPED' if excluded else 'SCAN_RESUMED_PARTIAL'):
            break
        assert job['result_summary'] == 'SCAN_IDLE_PAUSED'
    else:
        pytest.fail('bounded idle turns did not drain the persisted frontier')
    assert all(case.visits.count(path) == 1 for path in packs)
    assert host.catalog.index.db.execute('SELECT count(*) FROM objects').fetchone()[0] == 316
    assert not case.drive.wire.calls


def test_resumed_same_name_directory_replacement_is_rejected(case, monkeypatch):
    monkeypatch.setattr(downloads, 'DIRECTORIES', 2)
    case.rows[ROOT] = [entry(ROOT + '/A', 801, True), entry(ROOT + '/B', 802, True)]
    case.rows[ROOT + '/A'] = []
    assert tick(case)['result_summary'] == 'SCAN_IDLE_PAUSED'
    case.rows[ROOT][1]['file_id'] = '999'
    assert tick(case)['result_summary'] == 'CATALOG_AUTHORITY_CHANGED'
    assert ROOT + '/B' not in case.visits
    [source] = case.host.catalog.dispatch('catalog_sources', dict(expected=case.drive.expected))['items']
    assert '检查账号权限后重扫' in catalog_ui.source_status(source)


def test_one_local_page_per_checkpoint_and_one_cd2_call_per_directory(case, monkeypatch):
    case.rows[ROOT] = [entry(ROOT + '/%d.mkv' % i, i) for i in range(100, 145)]
    monkeypatch.setattr(downloads, 'PAGES', 2)
    assert tick(case)['counts'] == dict(pages=2, scanned=40, discovered=40)
    assert case.visits == ['/115open', ROOT]
    assert tick(case)['counts'] == dict(pages=1, scanned=5, discovered=5)
    assert case.host.catalog.index.db.execute('SELECT count(*) FROM objects').fetchone()[0] == 45


@pytest.mark.parametrize('stop', ['play', 'profile', 'logout', 'cancel'])
def test_cancellation_or_revocation_rejects_late_directory_page(case, stop):
    waiting, release = Event(), Event()
    def before(path):
        if path == ROOT:
            waiting.set()
            assert release.wait(3)
    case.before = before
    tick(case, block=False)
    try:
        assert waiting.wait(3)
        if stop == 'play':
            case.host.playing = True
        elif stop == 'profile':
            case.host.profile_current = lambda: False
        elif stop == 'logout':
            case.drive.legacy.logout(case.drive.legacy.snapshot())
        else:
            case.host.catalog.dispatch('catalog_cancel', dict(expected=case.drive.expected, task_id=case.host.catalog.task))
    finally:
        release.set()
    assert wait(case)['state'] in ('canceled', 'interrupted')
    assert not case.host.catalog.index.query(case.drive.expected)['items']


def test_removed_directory_stays_removed_across_restart(case):
    tick(case)
    host, expected = case.host, case.drive.expected
    [source] = host.catalog.dispatch('catalog_sources', dict(expected=expected))['items']
    host.catalog.dispatch('catalog_remove', dict(expected=expected, source_id=source['id']))
    host.catalog.close()
    host.catalog = None
    case.visits.clear()
    tick(case)
    assert not case.visits and not host.catalog.dispatch('catalog_sources', dict(expected=expected))['items']


@pytest.mark.parametrize('late', ['/115open', ROOT])
def test_leaving_and_reentering_cinema_cannot_reactivate_inflight_work(case, late):
    host = case.host
    def before(path):
        if path == late:
            host.leave_home()
            host.idle = True  # Back in the same cinema/profile before the old reply arrives.
    case.before = before
    job = tick(case)
    if late == '/115open':
        assert not job and not host.catalog.dispatch('catalog_sources', dict(expected=case.drive.expected))['items']
    else:
        assert job['result_summary'] == 'SCAN_IDLE_PAUSED'
    assert not host.catalog.index.query(case.drive.expected)['items']
    case.before = lambda path: None
    assert tick(case)['state'] == 'completed'


@pytest.mark.parametrize('registered', [False, True])
def test_busy_registry_only_delays_first_binding_with_short_timeout(case, registered, monkeypatch):
    host = case.host
    owner = host._catalog()
    if registered:
        assert tick(case)['state'] == 'completed'
    case.visits.clear()
    original = owner.registry.open
    connections = []
    def opening(**kwargs):
        store = original(**kwargs)
        connections.append((store.read_only, store.db.execute('PRAGMA busy_timeout').fetchone()[0]))
        return store
    monkeypatch.setattr(owner.registry, 'open', opening)
    with closing(sqlite3.connect(host.root / 'libraries.sqlite3')) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('BEGIN IMMEDIATE')
        job = tick(case)
        assert connections and all(timeout <= 50 for _, timeout in connections)
        if registered:
            assert all(read_only for read_only, _ in connections)
            assert job['state'] == 'completed' and case.visits == ['/115open', ROOT]
        else:
            assert not job and case.visits == ['/115open']
            assert host.downloads.due > time.monotonic() + 240
    assert tick(case)['state'] == 'completed'


def test_setting_is_an_optional_boolean(tmp_path):
    path = tmp_path / 'preparation.json'
    config = dict(schema=1, enabled=True, account='a' * 64, destination='/115open/fixture',
                  cd2_endpoint='http://127.0.0.1:19798', torrserver_endpoint='http://127.0.0.1:8090',
                  cd2_token_file='token', download_capability='GetDownloadUrlPath')
    assert not downloads_enabled(config)
    assert downloads_enabled(dict(config, reconcile_downloads=True))
    assert downloads_enabled(dict(config, destination=ROOT))
    path.write_text(json.dumps(dict(config, destination=ROOT, reconcile_downloads=False)))
    assert not downloads_enabled(configuration(path))
    path.write_text(json.dumps(dict(config, reconcile_downloads='false')))
    with pytest.raises(ValueError):
        configuration(path)
