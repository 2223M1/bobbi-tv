"""Stage 4A regression suite: Home Emby rails, slot visibility/order, OSD next capsule, and phone job capsule."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
for rel in ('addons/script.module.bobbi.core/lib', 'addons/script.module.bobbi.platform/lib'):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

SPEC_MOD = importlib.util.spec_from_file_location('home_rails_gen_s4', ROOT / 'tools/generate_home_rails.py')
generator = importlib.util.module_from_spec(SPEC_MOD)
SPEC_MOD.loader.exec_module(generator)


def _eval_kodi_bool(expr: str, expressions: dict[str, str], state: dict) -> bool:
    """Deterministic evaluator for the boolean expression subset emitted by generate_home_rails.py."""
    s = expr.strip()

    def split_top(text: str, sep: str) -> list[str]:
        parts, depth, cur = [], 0, []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch in '([':
                depth += 1
            elif ch in ')]':
                depth -= 1
            if depth == 0 and text.startswith(sep, i):
                parts.append(''.join(cur).strip())
                cur = []
                i += len(sep)
                continue
            cur.append(ch)
            i += 1
        parts.append(''.join(cur).strip())
        return parts

    or_parts = split_top(s, ' | ')
    if len(or_parts) > 1:
        return any(_eval_kodi_bool(part, expressions, state) for part in or_parts)

    and_parts = split_top(s, ' + ')
    if len(and_parts) > 1:
        return all(_eval_kodi_bool(part, expressions, state) for part in and_parts)

    if s.startswith('!'):
        return not _eval_kodi_bool(s[1:], expressions, state)
    if s.startswith('[') and s.endswith(']'):
        return _eval_kodi_bool(s[1:-1], expressions, state)
    if s == 'true':
        return True
    if s == 'false':
        return False
    if s == 'String.IsEmpty(Window(Home).Property(BobbiRail))':
        return not state.get('remembered')
    m = re.fullmatch(r'String\.Is(Equal|Empty)\(Container\((\d+)\)\.ListItem\.(?:Property|Art)\(([\w.]+)\)(?:,(\w+))?\)', s)
    if m:
        field = state.get('cards', {}).get(int(m[2]), {}).get(m[3], '')
        return field == m[4] if m[1] == 'Equal' else not field
    m = re.fullmatch(r'Integer\.IsEqual\(Container\((\d+)\)\.NumItems,1\)', s)
    if m:
        return state.get('counts', {}).get(int(m[1]), 0) == 1
    if s == 'String.IsEmpty(Window(Home).Property(Bobbi.Home.Ready))':
        return state.get('starting', False)
    if s == 'String.IsEqual(Window(Home).Property(Bobbi.Home.Ready),true)':
        return not (state.get('starting') or state.get('local_only'))

    m = re.fullmatch(r'\$EXP\[(\w+)\]', s)
    if m:
        return _eval_kodi_bool(expressions[m.group(1)], expressions, state)

    m = re.fullmatch(r'Skin\.HasSetting\((\w+)\)', s)
    if m:
        return bool(state.get('bools', {}).get(m.group(1), False))

    m = re.fullmatch(r'String\.IsEqual\(Skin\.String\((\w+)\),([\w_]+)\)', s)
    if m:
        return state.get('strings', {}).get(m.group(1), '') == m.group(2)

    m = re.fullmatch(r'String\.IsEmpty\(Skin\.String\((\w+)\)\)', s)
    if m:
        return not bool(state.get('strings', {}).get(m.group(1), ''))

    m = re.fullmatch(r'String\.IsEqual\(Window\(Home\)\.Property\(BobbiRail\),(\d+)\)', s)
    if m:
        return str(state.get('remembered', '')) == m.group(1)

    m = re.fullmatch(r'String\.IsEqual\(Control\.GetLabel\(9791\),(\d+)\)', s)
    if m:
        return str(state.get('current_9791', '')) == m.group(1)

    m = re.fullmatch(r'Integer\.IsGreater\(Container\((\d+)\)\.NumItems,0\)', s)
    if m:
        return int(state.get('counts', {}).get(int(m.group(1)), 0)) > 0

    m = re.fullmatch(r'Container\((\d+)\)\.IsUpdating', s)
    if m:
        return bool(state.get('updating', {}).get(int(m.group(1)), False))

    m = re.fullmatch(r'Control\.HasFocus\((\d+)\)', s)
    if m:
        return int(state.get('focused', -1)) == int(m.group(1))

    m = re.fullmatch(r'Integer\.Is(Greater|Less)\(Control\.GetLabel\((9793|9796)\),(\d+)\)', s)
    if m:
        pos = int(state[m[2]])
        return pos > int(m[3]) if m[1] == 'Greater' else pos < int(m[3])

    m = re.fullmatch(r'Integer.IsEqual\(Control.GetLabel\((99\d+)\),(\d+)\)', s)
    if m:
        return state['rank'].get(m[1]) == m[2]
    raise AssertionError(f'Unhandled Kodi boolean atom: {s}')


def _eval_var(tree: ET.Element, name: str, expressions: dict[str, str], state: dict) -> str:
    if name in ('HomeContentFocus', 'HomeRailUp', 'HomeRailDown', 'HomeNextRail'):
        ranks = tree if name != 'HomeNextRail' else ET.parse(ROOT / generator.OUTPUT).getroot()
        state['rank'] = {str(int(v.get('name').split('_')[-1]) + 100): _eval_var(ranks, v.get('name'), expressions, state)
                         for v in ranks.findall('variable') if v.get('name').startswith('BobbiRailRank_')}
    if name == 'HomeNextRail' and tree.find("variable[@name='HomeDisplayPosition']") is not None:
        state['9793'] = _eval_var(tree, 'HomeDisplayPosition', expressions, state)
    if name in ('HomeRailUp', 'HomeRailDown') and tree.find("variable[@name='HomeFocusedPosition']") is not None:
        state['9796'] = _eval_var(tree, 'HomeFocusedPosition', expressions, state)
    var = tree.find(f"variable[@name='{name}']")
    assert var is not None, name
    for val in var.findall('value'):
        cond = val.get('condition')
        if cond is None or _eval_kodi_bool(cond, expressions, state):
            ref = re.fullmatch(r'\$INFO\[Control.GetLabel\((99\d+)\)\]', val.text or '')
            return state['rank'][ref[1]] if ref else val.text or ''
    return ''


def test_home_rails_spec_aligns_with_glass_settings_and_compiles_emby_routes():
    from bobbi_platform import glass_settings as gs
    from bobbi_platform import home_rails_meta as meta

    loaded = generator.load_spec(ROOT / generator.SPEC)
    assert loaded['slot_preferences'] is True
    pairs = tuple((r['key'], r['title']) for r in loaded['rails'])
    assert pairs == meta.HOME_RAILS == gs.HOME_RAILS
    assert gs.HOME_RAIL_SPECS is meta.HOME_RAIL_SPECS
    assert gs.HOME_RAIL_CONTROL_IDS == {r['key']: r['control_id'] for r in loaded['rails']}
    # Confirm glass_settings.py has no second handwritten rail declaration
    gs_text = (ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform/glass_settings.py').read_text(encoding='utf-8')
    assert "('continue_watching'" not in gs_text and "('emby_resume'" not in gs_text
    by_key = {r['key']: r for r in loaded['rails']}
    assert 'emby_resume' not in by_key
    assert by_key['continue_watching']['control_id'] == 9810
    assert meta.HOME_PIN_SLOTS == {'pinned_1': 'BobbiPinned1', 'pinned_2': 'BobbiPinned2'}
    assert by_key['emby_recent']['control_id'] == 9825
    assert by_key['emby_recent']['layout'] == 'poster'
    assert generator.route_path(by_key['emby_recent']) == 'plugin://plugin.video.bobbi/?action=emby_rail&section=recent'


def test_slot_reordering_hiding_corrupt_fallback_and_all_hidden_recovery():
    raw, hero = generator.outputs(ROOT)
    rails_tree = ET.fromstring(raw)
    hero_tree = ET.fromstring(hero)
    expressions = {
        e.get('name'): (e.text or '')
        for tree in (rails_tree, hero_tree)
        for e in tree.findall('expression')
    }

    # Populate 4 rails: continue_watching (9810), emby_recent (9825), popular_tv (9830), personal_library (9820)
    base_counts = {9810: 3, 9825: 2, 9830: 10, 9820: 4}

    # 1. Default slot order: 9810 -> 9825 -> 9830 -> 9820
    st = {'counts': base_counts, 'bools': {}, 'strings': {}}
    assert _eval_var(rails_tree, 'HomeContentFocus', expressions, st) == '9810'
    st['current_9791'] = '9810'
    st['focused'] = 9810
    assert _eval_var(hero_tree, 'HomeNextRail', expressions, st) == '9825'
    assert _eval_var(rails_tree, 'HomeRailDown', expressions, st) == '9825'
    assert _eval_var(rails_tree, 'HomeRailUp', expressions, st) == '9681'

    # 2. Custom slot order: swap Slot 1 = personal_library (9820), Slot 2 = emby_recent (9825), Slot 8 = continue_watching (9810)
    custom_strings = {
        'BobbiRailSlot1': 'personal_library',
        'BobbiRailSlot2': 'emby_recent',
        'BobbiRailSlot3': 'retired',
        'BobbiRailSlot4': 'popular_tv',
        'BobbiRailSlot5': 'popular_movies',
        'BobbiRailSlot6': 'current_anime',
        'BobbiRailSlot7': 'anime_movies',
        'BobbiRailSlot8': 'continue_watching',
    }
    st2 = {'counts': base_counts, 'bools': {}, 'strings': custom_strings}
    assert _eval_var(rails_tree, 'HomeContentFocus', expressions, st2) == '9820'
    st2['current_9791'] = '9820'
    st2['focused'] = 9820
    assert _eval_var(hero_tree, 'HomeNextRail', expressions, st2) == '9825'
    assert _eval_var(rails_tree, 'HomeRailDown', expressions, st2) == '9825'
    st2['focused'] = 9825
    assert _eval_var(rails_tree, 'HomeRailUp', expressions, st2) == '9820'
    assert _eval_var(rails_tree, 'HomeRailDown', expressions, st2) == '9830'
    st2['focused'] = 9830
    assert _eval_var(rails_tree, 'HomeRailDown', expressions, st2) == '9810'
    st2['focused'] = 9810
    assert _eval_var(rails_tree, 'HomeRailUp', expressions, st2) == '9830'

    # 3. Hide emby_recent (9825): navigation from 9820 skips 9825 directly to 9830!
    st2['bools'] = {'BobbiHideRail_emby_recent': True}
    st2['focused'] = 9820
    st2['current_9791'] = '9820'
    assert _eval_var(rails_tree, 'HomeRailDown', expressions, st2) == '9830'
    assert _eval_var(hero_tree, 'HomeNextRail', expressions, st2) == '9830'

    # 4. Corrupt/unknown slot value safely falls back to default rail
    st_corrupt = {'counts': base_counts, 'bools': {}, 'strings': {'BobbiRailSlot1': 'retired_nonexistent_rail'}}
    assert _eval_var(rails_tree, 'HomeContentFocus', expressions, st_corrupt) == '9810'

    # 5. Hide ALL rails -> BobbiHomeHasItems=False, BobbiHomeUpdating=False, BobbiHomeAnyRailHidden=True, focus -> 9870, button 9871 present in Home.xml
    all_hidden = {f'BobbiHideRail_{r["key"]}': True for r in generator.load_spec(ROOT / generator.SPEC)['rails']}
    all_hidden['BobbiHideRail_emby_resume'] = True
    st_all_hidden = {'counts': base_counts, 'updating': {9810: True}, 'bools': all_hidden, 'strings': {}}
    assert _eval_kodi_bool('$EXP[BobbiHomeHasItems]', expressions, st_all_hidden) is False
    assert _eval_kodi_bool('$EXP[BobbiHomeUpdating]', expressions, st_all_hidden) is False
    assert _eval_kodi_bool('$EXP[BobbiHomeAnyRailHidden]', expressions, st_all_hidden) is True
    assert _eval_var(rails_tree, 'HomeContentFocus', expressions, st_all_hidden) == '9870'

    home_xml = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/Home.xml').getroot()
    reset_btn = home_xml.find(".//control[@id='9871']")
    assert reset_btn is not None
    assert reset_btn.findtext('label') == '$LOCALIZE[31564]'
    assert reset_btn.findtext('onclick') == 'RunScript(script.bobbi.setup,home_rails_reset)'


def test_first_home_previews_real_cards_without_reordering_or_remembering_an_empty_library():
    spec = generator.load_spec(ROOT / generator.SPEC)
    tree = ET.fromstring(generator.render(spec, ET.parse(ROOT / generator.SKIN / 'Includes_Titles.xml').getroot()))
    expressions = {e.get('name'): e.text for e in tree.findall('expression')}
    welcome = {'Bobbi.Resume.Action': 'library'}
    tv = {'Bobbi.Rail.State': 'ready', 'Bobbi.CardKey': 'tmdb:tv:1'}
    movie = {'Bobbi.Rail.State': 'ready', 'Bobbi.CardKey': 'tmdb:movie:2'}
    recent = {'Bobbi.Emby.SourceId': 'server'}
    cards = {9810: welcome, 9825: recent, 9830: tv, 9840: movie}

    def initial(items, **state):
        state.setdefault('counts', {cid: 1 for cid in items})
        return _eval_var(tree, 'HomeContentFocus', expressions, dict(state, cards=items))

    assert initial(cards) == '9830'
    assert initial({**cards, 9825: dict(recent, poster='art.jpg')}) == '9825'
    assert initial(cards, bools={'BobbiHideRail_popular_tv': True}) == '9840'
    assert initial(cards, updating={9830: True}) == '9840'
    assert initial({9810: welcome, 9825: recent}) == '9810'
    assert initial({9810: welcome, 9830: {'Bobbi.Rail.State': 'ready'}}) == '9810'
    for state in ('empty', 'loading', 'auth_required', 'stale', 'error'):
        assert initial({9810: welcome, 9830: {**tv, 'Bobbi.Rail.State': state}}) == '9810'
    assert initial(cards, remembered=9810) == '9810'
    assert initial(cards, remembered=9840) == '9840'
    assert initial(cards, remembered=9860) == '9810'
    assert initial(cards, strings={'BobbiRailSlot2': 'popular_movies'}) == '9840'
    assert initial(cards, strings={'BobbiRailSlot1': 'continue_watching', 'BobbiRailSlot2': 'popular_movies'}) == '9810'
    assert initial(cards, strings={'BobbiRailSlot1': 'popular_movies'}) == '9840'
    assert initial(cards, counts={9810: 2, 9830: 20}) == '9810'
    assert initial(cards, updating={9810: True}) == '9810'
    for action in ('add', 'retry', ''):
        assert initial({**cards, 9810: {'Bobbi.Resume.Action': action}}) == '9810'
    # The preview is not a new rank. Up still reaches both earlier rows.
    for name, focused, expected in [('HomeRailUp', 9830, '9825'), ('HomeRailUp', 9825, '9810'),
                                    ('HomeRailDown', 9810, '9825'), ('HomeRailDown', 9830, '9840')]:
        state = dict(counts={cid: 1 for cid in cards}, focused=focused, cards=cards)
        assert _eval_var(tree, name, expressions, state) == expected


def test_glass_settings_home_rail_manager_persists_only_skin_settings():
    from bobbi_platform import glass_settings as gs

    bools: dict[str, bool] = {}
    strings: dict[str, str] = {}

    def set_bool(k, on):
        if on:
            bools[k] = True
        else:
            bools.pop(k, None)

    def set_string(k, v):
        strings[k] = v

    def reset_setting(k):
        bools.pop(k, None)
        strings.pop(k, None)

    # Sequence: pick index 1 (emby_recent) -> move up (index 1) -> pick index 1 (continue_watching) -> hide (index 0) -> save & exit (len + 1 = 10)
    choices = iter([1, 1, 1, 0, 10])
    dialog = SimpleNamespace(select=lambda _title, _rows: next(choices))
    changed = gs.manage_home_rails(
        dialog,
        lambda k: bools.get(k, False),
        lambda k: strings.get(k, ''),
        set_bool,
        set_string,
        reset_setting,
    )
    assert changed is True
    assert strings['BobbiRailSlot1'] == 'emby_recent'
    assert strings['BobbiRailSlot2'] == 'continue_watching'
    assert bools == {'BobbiHideRail_continue_watching': True, 'BobbiHideRail_emby_resume': True}

    # Reset restores clean empty defaults
    gs.apply_home_rail_prefs(list(gs.HOME_RAIL_KEYS), set(), set_bool, set_string, reset_setting)
    assert bools == {} and strings == {}


def test_emby_home_rail_zero_network_when_unconfigured_and_multi_account_isolated(tmp_path, monkeypatch):
    from bobbi_platform import emby_dynamic, paths
    from bobbi_platform.libraries import Registry, Source

    monkeypatch.setattr(paths, 'profile_root', lambda addon_id='script.module.bobbi.platform': tmp_path)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _p: str(tmp_path)))

    class FakeItem:
        def __init__(self, label='', *, offscreen=False):
            assert offscreen
            self.label = label
            self.label2 = ''
            self.props = {}
            self.info = {}
            self.art = {}

        def setLabel2(self, v):
            self.label2 = v

        def setProperty(self, k, v):
            self.props[k] = v

        def setInfo(self, _kind, info):
            self.info = dict(info)

        def setContentLookup(self, _v):
            pass

        def setArt(self, art):
            self.art = dict(art)

    added, ended = [], []
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False),
        getInfoLabel=lambda _k: 'Master user',
    ))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=FakeItem))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setContent=lambda *a: None,
        addDirectoryItems=lambda h, rows, n: added.append((h, rows, n)),
        endOfDirectory=lambda h, **kw: ended.append((h, kw)),
    ))

    network_calls = []

    class ForbiddenClient:
        def __init__(self, *_a, **_kw):
            network_calls.append('constructed')

    monkeypatch.setattr('bobbi_platform.server_emby.Client', ForbiddenClient)

    # Case 1: No libraries.sqlite3 -> 0 network calls, empty directory
    emby_dynamic.execute_home_rail(11, {'action': 'emby_rail', 'section': 'resume'})
    assert network_calls == []
    assert added[-1] == (11, [], 0)
    assert ended[-1][1]['succeeded'] is True

    # Case 2: libraries.sqlite3 exists with WebDAV only (no Emby) -> 0 network calls
    reg = Registry(tmp_path / 'libraries.sqlite3')
    reg.close()
    emby_dynamic.execute_home_rail(12, {'action': 'emby_rail', 'section': 'recent'})
    assert network_calls == []
    assert added[-1] == (12, [], 0)

    # Case 3: Two Emby accounts with identical ItemId '9001' -> isolated routes & server resume authority
    reg = Registry(tmp_path / 'libraries.sqlite3')
    id_a, id_b = 'a' * 32, 'b' * 32
    reg.save(Source(
        id=id_a,
        name='客厅 Emby',
        kind='media_server',
        location='https://emby-a.example.test:8920',
        username='',
        password='tok-a',
        metadata={'schema': 1, 'provider': 'emby', 'server_id': 'srvA01', 'user_id': 'usrA01'},
    ), activate_emby=reg.emby_binding()[1])
    reg.save(Source(
        id=id_b,
        name='书房 Emby',
        kind='media_server',
        location='https://emby-b.example.test:8920',
        username='',
        password='tok-b',
        metadata={'schema': 1, 'provider': 'emby', 'server_id': 'srvB02', 'user_id': 'usrB02'},
    ), activate_emby=reg.emby_binding()[1])
    reg.close()

    class MockSession:
        def budget(self, _sec):
            from contextlib import nullcontext
            return nullcontext()

    class MockClient:
        def __init__(self, _prov, saved):
            self.saved = saved
            self.session = MockSession()

        def _identity(self, **_kw):
            network_calls.append(self.saved['server_id'])

        def page_rows(self, query, page, size, display=True):
            assert query == 'view:resume'
            pos = 900 * 10_000_000 if self.saved['server_id'] == 'srvA01' else 1800 * 10_000_000
            return ([{
                'Id': '9001',
                'Name': 'Severance S01E01',
                'MediaSources': [{'Id': 'main-cut'}],
                'Type': 'Episode',
                'SeriesName': 'Severance',
                'ParentIndexNumber': 1,
                'IndexNumber': 1,
                'RunTimeTicks': 3600 * 10_000_000,
                'UserData': {'PlaybackPositionTicks': pos, 'Played': False, 'IsFavorite': True},
            }], 1)

    monkeypatch.setattr('bobbi_platform.server_emby.Client', MockClient)
    emby_dynamic.execute_home_rail(13, {'action': 'emby_rail', 'section': 'resume'})
    assert network_calls == ['srvB02', 'srvA01']
    _, rows, count = added[-1]
    assert count == 2
    url_b, item_b, folder_b = rows[0]
    url_a, item_a, folder_a = rows[1]
    assert not folder_a and not folder_b
    assert f'source={id_a}' in url_a and 'resume_mode=resume' in url_a
    assert f'source={id_b}' in url_b and 'resume_mode=resume' in url_b
    assert item_a.props['PercentPlayed'] == '25'
    assert item_b.props['PercentPlayed'] == '50'
    assert item_a.props['Bobbi.Emby.Authority'] == 'emby_server'
    assert '客厅 Emby' in item_a.label2 and '书房 Emby' in item_b.label2

    # A may be removed while the active source B is being read. The saved
    # snapshot of A must not appear in the published directory.
    previous_page = MockClient.page_rows
    def delayed_page(self, *args, **kwargs):
        if self.saved['server_id'] == 'srvB02':
            writable = Registry(tmp_path / 'libraries.sqlite3')
            try: writable.remove(id_a)
            finally: writable.close()
        return previous_page(self,*args,**kwargs)
    monkeypatch.setattr(MockClient,'page_rows',delayed_page)
    emby_dynamic.execute_home_rail(14, {'section':'resume'})
    assert added[-1][2] == 1 and added[-1][1][0][1].props['Bobbi.Emby.SourceId'] == id_b


@pytest.mark.parametrize('section', ['resume', 'recent'])
@pytest.mark.parametrize('limits', [(4, 4, 4, 4, 4), (4, 4, 3, 3, 3, 3)])
def test_emby_home_shows_active_first_without_reordering_registry_or_reusing_routes(tmp_path, monkeypatch, section, limits):
    from contextlib import nullcontext
    from urllib.parse import parse_qs, urlsplit
    from bobbi_platform import emby_dynamic, paths
    from bobbi_platform.libraries import Registry, Source

    monkeypatch.setattr(paths, 'profile_root', lambda *a: tmp_path)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(tmp_path)))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False), getInfoLabel=lambda _: 'Master user'))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=lambda **_: SimpleNamespace(
        setLabel2=lambda _: None, setProperty=lambda *_: None, setInfo=lambda *_: None,
        setContentLookup=lambda _: None, setArt=lambda _: None)))
    rows, ended, requested = [], [], []
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setContent=lambda *a: None, addDirectoryItems=lambda _h, items, _n: rows.extend(items),
        endOfDirectory=lambda _h, **kw: ended.append(kw)))

    store = Registry(tmp_path / 'libraries.sqlite3')
    ids = [letter * 32 for letter in 'abcdef'[:len(limits)]]
    try:
        for i, source_id in enumerate(ids):
            store.save(Source(source_id, f'Source {i}', 'media_server', 'https://emby.example.test',
                password=f'token-{i}', metadata={'schema': 1, 'provider': 'emby', 'server_id': 'server',
                    'user_id': f'user{i}'}), activate_emby=store.emby_binding()[1])
        assert store.emby_binding()[0].id == ids[-1]

        def activate(i):
            store.save(store.get(ids[i]), activate_emby=store.emby_binding()[1])

        switch_during_read = [False]

        class MockClient:
            def __init__(self, _, saved):
                self.index = int(saved['user_id'][-1])
                assert saved['token'] == f'token-{self.index}'
                self.session = SimpleNamespace(budget=lambda _: nullcontext())

            def _identity(self, **_kw):
                requested.append(self.index)

            def page_rows(self, query, page, size, **_kw):
                assert (query, page, size) == ('view:' + section, 1, 4)
                if switch_during_read[0]:
                    switch_during_read[0] = False
                    activate(4)
                return ([dict(Id=f'item{i}', Name=f'Item {i}', Type='Movie', MediaSources=[{'Id': 'cut'}],
                    UserData={'PlaybackPositionTicks': (self.index + 1) * 10_000_000}) for i in range(size)], size)

        monkeypatch.setattr('bobbi_platform.server_emby.Client', MockClient)

        def read():
            rows.clear(); ended.clear(); requested.clear()
            emby_dynamic.execute_home_rail(11, {'section': section})
            return [parse_qs(urlsplit(target).query) for target, _, _ in rows]

        def verify(active):
            cards = read()
            order = [active] + [i for i in range(len(ids)) if i != active]
            assert requested == order and len(cards) == 20
            assert [c['source'][0] for c in cards] == [
                ids[i] for i, limit in zip(order, limits) for _ in range(limit)]
            assert [c['id'][0] for c in cards] == [f'item{n}' for limit in limits for n in range(limit)]
            assert ended == [dict(succeeded=True, cacheToDisc=False)]
            return cards

        cards = verify(len(ids) - 1)

        first_old_generation = cards[4]['revision'][0]  # The first card of account A.
        activate(0)
        cards = verify(0)
        assert cards[0]['revision'][0] != first_old_generation

        switch_during_read[0] = True
        assert read() == []
        assert ended == [dict(succeeded=False, cacheToDisc=False)]
        verify(4)
        assert [source.id for source in store.sources()] == ids
    finally:
        store.close()


def test_switch_emby_account_invalidates_both_cached_home_rails_even_at_same_server_revision(tmp_path, monkeypatch):
    from bobbi_platform.host import Host
    from bobbi_platform.libraries import Registry, Source

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getCondVisibility=lambda _: True, getInfoLabel=lambda _: ''))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(getCurrentWindowId=lambda: 10000))
    spec = importlib.util.spec_from_file_location('home_rail_widget_refresh',
        ROOT / 'addons/plugin.video.bobbi/lib/services/widget_refresh.py')
    refresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(refresh)
    tick = [10.0]
    monkeypatch.setattr(refresh, 'monotonic', lambda: tick[0])
    host = Host(tmp_path)
    monkeypatch.setattr(host, 'emby_widget_revision', lambda *_: 0)
    service = refresh.WidgetRefreshService(host=host)
    store = Registry(tmp_path / 'libraries.sqlite3')
    try:
        for i in 'ab':
            store.save(Source(i * 32, i, 'media_server', 'https://emby.example.test', password='tok-' + i,
                metadata={'schema': 1, 'provider': 'emby', 'server_id': 'server', 'user_id': 'user-' + i}),
                activate_emby=store.emby_binding()[1])
        service.refresh_emby_realtime()
        old = service.mailbox.get_nowait()
        # B -> A -> B: the provider revision and final account ID remain unchanged.
        # Any in-flight result during A must still be invalidated when B returns.
        for i in 'ab':
            store.save(store.get(i * 32), activate_emby=store.emby_binding()[1])
        tick[0] += 6
        service.refresh_emby_realtime()
        assert not service.mailbox.empty()
        new = service.mailbox.get_nowait()
        assert all(new[key] != old[key] for key in ('emby_resume', 'emby_recent'))
    finally:
        store.close()
        host.close()


def test_osd_next_episode_capsule_and_emby_summary_projection():
    from bobbi_core.next_episode_summary import checked, label, project

    cur = {
        'mode': 'tv',
        '_emby_season_ref': '0123456789abcdef',
        'tv_data': {'season': 1, 'episode': 1},
        'selection_policy': 'exact',
        'url': 'https://emby-secret.example/Videos/1/stream?api_key=SECRET',
    }
    nxt = {
        'mode': 'tv',
        '_emby_season_ref': '0123456789abcdef',
        'tv_data': {'season': 1, 'episode': 2},
        'selection_policy': 'exact',
        'prepared_version_key': 'b' * 64,
        '_next_cloud_verified': True,
    }
    from bobbi_core.episode_handoff import EpisodeProof
    assert checked(project(cur, nxt))['state'] != 'ready'
    proj = checked(project(cur, nxt, proof=EpisodeProof('115', cloud='verified')))
    assert proj['state'] == 'ready'
    assert proj['current_media_ref'] == 'emby:season:0123456789abcdef:s1:e1'
    assert proj['next_media_ref'] == 'emby:season:0123456789abcdef:s1:e2'
    assert 'SECRET' not in str(proj) and 'emby-secret' not in str(proj)
    assert '下一集已就绪' in label(proj) and 'S01E02' in label(proj)

    osd_xml = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/VideoOSD.xml').getroot()
    capsule = osd_xml.find(".//control[@id='9650']")
    assert capsule is not None
    assert capsule.findall('.//onclick') == []
    assert '$INFO[Window(Home).Property(Bobbi.Next.Label)]' in ET.tostring(capsule, encoding='unicode')

    # Check pure DOM invariant on manage.html and manage.js
    forbidden = 'inner' + 'HTML'
    for web_name in ('manage.html', 'manage.js'):
        content = (ROOT / 'addons/plugin.video.bobbi/resources/web' / web_name).read_text(encoding='utf-8')
        assert forbidden not in content, web_name
    assert 'id="jobCapsule"' not in (ROOT / 'addons/plugin.video.bobbi/resources/web/manage.html').read_text(encoding='utf-8')


@pytest.mark.parametrize('written', range(10))
@pytest.mark.parametrize('counts', [{9810: 1}, {9810: 2, 9825: 1, 9830: 1, 9820: 4}])
def test_partial_slot_writes_match_editor_at_every_interruption(written, counts):
    from bobbi_platform import home_preferences as prefs
    from bobbi_platform.home_rails_meta import HOME_RAIL_CONTROL_IDS as ids
    rails, hero = map(ET.fromstring, generator.outputs(ROOT))
    expressions = {e.get('name'): e.text for tree in (rails, hero) for e in tree.findall('expression')}
    raw = ['emby_resume', 'emby_resume', 'unknown', '', 'personal_library',
           'popular_tv', 'continue_watching', 'current_anime', 'emby_recent'][:written]
    state = dict(counts=counts, strings={f'BobbiRailSlot{i}': v for i, v in enumerate(raw, 1)})
    expected = [ids[key] for key in prefs.normalize_rail_order(raw) if counts.get(ids[key])]
    assert _eval_var(rails, 'HomeContentFocus', expressions, state) == str(expected[0])
    for i, cid in enumerate(expected):
        state.update(focused=cid, current_9791=cid)
        prev = expected[i - 1] if i else 9681
        following = expected[i + 1] if i + 1 < len(expected) else ''
        assert _eval_var(rails, 'HomeRailUp', expressions, state) == str(prev)
        assert _eval_var(rails, 'HomeRailDown', expressions, state) == str(following or cid)
        assert _eval_var(hero, 'HomeNextRail', expressions, state) == str(following)


def test_hidden_rail_has_no_provider_but_enabling_restores_the_exact_route():
    tree = ET.fromstring(generator.outputs(ROOT)[0])
    for row, rail in zip(tree.find("include[@name='HomeRails']/definition"), generator.load_spec(ROOT / generator.SPEC)['rails']):
        key = rail['key']
        variable = f"BobbiRailFeed_{rail['control_id']}"
        assert row.find("param[@name='content']").get('value') == f'$VAR[{variable}]'
        hidden = {'bools': {'BobbiHideRail_' + key: True}}
        hidden['bools']['BobbiHideRail_emby_resume'] = True
        assert _eval_var(tree, variable, {}, hidden) == ''
        if rail['route'] == 'pinned':
            assert _eval_var(tree, variable, {}, {}) == ''
            continue
        expected = generator.route_path(rail) + f'&rail={key}&revision=$INFO[Window(Home).Property(Bobbi.Rail.Revision.{key})]'
        assert _eval_var(tree, variable, {}, {}) == expected
        assert _eval_var(tree, variable, {}, {'updating': {rail['control_id']: True}}) == expected
