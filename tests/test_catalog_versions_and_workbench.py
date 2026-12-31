"""B01/B02: bounded file descriptions, one TV browser and original-ID recovery."""
from pathlib import Path
import json
import tracemalloc
import time
from types import SimpleNamespace
import sys
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
for addon in ('script.module.bobbi.core', 'script.module.bobbi.platform'):
    sys.path.insert(0, str(ROOT/'addons'/addon/'lib'))

from bobbi_core.catalog_query import opaque, wire
from bobbi_platform import catalog_ui
from test_catalog_query import index, confirm
from test_media_library_index import insert, ref, scope, command
from test_personal_catalog import catalog, card, plugin
from test_catalog_tv_candidates import tv, writes


@pytest.mark.parametrize('kind', ['movie', 'tv'])
def test_three_versions_keep_original_file_details_only_at_file_layer(index, kind):
    files = [dict(ref(n, name='Original.%d.mkv' % n), size=1000 + n) for n in range(3)]
    insert(index, files)
    for number, file in enumerate(files):
        cmd = command(file)
        cmd['mapping'] = dict(kind=kind, title='Same work', tmdb_id=123,
            season=1 if kind == 'tv' else None, episode=2 if kind == 'tv' else None, version='版本%d' % number)
        index.apply(scope(), uuid4().hex, [cmd])
    works = index.query(scope())['items']
    assert len(works) == 1 and works[0]['variant_count'] == 3
    assert not {'file_size', 'file_name', 'version_label', 'sources', 'history_key'} & set(works[0])
    parent = works[0]['entity_id']
    if kind == 'tv':
        season = index.query(scope(), query=dict(view='seasons', parent_entity_id=parent))['items'][0]
        parent = index.query(scope(), query=dict(view='episodes', parent_entity_id=season['entity_id']))['items'][0]['entity_id']
    rows = index.query(scope(), query=dict(view='files', parent_entity_id=parent), source_names={'a'*32: '我的收藏'})['items']
    assert len(rows) == 3
    by_id = {row['entity_id']: row for row in rows}
    for number, file in enumerate(files):
        row = by_id[file['id']]
        assert row['file_name'] == file['name'] and row['file_size'] == file['size']
        assert row['version_label'] == '版本%d' % number
        assert row['sources'] == [dict(id='a'*32, name='我的收藏')]
        assert row['history_key'] == opaque(file['id'], file['size'], file['fingerprint'])


def test_long_file_version_pages_still_fit_wire_budget_and_cursor(index):
    files = [ref(n, name='长中文名称'*100 + str(n) + '.mkv') for n in range(35)]
    task = index.start('a'*32, scope());index.begin(task)
    for start in (0, 20):
        index.batch(task, files[start:start+20], dict(page=start), len(files[start:start+20]))
    index.finish(task, 'completed')
    for file in files:
        confirm(index, file)
    query, cursor, seen = dict(view='files'), None, []
    while True:
        result = index.query(scope(), query=query, cursor=cursor, limit=32, source_names={'a'*32: '来源'*80})
        assert len(wire(result)) <= 15000 and len(result['items']) <= 32
        assert all(row['truncated'] and len(row['file_name']) == 160 and len(row['sources'][0]['name']) == 80 for row in result['items'])
        seen.extend(row['entity_id'] for row in result['items'])
        cursor = result['next_cursor']
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 35


def test_legacy_oversized_version_is_explicitly_truncated_without_rewriting_mapping(index):
    file = ref();insert(index, [file]);confirm(index, file)
    saved = json.loads(index.db.execute('SELECT mapping FROM reviews WHERE file=?', (file['id'],)).fetchone()[0])
    saved['version'] = '中文版本备注'*20
    raw = json.dumps(saved)
    index.db.execute('UPDATE reviews SET mapping=? WHERE file=?', (raw, file['id']))
    row = index.query(scope(), query=dict(view='files'))['items'][0]
    assert row['version_label'] == saved['version'][:80] and row['truncated']
    assert index.db.execute('SELECT mapping FROM reviews WHERE file=?', (file['id'],)).fetchone()[0] == raw


def test_many_retired_sources_do_not_multiply_presence_work_or_detail_memory(index):
    file = ref();insert(index, [file])
    with index.transaction():
        index.db.executemany('INSERT INTO memberships VALUES(?,?,?,0)',
            (('%032x' % number, file['id'], 'old') for number in range(10000)))
    tracemalloc.start()
    began = time.monotonic()
    result = index.query(scope(), query=dict(view='files'), source_names={'a'*32: 'Active source'})
    elapsed = time.monotonic() - began
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    row = result['items'][0]
    assert len(row['sources']) == 3 and row['source_total'] == 10001 and row['truncated']
    assert dict(id='a'*32, name='Active source') in row['sources']
    assert peak < 512 * 1024 and len(wire(row)) <= 15000
    assert row['availability'] == 'observed_present' and row['source_count'] == 1
    assert elapsed < 5  # The prior membership-expanded query took about 58 s here.
    print('CATALOG_RETIRED_SOURCE_BENCHMARK ' + json.dumps(dict(memberships=10001,
        query_seconds=elapsed, python_peak_bytes=peak, displayed_sources=len(row['sources']))))


def test_workbench_explicit_states_share_query_renderer_and_source_filter(catalog):
    params = dict(catalog.params, mode='review', source_id='a'*32)
    params.pop('view')
    catalog.catalog.execute(params, 17, catalog.rpc)
    routes = [dict(parse_qsl(urlsplit(url).query)) for url, _, _ in catalog.rows]
    states = [row for row in routes if row.get('review_state')]
    assert {row['review_state'] for row in states} == {'unmatched', 'ambiguous', 'proposed', 'ignored'}
    assert all(row['mode'] == 'review' and row['source_id'] == 'a'*32 and row['view'] == 'files' for row in states)
    assert not any(action == 'catalog_items' for action, _ in catalog.query_calls)


def test_workbench_selection_reviews_exact_file_and_pagination_keeps_mode(catalog, monkeypatch):
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='history',
        FileHistory=lambda: SimpleNamespace(database=SimpleNamespace(get_key_checked=lambda key: {}))))
    catalog.page.update(items=[card('file')], next_cursor='b'*32)
    catalog.catalog.execute(dict(catalog.params, mode='review', view='files', review_state='ambiguous', source_id='c'*32), 17, catalog.rpc)
    routes = [dict(parse_qsl(urlsplit(url).query)) for url, _, _ in catalog.rows]
    assert routes[0]['action'] == 'personal_catalog_manage' and routes[0]['object_id'] == 'a'*64
    assert routes[0]['source_id'] == 'c'*32 and routes[0]['scope'] == catalog.params['scope']
    assert routes[1]['mode'] == 'review' and routes[1]['review_state'] == 'ambiguous'
    assert not catalog.resolved


@pytest.mark.parametrize('kind', ['work', 'episode'])
def test_private_detail_version_action_preserves_scope_and_filters(catalog, kind):
    descriptor = card(kind)
    catalog.page['items'] = [descriptor]
    catalog.catalog.execute(dict(catalog.params, source_id='b'*32, text='work', sort='recent_added'), 17, catalog.rpc)
    target, item, folder = catalog.rows[0]
    assert folder
    if kind == 'episode':
        assert item.properties['Bobbi.Catalog.Variants'] == target
        files = target
    else:
        files = item.properties['Bobbi.Catalog.Variants']
        assert files != target and dict(parse_qsl(urlsplit(target).query))['view'] == 'seasons'
    values = dict(parse_qsl(urlsplit(files).query))
    assert values['view'] == 'files' and values['parent_entity_id'] == descriptor['entity_id']
    assert values['scope'] == catalog.params['scope'] and values['source_id'] == 'b'*32
    assert values['text'] == 'work' and values['sort'] == 'recent_added'
    import xml.etree.ElementTree as ET
    skin_dir = Path(__file__).resolve().parents[1]/'addons/skin.bobbi.cinema/1080p'
    tree = ET.parse(skin_dir/'DialogVideoInfo.xml')
    includes = ET.parse(skin_dir/'Includes.xml')
    detail_nav = includes.find(".//include[@name='DetailFolderNavigation']/definition")
    detail_clicks = [row.text for row in detail_nav.findall('onclick')]
    close_idx = detail_clicks.index('Dialog.Close(movieinformation,true)')
    nav_indices = [idx for idx, text in enumerate(detail_clicks)
                   if text.startswith('Container.Update(') or text.startswith('ActivateWindow(Videos,')]
    assert nav_indices and all(close_idx < idx for idx in nav_indices)
    action_row = tree.find(".//control[@id='9000']")
    assert action_row is not None and action_row.get('type') == 'grouplist'
    assert action_row.findtext('orientation') == 'horizontal'
    button = action_row.find("control[@id='985']")
    assert button is not None and action_row.findall('control')[0] is button
    assert button.findtext('label') == '$LOCALIZE[31691]'
    assert button.findtext('visible') == '$EXP[DetailHasVersions]'
    navigation = button.find("include[@content='DetailInlineTab']")
    assert navigation.findtext("param[@name='pane']") == 'versions'
    feed = ET.parse(skin_dir/'Includes_Views.xml').find("variable[@name='DetailInlineFeed']")
    assert feed[0].text.startswith('$INFO[ListItem.Property(Bobbi.Catalog.Variants)]')
    native_version = [row for row in tree.findall(".//include[@content='TextPill']")
                      if any(param.attrib.get('name') == 'id' and param.text == '14' for param in row)]
    assert len(native_version) == 1 and 'ListItem.DBID' in ET.tostring(native_version[0], encoding='unicode')
    assert tree.findtext('defaultcontrol') == '981'
    primary = tree.find(".//control[@id='981']")
    assert primary.findtext('onright') == '9000'
    assert 'Control.IsVisible(985)' in primary.find('onright').attrib['condition']
    # Horizontal grouplist 9000 owns shared edges for direct child 985 (CGUIControlGroupList::AddControl):
    # no stale local overrides, Left returns to primary, Down prefers an explicitly opened row.
    assert button.find('onleft') is None and button.find('onup') is None and button.find('ondown') is None
    assert action_row.findtext('onleft') == '981' and action_row.findtext('onup') == 'noop'
    assert [(row.attrib.get('condition'), row.text) for row in action_row.findall('ondown')] == [
        ('$EXP[DetailInlineReady]', '9880'),
        ('$EXP[DetailNativeCast]', '50'),
        ('!$EXP[DetailInlineReady] + !$EXP[DetailNativeCast]', 'noop'),
    ]
    cast_panel = tree.find(".//control[@id='50']")
    assert cast_panel is not None and cast_panel.findtext('onup') == '981'
    actions = primary.findall('onclick')
    navigation = primary.find("include[@content='DetailFolderNavigation']")
    assert navigation.findtext("param[@name='target']") == '$INFO[ListItem.FilenameAndPath]'
    assert 'ListItem.IsFolder' in navigation.findtext("param[@name='condition']")
    assert any(row.text.startswith('RunPlugin(') and '!ListItem.IsFolder' in row.attrib['condition'] for row in actions)
    assert not any('play_movie' in row.text or 'search' in row.text for row in actions)
    assert item.properties['Bobbi.Catalog.ActionLabel'] == ('选择文件版本' if kind == 'episode' else '选择季集')


@pytest.mark.parametrize('changed', ['', 'directory', 'account'])
def test_review_result_refreshes_only_its_original_directory_and_scope(catalog, monkeypatch, changed):
    origin = ['plugin://plugin.video.bobbi/?action=personal_catalog&scope=original']
    monkeypatch.setattr(sys.modules['xbmc'], 'getInfoLabel', lambda _: origin[0], raising=False)
    def review(*args, **kwargs):
        if changed == 'directory':
            origin[0] = 'plugin://other/'
        elif changed == 'account':
            catalog.account['epoch'] += 1
        return dict(complete=True, pending_request_id=None)
    monkeypatch.setattr(catalog_ui, 'review_item', review)
    def rpc(action, body):
        if action == 'catalog_item':
            return dict(file=dict(id='a'*64))
        return catalog.rpc(action, body)
    catalog.catalog.manage(dict(catalog.params, object_id='a'*64), rpc=rpc)
    refreshes = [row for row in catalog.calls if row == ('builtin', 'Container.Refresh')]
    assert len(refreshes) == (0 if changed else 1)


def test_known_replacement_hides_old_file_progress_without_moving_it(catalog, monkeypatch):
    file = ref(1)
    row = dict(version=1, id=file['id'], file_ref=file, position=42, duration=100,
        completion_reason='STOP', updated_at=1, generation=1, session_id='a'*32, sequence=1)
    from importlib.util import spec_from_file_location, module_from_spec
    spec = spec_from_file_location('_version_history', Path(__file__).resolve().parents[1]/'addons/plugin.video.bobbi/lib/db/file_history.py')
    history = module_from_spec(spec);spec.loader.exec_module(history)
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', history)
    catalog.account = scope()
    old = card('file', file['id'], file_size=file['size'], history_key=opaque(file['id'], file['size'], file['fingerprint']))
    new = dict(old, file_size=file['size']+1, history_key=opaque(file['id'], file['size']+1, file['fingerprint']))
    assert catalog.catalog.file_progress([old], catalog.account, {file['id']: row}) == {file['id']: 42}
    assert catalog.catalog.file_progress([new], catalog.account, {file['id']: row}) == {}
    assert row['file_ref'] == file and row['position'] == 42


def test_three_file_versions_render_three_independent_history_observations(catalog, monkeypatch):
    from bobbi_core.file_ref import from_selected
    from importlib.util import spec_from_file_location, module_from_spec
    spec = spec_from_file_location('_three_version_history', ROOT/'addons/plugin.video.bobbi/lib/db/file_history.py')
    history = module_from_spec(spec);spec.loader.exec_module(history)
    files = [from_selected(catalog.account, dict(file_id=str(number), directory=False,
        name='Movie.version%d.mkv' % number, size=1024*(number+1)), 'folder') for number in range(3)]
    positions = (10, 42, 90)
    records = {file['id']: dict(version=1, id=file['id'], file_ref=file, position=position, duration=100,
        completion_reason='STOP', updated_at=1, generation=1, session_id='a'*32, sequence=1)
        for file, position in zip(files, positions)}
    history.FileHistory = lambda: SimpleNamespace(database=SimpleNamespace(get_key_checked=lambda _: records))
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', history)
    catalog.page['items'] = [dict(card('file', file['id']), display_title=file['name'],
        file_name=file['name'], file_size=file['size'], version_label='版本%d' % number,
        sources=[dict(id='a'*32, name='我的收藏')], source_total=1,
        history_key=opaque(file['id'], file['size'], file['fingerprint'])) for number, file in enumerate(files)]
    catalog.catalog.execute(dict(catalog.params, view='files'), 17, catalog.rpc)
    for number, (url, item, folder) in enumerate(catalog.rows):
        assert not folder and item.properties['PercentPlayed'] == str(positions[number])
        assert '版本%d' % number in item.label2 and '我的收藏' in item.label2
        assert '本文件已观看 %d%%' % positions[number] in item.label2
        assert files[number]['id'] in url and item.properties['Bobbi.Catalog.ActionLabel'] == '继续播放本文件'
    assert [row['position'] for row in records.values()] == list(positions) and not catalog.resolved


def test_legacy_navigation_is_a_scope_bound_adapter_without_item_io(catalog):
    catalog_ui._open_catalog(catalog.account, mode='review', source_id='a'*32)
    action, command_text = catalog.calls[-1]
    assert action == 'builtin' and command_text.startswith('ActivateWindow(Videos,"')
    values = dict(parse_qsl(urlsplit(command_text.split('"')[1]).query))
    assert values['action'] == 'personal_catalog' and values['mode'] == 'review'
    assert values['source_id'] == 'a'*32 and values['scope'] == catalog.params['scope']
    assert not hasattr(catalog_ui, '_items') and not catalog.query_calls


def test_source_status_never_turns_cancel_request_or_partial_scan_into_completion():
    description = catalog_ui.source_status(dict(observation=dict(coverage='partial',
        availability='observed_present', recheck_required=True, latest_state='cancel_requested',
        indexed_count=8, counts=dict(scanned=11, discovered=8, pages=2))))
    assert '正在取消' in description and '部分结果' in description and '扫描 11 项 · 发现 8 个文件' in description
    assert '请重新扫描' not in description
    assert '已取消' not in description and '完整扫描' not in description and '挂载已变化' not in description


@pytest.mark.parametrize('state', ['none', 'queued', 'running', 'failed', 'interrupted', 'completed'])
def test_rescan_prompt_is_not_an_instruction_to_restart_an_active_scan(state):
    label = catalog_ui.source_status(dict(observation=dict(latest_state=state, recheck_required=True)))
    assert ('请重新扫描' in label) == (state in ('failed', 'interrupted', 'completed'))
    if state == 'none':
        assert label == '未扫描'


@pytest.mark.parametrize('mounted', [False, True])
@pytest.mark.parametrize('mode', ['directory', 'search', 'rail'])
@pytest.mark.parametrize('review_state', ['unmatched', 'ambiguous', 'proposed', 'ignored'])
def test_unknown_work_has_file_type_and_file_action_without_inventing_movie_or_seasons(catalog, mounted, mode, review_state):
    descriptor = dict(card(), display_title='The.Boondocks.S01E01.mkv', media_kind='unknown', review_state=review_state)
    catalog.page['items'] = [descriptor]
    expected = dict(reference_kind='mounted_path', source_id='b'*32, namespace='c'*64, generation='d'*64)
    params = dict(catalog.params, source_id='b'*32, review_state=review_state,
                  availability='observed_present', text='Boondocks')
    rpc = catalog.rpc
    if mounted:
        params.pop('provider');params.pop('scope')
        params['source'] = expected['source_id']
        def rpc(action, body):
            catalog.query_calls.append((action, body))
            if action == 'catalog_mount_scope':
                return dict(expected)
            if action == 'catalog_mount_query':
                return dict(catalog.page)
            pytest.fail('Unexpected source IO: ' + action)
    if mode == 'search':
        params['text'] = '测试'  # Results use a stable URL, not the one-shot prompt.
    elif mode == 'rail':
        params.pop('view')
        params['mode'] = 'rail'
    cache = SimpleNamespace(get=lambda _: None, set=lambda *args: None)
    catalog.catalog.execute(params, 17, rpc, rail_cache=cache)
    assert len(catalog.rows) == 1
    url, item, folder = catalog.rows[0]
    values = dict(parse_qsl(urlsplit(url).query))
    assert folder and values['view'] == 'files' and values['parent_entity_id'] == descriptor['entity_id']
    assert values['scope'] == catalog.catalog.scope_key(expected if mounted else catalog.account)
    assert values['source_id'] == 'b'*32 and values['review_state'] == review_state
    assert values['availability'] == 'observed_present'
    assert values['text'] == ('测试' if mode == 'search' else 'Boondocks')
    assert item.info['mediatype'] == 'video'
    assert item.properties['Bobbi.Catalog.MediaKind'] == 'unknown'
    assert item.properties['Bobbi.Catalog.ActionLabel'] == '查看原文件'
    assert 'Bobbi.Catalog.Variants' not in item.properties
    assert item.properties['IsPlayable'] == 'false' and not catalog.resolved
    query = next(body['query'] for action, body in catalog.query_calls if action in ('catalog_query', 'catalog_mount_query'))
    assert query['view'] == 'works'


@pytest.mark.parametrize('kind,media_kind,mediatype,label', [
    ('work', 'movie', 'movie', '选择文件版本'), ('work', 'tv', 'tvshow', '选择季集'),
    ('season', 'tv', 'season', '选择分集'), ('episode', 'tv', 'episode', '选择文件版本')])
def test_confirmed_catalog_type_and_action_labels_remain_unchanged(catalog, kind, media_kind, mediatype, label):
    catalog.page['items'] = [dict(card(kind), media_kind=media_kind)]
    catalog.catalog.execute(catalog.params, 17, catalog.rpc)
    item = catalog.rows[0][1]
    assert item.info['mediatype'] == mediatype
    assert item.properties['Bobbi.Catalog.MediaKind'] == media_kind
    assert item.properties['Bobbi.Catalog.ActionLabel'] == label


def test_unknown_type_kicker_is_private_property_driven_and_preserves_public_skin_fallbacks():
    import xml.etree.ElementTree as ET
    tree = ET.parse(ROOT/'addons/skin.bobbi.cinema/1080p/Variables.xml')
    rows = tree.find("variable[@name='DetailKicker']").findall('value')
    assert rows[0].attrib['condition'] == 'String.IsEqual(ListItem.Property(Bobbi.Catalog.MediaKind),unknown)'
    assert rows[0].text == '$LOCALIZE[31796]'
    assert [row.text for row in rows[1:]] == ['$LOCALIZE[31573]', '$LOCALIZE[31572]', '$LOCALIZE[31797]', '$LOCALIZE[31798]']
    assert all('ListItem.DBType' in row.attrib['condition'] for row in rows[1:])


def test_tv_receipt_survives_redraw_and_queries_original_id_only(tv, monkeypatch):
    properties = {}
    window = SimpleNamespace(getProperty=lambda key: properties.get(key, ''), setProperty=properties.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda _: window))
    original = catalog_ui.call
    blocked = [True]
    def call(action, body, timeout):
        if action == 'catalog_receipt' and blocked[0]:
            raise OSError('receipt response unavailable')
        return original(action, body, timeout)
    monkeypatch.setattr(catalog_ui, 'call', call)
    tv.lose_reply = True
    result = catalog_ui.review_entries(tv.dialog, tv.expected, tv.entries[:5])
    request_id = writes(tv)[0]['request_id']
    assert result['pending_request_id'] == request_id and not result['complete']
    assert catalog_ui._pending_receipts(tv.expected) == [dict(request_id=request_id, count=5)]
    assert not catalog_ui._pending_receipts(dict(tv.expected, epoch=2))
    blocked[0] = False
    receipt = catalog_ui.query_receipt(tv.dialog, tv.expected, request_id)
    assert len(receipt['items']) == 5 and all(row['status'] == 'applied' for row in receipt['items'])
    assert len(writes(tv)) == 1 and not catalog_ui._pending_receipts(tv.expected)
    assert [body['request_id'] for action, body in tv.calls if action == 'catalog_receipt'] == [request_id]


def test_overlapping_tv_group_requires_explicit_trusted_source(tv, monkeypatch):
    insert(tv.index, tv.files, source='b'*32)
    original = catalog_ui.call
    def call(action, body, timeout):
        if action == 'catalog_sources':
            return dict(items=[dict(id='a'*32, name='宽目录'), dict(id='b'*32, name='可信子目录')])
        return original(action, body, timeout)
    monkeypatch.setattr(catalog_ui, 'call', call)
    choices = []
    tv.dialog.select = lambda title, labels: (choices.append((title, labels)) or 1)
    anchor = tv.index.item(tv.expected, tv.files[0]['id'])
    result = catalog_ui.review_group(tv.dialog, tv.expected, anchor, dict(media_kind='tv', title='Show', tmdb_id=123, year=2020),
                                     candidate_tools=tv.candidate_tools)
    assert result['complete'] and len(choices) == 1
    calls = [body for action, body in tv.calls if action == 'catalog_group']
    assert 'source_id' not in calls[0]
    assert all(row['source_id'] == 'b'*32 for row in calls[1:])
