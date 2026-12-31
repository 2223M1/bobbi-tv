"""Declaration/orchestration regressions; native dialog behavior needs device QA."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
import xml.etree.ElementTree as ET

import pytest

from test_personal_catalog import catalog, card, plugin

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT/'addons/skin.bobbi.cinema/1080p'


def detail_actions(identifier):
    """Expand the real small action include, preserving button action order."""
    button = ET.parse(SKIN/'DialogVideoInfo.xml').find(".//control[@id='%s']" % identifier)
    definitions = {inc.get('name'): inc for name in ('Includes.xml', 'Includes_Views.xml')
                   for inc in ET.parse(SKIN/name).findall('include[@name]')}
    actions = []
    def expand(parent, args):
        def fill(value):
            for key, arg in args.items():
                value = value.replace('$PARAM[' + key + ']', arg)
            return value
        for node in parent:
            if node.tag == 'onclick':
                actions.append((fill(node.get('condition', 'true')), fill(node.text)))
            elif node.tag == 'include' and node.get('content') in ('DetailFolderNavigation', 'DetailInlineTab'):
                definition = definitions[node.get('content')]
                params = {row.get('name'): row.text or '' for row in definition.findall('param')}
                params.update({row.get('name'): fill(row.text or '') for row in node.findall('param')})
                expand(definition.find('definition'), params)
    expand(button, {})
    return actions


def selected_actions(identifier, *, videos, folder=True, bobbi=True, library=False, active=True,
                     ready=False, loading=False, allowed=True, retry=False):
    values = {'true': True, 'Window.IsVisible(videos)': videos, 'ListItem.IsFolder': folder,
              'String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/)': bobbi,
              'String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi.library/)': library,
              '$EXP[DetailVersions]': active, '$EXP[DetailCast]': active, '$EXP[DetailRelated]': active,
              '$EXP[DetailInlineReady]': ready, 'Container(9880).IsUpdating': loading,
              '$EXP[DetailInlineEmpty]': not ready and not loading,
              'String.IsEmpty(Window(movieinformation).Property(Bobbi.Detail.Retry))': not retry,
              'Integer.IsGreater(Container(9880).NumItems,0)': ready,
              '$EXP[DetailInlineTarget]': allowed, '$EXP[DetailInlineLeaf]': allowed and not folder,
              'Container(9880).ListItem.IsFolder': folder}
    def matches(condition):
        return all(not values[part[1:]] if part.startswith('!') else values[part]
                   for part in condition.split(' + '))
    return [action for condition, action in detail_actions(identifier) if matches(condition)]


@pytest.mark.parametrize('identifier, pane', [('985', 'versions'), ('984', 'cast'), ('988', 'related')])
def test_first_click_expands_inline_loading_cannot_navigate_and_second_click_enters_ready_list(identifier, pane):
    assert selected_actions(identifier, videos=True, active=False) == [
        'ClearProperty(Bobbi.Detail.Retry,movieinformation)',
        f'SetProperty(Bobbi.Detail.Pane,{pane},movieinformation)']
    assert selected_actions(identifier, videos=True, loading=True) == ['noop']
    assert selected_actions(identifier, videos=True, ready=True) == ['SetFocus(9880)']
    assert selected_actions(identifier, videos=True) == ['SetProperty(Bobbi.Detail.Retry,1,movieinformation)']
    assert selected_actions(identifier, videos=True, retry=True) == ['ClearProperty(Bobbi.Detail.Retry,movieinformation)']


def test_inline_selection_captures_native_card_and_drops_untrusted_targets():
    assert selected_actions('9880', videos=False, folder=False) == [
        'SetProperty(Bobbi.Detail.Target,"$INFO[Container(9880).ListItem.FilenameAndPath]",home)',
        'Dialog.Close(movieinformation,true)',
        'RunPlugin("$INFO[Window(Home).Property(Bobbi.Detail.Target)]")',
        'ClearProperty(Bobbi.Detail.Target,home)']
    for folder in (False, True):
        assert selected_actions('9880', videos=False, folder=folder, allowed=False) == ['noop']


@pytest.mark.parametrize('identifier,source', [
    ('981', '$INFO[ListItem.FilenameAndPath]'),
    ('9880', '$INFO[Container(9880).ListItem.FilenameAndPath]')])
@pytest.mark.parametrize('videos', [True, False])
def test_detail_navigation_captures_then_closes_then_navigates_without_replacing_history(identifier, source, videos):
    # Kodi selects conditions before dispatch; it resolves each action's labels
    # later. Deliberately replace ListItem after close to model that boundary.
    actions = selected_actions(identifier, videos=videos)
    assert len(actions) == 4
    assert source in actions[0]
    assert actions[1] == 'Dialog.Close(movieinformation,true)'
    target = 'plugin://plugin.video.bobbi/?action=personal_catalog&scope=original&view=files'
    current, captured, modal, visited = target, '', True, []
    executed = []
    for action in actions:
        action = action.replace(source, current).replace(
            '$INFO[Window(Home).Property(Bobbi.Detail.Target)]', captured)
        executed.append(action)
        if action.startswith('SetProperty('):
            assert modal
            captured = action.split(',"', 1)[1].rsplit('",home)', 1)[0]
        elif action.startswith('Dialog.Close('):
            modal, current = False, 'plugin://other/?scope=changed'
        elif action.startswith(('Container.Update(', 'ActivateWindow(')):
            assert not modal and 'replace' not in action
            visited.append(action)
        elif action == 'ClearProperty(Bobbi.Detail.Target,home)':
            captured = ''
        else:
            pytest.fail('Unexpected navigation action: ' + action)
    assert visited == [('Container.Update("' + target + '")') if videos else
                       ('ActivateWindow(Videos,"' + target + '",return)')]
    assert not captured and executed[-1] == 'ClearProperty(Bobbi.Detail.Target,home)'


def test_detail_nonfolder_play_preserves_native_and_manual_routes():
    paths = ET.parse(SKIN/'Variables.xml').find("variable[@name='BobbiDetailPlayPath']")
    assert [(node.get('condition'), node.text) for node in paths] == [
        ('$EXP[BobbiDetailPlayable]', '$INFO[ListItem.FilenameAndPath]&bobbi_play=1'),
        (None, '$INFO[ListItem.FilenameAndPath]')]
    manual = ET.parse(SKIN/'DialogVideoInfo.xml').find(".//control[@id='987']")
    assert manual.findtext('visible') == '$EXP[BobbiDetailPlayable]'
    assert [n.text for n in manual.findall('onclick')] == [
        'SetProperty(Bobbi.Detail.Target,"$INFO[ListItem.FilenameAndPath]",home)',
        'Dialog.Close(movieinformation,true)',
        'RunPlugin("$INFO[Window(Home).Property(Bobbi.Detail.Target)]")',
        'ClearProperty(Bobbi.Detail.Target,home)']
    assert selected_actions('981', videos=True, folder=False) == [
        'SetProperty(Bobbi.Detail.Target,"$VAR[BobbiDetailPlayPath]",home)',
        'Dialog.Close(movieinformation,true)',
        'RunPlugin("$INFO[Window(Home).Property(Bobbi.Detail.Target)]")',
        'ClearProperty(Bobbi.Detail.Target,home)',
    ]
    assert selected_actions('981', videos=False, folder=True, bobbi=False) == ['SendClick(8)']


def scenario(catalog, monkeypatch, mounted):
    origin = ['plugin://plugin.video.bobbi/?action=personal_catalog&scope=original']
    monkeypatch.setattr(sys.modules['xbmc'], 'getInfoLabel', lambda _: origin[0], raising=False)
    expected = dict(reference_kind='mounted_path', source_id='d'*32, namespace='e'*64)
    params, rpc = dict(catalog.params), catalog.rpc
    if mounted:
        params = dict(catalog.catalog.scope_params(expected), view='works')
        def rpc(action, body):
            catalog.query_calls.append((action, deepcopy(body)))
            if action == 'catalog_mount_scope':
                return dict(expected)
            if action == 'catalog_mount_query':
                return deepcopy(catalog.page)
            pytest.fail('Unexpected source operation: ' + action)
    params['source_id'] = 'a'*32
    return params, rpc, origin, expected


def builtin_target(catalog):
    kind, command = catalog.calls[-1]
    assert kind == 'builtin'
    assert command.startswith('Container.Update("') and command.endswith('")')
    assert ',replace)' not in command
    return dict(parse_qsl(urlsplit(command[len('Container.Update("'):-2]).query))


@pytest.mark.parametrize('mounted', [False, True])
def test_search_is_one_shot_and_back_refresh_use_stable_text_url(catalog, monkeypatch, mounted):
    params, rpc, origin, expected = scenario(catalog, monkeypatch, mounted)
    params.pop('view')
    catalog.catalog.execute(params, 17, rpc)
    target, _, folder = next(row for row in catalog.rows if row[1].label == '搜索资料库')
    search = dict(parse_qsl(urlsplit(target).query))
    assert not folder and search['action'] == 'personal_catalog_manage' and search['mode'] == 'search'
    assert search['source_id'] == 'a'*32 and 'search' not in search
    catalog.rows.clear(); catalog.ended.clear(); catalog.query_calls.clear()
    inputs = []
    sys.modules['xbmcgui'].Dialog = lambda: SimpleNamespace(input=lambda *a, **k: (inputs.append(a) or ' 剧 "集", (1) '))
    catalog.catalog.manage(search, rpc)
    stable = builtin_target(catalog)
    assert stable['text'] == '剧 "集", (1)' and stable['view'] == 'works'
    assert stable['scope'] == params['scope'] and stable['source_id'] == 'a'*32
    assert not {'search', 'mode', 'cursor'} & set(stable)
    assert not catalog.rows and not catalog.ended
    assert not any(action.endswith('_query') for action, _ in catalog.query_calls)
    catalog.page.update(items=[card()], next_cursor='b'*32)
    for _ in range(2):  # A Back / Refresh opens the same URL without another prompt.
        catalog.rows.clear()
        catalog.catalog.execute(stable, 17, rpc)
        child = dict(parse_qsl(urlsplit(catalog.rows[0][0]).query))
        next_page = dict(parse_qsl(urlsplit(catalog.rows[-1][0]).query))
        assert child['text'] == next_page['text'] == stable['text']
        assert child['scope'] == next_page['scope'] == stable['scope']
    assert len(inputs) == 1


@pytest.mark.parametrize('mounted', [False, True])
@pytest.mark.parametrize('change', ['cancel', 'directory', 'authority'])
def test_search_cancellation_or_context_change_never_navigates(catalog, monkeypatch, mounted, change):
    params, rpc, origin, expected = scenario(catalog, monkeypatch, mounted)
    def enter(*args, **kwargs):
        if change == 'directory':
            origin[0] = 'plugin://other/'
        elif change == 'authority':
            if mounted:
                expected['namespace'] = 'f'*64
            else:
                catalog.account['epoch'] += 1
        return '' if change == 'cancel' else 'work'
    sys.modules['xbmcgui'].Dialog = lambda: SimpleNamespace(input=enter, ok=lambda *a: catalog.notices.append(a))
    catalog.catalog.manage(dict(params, mode='search'), rpc)
    assert not catalog.calls and not catalog.rows and not catalog.ended
    assert not any(action.endswith('_query') for action, _ in catalog.query_calls)


@pytest.mark.parametrize('mounted', [False, True])
def test_search_rechecks_original_directory_after_slow_authority_check(catalog, monkeypatch, mounted):
    params, rpc, origin, _ = scenario(catalog, monkeypatch, mounted)
    checks = []
    def slow(action, body):
        result = rpc(action, body)
        if action in ('pan_status', 'catalog_mount_scope'):
            checks.append(action)
            if len(checks) == 2:
                origin[0] = 'plugin://other/'
        return result
    catalog.catalog.manage(dict(params, mode='search'), slow)
    assert len(checks) == 2 and not catalog.calls and not catalog.rows


@pytest.mark.parametrize('handle', [17, -1])
def test_legacy_search_url_redirects_without_rendering_a_search_directory(catalog, monkeypatch, handle):
    params, rpc, _, _ = scenario(catalog, monkeypatch, False)
    catalog.catalog.execute(dict(params, search='true', cursor='stale'), handle, rpc)
    stable = builtin_target(catalog)
    assert stable['text'] == '测试' and 'search' not in stable and 'cursor' not in stable
    assert not catalog.rows and not any(action == 'catalog_query' for action, _ in catalog.query_calls)
    assert catalog.ended == ([((17,), dict(succeeded=False, cacheToDisc=False))] if handle >= 0 else [])


@pytest.mark.parametrize('mounted', [False, True])
def test_empty_old_group_has_only_explicit_same_scope_recovery(catalog, monkeypatch, mounted):
    params, rpc, _, _ = scenario(catalog, monkeypatch, mounted)
    catalog.catalog.execute(dict(params, view='files', parent_entity_id='b'*64,
        text='old work', review_state='unmatched', media_kind='unknown'), 17, rpc)
    assert [row[1].label for row in catalog.rows] == ['返回当前来源作品', '继续整理当前来源']
    targets = [dict(parse_qsl(urlsplit(url).query)) for url, _, _ in catalog.rows]
    for row in targets:
        assert row['scope'] == params['scope'] and row['source_id'] == 'a'*32
        assert not {'parent_entity_id', 'text', 'review_state', 'media_kind'} & set(row)
        if mounted:
            assert row['source'] == params['source'] and row['namespace'] == params['namespace']
        else:
            assert row['provider'] == params['provider']
    assert targets[0]['view'] == 'works' and targets[1]['mode'] == 'review'
    assert all(folder for _, _, folder in catalog.rows) and not catalog.calls
