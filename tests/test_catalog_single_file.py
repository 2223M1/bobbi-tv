"""Explicit one-file clicks reuse real directory admission and ticket claims."""
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4
import sys

import pytest

from bobbi_core.file_ref import from_selected
from bobbi_platform.pan_accounts import PanError
from test_catalog_playback import catalog, play, FILE
from test_media_library_index import insert, command
from test_personal_catalog import catalog as ui_catalog, card
from test_ce2096_pan_playback import entry
from test_library_plugin import plugin


def confirm(scene, ref=None, kind='movie'):
    service, pans, expected, first, source, state = scene
    ref = ref or first
    item = service.index.item(expected, ref['id'])
    cmd = command(ref, revision=item['revision'])
    cmd['mapping'].update(kind=kind, title='Same Film', tmdb_id=42,
        season=1 if kind == 'tv' else None, episode=1 if kind == 'tv' else None)
    assert service.index.apply(expected, uuid4().hex, [cmd])['items'][0]['status'] == 'applied'


def selection(scene, parent_view='works'):
    service, pans, expected, ref, source, state = scene
    works = service.query(expected, query=dict(view='works'))
    parent = works['items'][0]['entity_id']
    if parent_view == 'episodes':
        seasons = service.query(expected, query=dict(view='seasons', parent_entity_id=parent))
        episodes = service.query(expected, query=dict(view='episodes', parent_entity_id=seasons['items'][0]['entity_id']))
        parent = episodes['items'][0]['entity_id']
    return dict(query=dict(view='files', parent_entity_id=parent),
                projection_revision=works['projection_revision'])


def add_version(scene):
    service, pans, expected, ref, source, state = scene
    other = from_selected(expected, dict(FILE, file_id='second', name='Directors.Cut.mkv'), 'folder')
    insert(service.index, [ref, other], source['id'], expected)
    confirm(scene, other)
    return other


@pytest.mark.parametrize('automatic', [True, False])
def test_second_cut_between_ticket_and_claim_only_blocks_automatic_choice(catalog, automatic):
    from bobbi_platform.catalog_picker import project
    service, _, expected, ref, source, state = catalog
    confirm(catalog)
    target = dict(key='tmdb:movie:42', season=None, episode=None)
    page = project(service.index, expected, target, {source['id']: source['name']})
    row, = page['items']
    proof = dict(target=target, stamp=row['stamp'], libraries=[source['id']])
    if automatic:
        proof['auto_group'] = page['auto_group']
    ticket = play(catalog, single=dict(picker_match=proof))['ticket']
    add_version(catalog)
    if automatic:
        with pytest.raises(PanError, match='CATALOG_SINGLE_CHANGED'):
            service.claim_play(ticket)
    else:
        assert service.claim_play(ticket)['file_ref'] == ref
    assert state.calls == 1


@pytest.mark.parametrize('kind', ['movie', 'tv'])
def test_confirmed_movie_or_episode_claims_existing_exact_file_once(catalog, kind):
    service, pans, expected, ref, source, state = catalog
    confirm(catalog, kind=kind)
    single = selection(catalog, 'episodes' if kind == 'tv' else 'works')
    ticket = play(catalog, single=single)['ticket']
    assert state.calls == 1
    assert service.claim_play(ticket)['file_ref'] == ref
    with pytest.raises(PanError, match='PAN_PLAY_EXPIRED'):
        service.claim_play(ticket)


@pytest.mark.parametrize('when', ['before_click', 'during_recheck', 'before_claim'])
def test_new_indexed_version_never_gets_silently_selected(catalog, when):
    service, pans, expected, ref, source, state = catalog
    confirm(catalog)
    single = selection(catalog)
    if when == 'before_click':
        add_version(catalog)
    elif when == 'during_recheck':
        state.before = lambda: add_version(catalog)
    if when == 'before_claim':
        ticket = play(catalog, single=single)['ticket']
        add_version(catalog)
        with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
            service.claim_play(ticket)
        assert ticket in pans.play_tickets  # The failed guard did not claim it.
    else:
        with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
            play(catalog, single=single)
        assert not pans.play_tickets


@pytest.mark.parametrize('change', ['unconfirmed', 'unavailable', 'season', 'tv_work', 'supplement'])
def test_shortcut_rejects_non_main_or_uncertain_group(catalog, change):
    service, pans, expected, ref, source, state = catalog
    confirm(catalog, kind='tv' if change in ('season', 'tv_work') else 'movie')
    single = selection(catalog)
    if change == 'season':
        page = service.query(expected, query=dict(view='seasons', parent_entity_id=single['query']['parent_entity_id']))
        single['query']['parent_entity_id'] = page['items'][0]['entity_id']
    elif change == 'unconfirmed':
        service.index.apply(expected, uuid4().hex, [command(ref, revision=1, action='unbind')])
    elif change == 'unavailable':
        service.dispatch('catalog_remove', dict(expected=expected, source_id=source['id']))
    elif change == 'supplement':
        single['query']['view'] = 'supplements'
    single['projection_revision'] = service.index.scope_revision(expected)
    with pytest.raises(ValueError):
        play(catalog, single=single)
    assert not pans.play_tickets and state.calls == 0


def test_guard_outlives_play_receipt_eviction(catalog):
    service, pans, expected, ref, source, state = catalog
    confirm(catalog)
    single = selection(catalog)
    ticket = play(catalog, single=single)['ticket']
    state.items = []
    for _ in range(129):
        with pytest.raises((ValueError, PanError)):
            play(catalog)
    assert ticket not in service.play_receipts and ticket in pans.play_tickets
    add_version(catalog)
    with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
        service.claim_play(ticket)


def test_host_claim_rechecks_shortcut_before_starting_history(catalog):
    from bobbi_platform.host import Host
    service, pans, expected, ref, source, state = catalog
    confirm(catalog)
    ticket = play(catalog, single=selection(catalog))['ticket']
    begun = []
    host = SimpleNamespace(stopping=Event(), accounts=True, catalog=service,
        _pans=lambda: pans, _file_history=lambda: SimpleNamespace(begin=begun.append))
    add_version(catalog)
    with pytest.raises(ValueError, match='CATALOG_SINGLE_CHANGED'):
        Host._dispatch(host, 'pan_claim_play', dict(ticket=ticket))
    assert not begun


def test_changed_scope_crosses_real_prepare_and_claim_ipc(catalog, tmp_path):
    from bobbi_platform.runtime import Runtime, call
    service, pans, expected, ref, source, state = catalog
    confirm(catalog)
    single = selection(catalog)
    ticket = play(catalog, single=single)['ticket']
    add_version(catalog)
    def dispatch(action, body):
        if action == 'pan_claim_play': return service.claim_play(body['ticket'])
        return service.dispatch(action, body)
    runtime = Runtime(dispatch, tmp_path / 'runtime.json')
    runtime.start()
    try:
        for action, body in (
                ('pan_claim_play', dict(ticket=ticket)),
                ('catalog_prepare_play', dict(expected=expected, object_id=ref['id'],
                    request_id=uuid4().hex, intent='play', single=single))):
            with pytest.raises(PanError, match='^CATALOG_SINGLE_CHANGED$'):
                call(action, body, path=runtime.path, expected_token=runtime.server.token)
    finally:
        runtime.close()


def test_changed_claim_cancels_scoped_owner_then_opens_versions(entry, monkeypatch):
    from bobbi_platform.catalog_routes import route
    builtins = []
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', builtins.append, raising=False)
    original = entry.module.call
    def rpc(action, body, **options):
        if action == 'pan_claim_play': raise ValueError('CATALOG_SINGLE_CHANGED')
        return original(action, body, **options)
    monkeypatch.setattr(entry.module, 'call', rpc)
    versions = route(action='personal_catalog', view='files', parent_entity_id='d'*64)
    entry.module.play(dict(ticket=entry.ticket), reservation=dict(account=entry.expected,
        versions=versions))
    assert builtins == ['ActivateWindow(Videos,"' + versions + '",return)']
    assert not entry.played and not entry.errors
    assert any(action == 'standard_playback' and body.get('operation') == 'cancel' for action, body in entry.calls)


def test_changed_prepare_cancels_before_opening_versions(entry, monkeypatch):
    from bobbi_platform.catalog_routes import route
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'))
    from lib.utils.views.personal_catalog import scope_key
    builtins = []
    def open_versions(command):
        assert entry.calls[-1][0] == 'standard_playback'
        assert entry.calls[-1][1]['operation'] == 'cancel'
        builtins.append(command)
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', open_versions, raising=False)
    original = entry.module.call
    def rpc(action, body, **options):
        if action == 'pan_status': return dict(providers=[dict(account=entry.expected)])
        if action == 'catalog_prepare_play': raise ValueError('CATALOG_SINGLE_CHANGED')
        return original(action, body, **options)
    monkeypatch.setattr(entry.module, 'call', rpc)
    monkeypatch.setattr(entry.module, '_history_record', lambda *args: None)
    versions = route(action='personal_catalog', view='files', parent_entity_id='d'*64)
    entry.module.indexed(dict(provider='quark', scope=scope_key(entry.expected), object_id='b'*64),
        single=dict(query=dict(view='files', parent_entity_id='d'*64), projection_revision=1), versions=versions)
    assert builtins == ['ActivateWindow(Videos,"' + versions + '",return)']
    assert not entry.played and not entry.errors


@pytest.mark.parametrize('entity,media', [('work', 'movie'), ('episode', 'tv')])
def test_render_only_builds_click_route_and_keeps_explicit_versions(ui_catalog, entity, media):
    ui = ui_catalog
    value = card(entity)
    value.update(media_kind=media, variant_count=1, available_count=1)
    ui.page['items'] = [value]
    ui.catalog.execute(ui.params, 17, ui.rpc)
    params = dict(parse_qsl(urlsplit(ui.rows[0][0]).query))
    assert params['action'] == 'personal_catalog_open' and not ui.rows[0][2]
    assert params['projection_revision'] == '1'
    assert ui.rows[0][1].properties['Bobbi.Catalog.ActionLabel'] == '播放本文件'
    manual = dict(parse_qsl(urlsplit(ui.rows[0][1].properties['Bobbi.Catalog.Variants']).query))
    assert manual['action'] == 'personal_catalog' and manual['view'] == 'files'
    assert [action for action, body in ui.query_calls] == ['pan_status', 'catalog_query', 'pan_status']
    assert not ui.resolved


def test_multi_version_render_keeps_choose_file_label(ui_catalog):
    ui = ui_catalog
    value = card('work')
    value['media_kind'] = 'movie'
    ui.page['items'] = [value]
    ui.catalog.execute(ui.params, 17, ui.rpc)
    target, item, folder = ui.rows[0]
    assert folder and dict(parse_qsl(urlsplit(target).query))['view'] == 'files'
    assert item.properties['Bobbi.Catalog.ActionLabel'] == '选择文件版本'
    assert item.properties['Bobbi.Catalog.Variants'] == target
    manual = dict(parse_qsl(urlsplit(target).query))
    assert manual['action'] == 'personal_catalog' and manual['view'] == 'files'


@pytest.mark.parametrize('enabled,expected', [(True, 'b'), (False, 'a')])
def test_version_list_prefers_the_requested_resolution_without_claiming_a_ticket(ui_catalog, monkeypatch, enabled, expected):
    ui = ui_catalog
    settings = SimpleNamespace(getSettingBool=lambda key: enabled, getSetting=lambda key: '1080p')
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda *_: settings))
    empty = SimpleNamespace(get_key_checked=lambda _: {})
    monkeypatch.setattr('lib.db.file_history.FileHistory', lambda: SimpleNamespace(database=empty))
    ui.params.update(view='files', parent_entity_id='f'*64)
    ui.page['items'] = [card('file', key*64, file_name=f'Film.{pixels}p.mkv', file_size=8192)
                        for key, pixels in (('a', 2160), ('b', 1080))]
    ui.catalog.execute(ui.params, 17, ui.rpc)
    targets = [dict(parse_qsl(urlsplit(row[0]).query))['object_id'] for row in ui.rows]
    assert targets[0] == expected*64 and set(targets) == {'a'*64, 'b'*64}
    assert not ui.resolved


@pytest.mark.parametrize('change', ['multiple', 'unavailable', 'unconfirmed', 'tv_work', 'season', 'mounted'])
def test_render_uncertain_or_browse_nodes_stay_directories(ui_catalog, change):
    ui = ui_catalog
    value = card('work')
    value.update(media_kind='movie', variant_count=1, available_count=1)
    account = ui.account
    if change == 'multiple': value['variant_count'] = 2
    elif change == 'unavailable': value.update(available_count=0, availability='unverified')
    elif change == 'unconfirmed': value['review_state'] = 'unmatched'
    elif change == 'tv_work': value['media_kind'] = 'tv'
    elif change == 'season': value['entity_kind'] = 'season'
    elif change == 'mounted': account = dict(reference_kind='local_path', source_id='b'*32, namespace='c'*64)
    url, folder = ui.catalog.card_target(value, account, {}, 1)
    action = dict(parse_qsl(urlsplit(url).query))['action']
    if change == 'mounted':
        assert not folder and action == 'personal_catalog_open'
    else:
        assert folder and action == 'personal_catalog'


@pytest.mark.parametrize('change', ['none', 'new_version', 'stale', 'unavailable', 'unconfirmed'])
def test_click_rechecks_bounded_scope_before_any_play(entry, monkeypatch, change):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'))
    from lib.utils.views.personal_catalog import scope_key
    scene = entry
    calls, entered, builtins = [], [], []
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', builtins.append, raising=False)
    row = dict(entity_id='b'*64, review_state='confirmed', availability='observed_present')
    page = dict(items=[row], projection_revision=3, next_cursor=None, truncated=False)
    if change == 'new_version': page['items'].append(dict(row, entity_id='c'*64))
    elif change == 'stale': page['projection_revision'] = 4
    elif change == 'unavailable': row['availability'] = 'observed_absent'
    elif change == 'unconfirmed': row['review_state'] = 'unmatched'
    def rpc(action, body, **options):
        calls.append((action, deepcopy(body)))
        if action == 'pan_status': return dict(providers=[dict(account=scene.expected)])
        if action == 'catalog_query': return deepcopy(page)
        pytest.fail(action)
    scene.module.call = rpc
    monkeypatch.setattr(scene.module, 'indexed', lambda *args, **kwargs: entered.append((args, kwargs)))
    scene.module.single(dict(provider='quark', scope=scope_key(scene.expected),
        parent_entity_id='d'*64, projection_revision='3', text='my cut'))
    assert next(body for action, body in calls if action == 'catalog_query')['limit'] == 2
    if change == 'none':
        assert len(entered) == 1 and not builtins
        assert entered[0][1]['single']['query']['text'] == 'my cut'
        assert entered[0][0][0]['object_id'] == 'b'*64
    else:
        assert not entered and len(builtins) == 1 and 'view=files' in builtins[0]
    assert not scene.played and not scene.errors


@pytest.mark.parametrize('wall', [True, False])
@pytest.mark.parametrize('changed', ['no', 'second', 'missing', 'stamp', 'offline'])
def test_single_auto_match_resolves_the_exact_file_on_click(ui_catalog, wall, changed):
    value = card('work')
    account = ui_catalog.account
    value.update(media_kind='movie', variant_count=1, available_count=1, review_state='auto_matched')
    stamp = 'f'*64 if wall else None
    route, folder = ui_catalog.catalog.card_target(value, None if wall else account, {}, 7, wall_stamp=stamp)
    assert not folder
    params = dict(parse_qsl(urlsplit(route).query))
    assert params['action']=='personal_catalog_open'
    query = dict(view='files', parent_entity_id=params['parent_entity_id'])
    def rpc(action, body):
        if action == 'pan_status':
            return dict(providers=[dict(account=account)])
        assert action in ('catalog_wall', 'catalog_query') and body['limit'] == 2
        row = dict(entity_id='a'*64, owner=account, review_state='auto_matched',
                   availability='unverified' if changed == 'offline' else 'observed_present')
        rows = [] if changed=='missing' else [row, row] if changed=='second' else [row]
        return dict(items=rows, stamp=stamp, projection_revision=8 if changed == 'stamp' else 7)
    versions, target = ui_catalog.catalog.single_target(params,rpc,query,7)
    assert 'view=files' in versions
    if changed == 'no':
        assert target[0]['object_id']=='a'*64 and target[1]['projection_revision']==7
    else:
        assert target is None
