"""Regression suite for Yatse / D-pad navigation contracts and Fuse 3 x Juku Settings IA."""
from __future__ import annotations

from pathlib import Path
import sys
import types
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'

ACTIVE_BOBBI_WINDOWS = (
    'Home.xml',
    'Includes.xml',
    'Includes_Views.xml',
    'Includes_Dialogs.xml',
    'MyVideoNav.xml',
    'MyFavourites.xml',
    'Settings.xml',
    'SkinSettings.xml',
    'SettingsCategory.xml',
    'DialogSettings.xml',
    'DialogAddonSettings.xml',
    'DialogVideoInfo.xml',
    'VideoOSD.xml',
    'Custom_1196_BobbiSearch.xml',
    'Custom_1197_BobbiPersonal.xml',
    'Custom_1198_BobbiAnime.xml',
    'Custom_1199_HomeSection.xml',
    'DialogButtonMenu.xml',
)

FOCUSABLE_TYPES = {
    'button', 'togglebutton', 'radiobutton', 'list', 'panel',
    'spincontrolex', 'sliderex', 'edit', 'scrollbar',
}


def test_no_focusable_control_is_trapped_inside_group_within_grouplist():
    """Kodi CGUIControlGroupList does not wire D-pad edges for focusables nested in <group>."""
    traps = []
    for name in ACTIVE_BOBBI_WINDOWS:
        root = ET.parse(SKIN / name).getroot()
        for gl in root.iter('control'):
            if gl.get('type') != 'grouplist':
                continue
            for child in gl:
                if child.tag == 'control' and child.get('type') == 'group':
                    nested = [
                        c.get('id', c.get('type'))
                        for c in child.iter('control')
                        if c.get('type') in FOCUSABLE_TYPES
                    ]
                    if nested:
                        traps.append((name, gl.get('id'), child.get('id'), nested))
    assert not traps, f'D-pad focus traps found: {traps}'


def test_directory_toolbar_flattens_sort_and_search_and_gates_sort_direction_on_sort_by():
    views = ET.parse(SKIN / 'Includes_Views.xml').getroot()
    toolbar = views.find(".//include[@name='DirectoryToolbar']//control[@id='9050']")
    assert toolbar is not None and toolbar.get('type') == 'grouplist'
    direct_ids = [c.get('id') for c in toolbar.findall('control')]
    assert '4' in direct_ids and '9052' in direct_ids
    assert '9054' not in direct_ids and '9055' not in direct_ids

    sort_dir = toolbar.find("control[@id='4']")
    assert sort_dir.get('type') == 'togglebutton'
    assert sort_dir.findtext('label') == '$LOCALIZE[31442]'
    assert sort_dir.findtext('altlabel') == '$LOCALIZE[31443]'
    vis = sort_dir.findtext('visible') or ''
    assert 'Control.IsEnabled(3)' in vis
    assert 'Control.IsEnabled(4)' in vis
    assert '!$EXP[BobbiIsCategoryGrid]' in vis

    search_btn = toolbar.find("control[@id='9052']")
    assert search_btn.get('type') == 'button'
    assert search_btn.findtext('label') == '$LOCALIZE[31532]'

    assert [(e.get('condition'), e.text) for e in toolbar.findall('onup')] == [
        ('Skin.HasSetting(BobbiNavTopBar)', '9701'),
        ('!Skin.HasSetting(BobbiNavTopBar)', 'noop'),
    ]
    assert [(e.get('condition'), e.text) for e in toolbar.findall('onleft')] == [
        ('!Skin.HasSetting(BobbiNavTopBar)', '9701'),
        ('Skin.HasSetting(BobbiNavTopBar)', 'noop'),
    ]


def test_sidenav_and_topnav_back_key_closes_nav_on_non_home_windows():
    includes = ET.parse(SKIN / 'Includes.xml').getroot()
    for form in ('SideNav', 'TopNav'):
        inc = includes.find(f"include[@name='{form}']")
        for cid in ('9701', '9730'):
            ctrl = inc.find(f".//control[@id='{cid}']")
            backs = [(b.get('condition'), b.text) for b in ctrl.findall('onback')]
            assert ('!$PARAM[home_nav] + !$PARAM[video_nav]', '$PARAM[down]') in backs, (form, cid, backs)
            assert ('$PARAM[video_nav] + Integer.IsGreater(Container(50).NumItems,0)', '50') in backs, (form, cid, backs)
    for win in ('MyVideoNav.xml', 'MyFavourites.xml'):
        root = ET.parse(SKIN / win).getroot()
        assert root.find(".//include[@content='TopBar']/param[@name='video_nav']").get('value') == 'true'


def test_dialog_video_info_removes_scrollbar_trap_and_preserves_horizontal_action_row():
    root = ET.parse(SKIN / 'DialogVideoInfo.xml').getroot()
    play_btn = root.find(".//control[@id='981']")
    assert play_btn.findtext('onup') == 'noop'
    assert [(e.get('condition'), e.text) for e in play_btn.findall('ondown')] == [
        ('$EXP[DetailInlineReady]', '9880'),
        ('$EXP[DetailNativeCast]', '50'),
        ('!$EXP[DetailInlineReady] + !$EXP[DetailNativeCast]', 'noop'),
    ]
    actions = root.find(".//control[@id='9000']")
    assert actions.findtext('onup') == 'noop'
    for cid in ('985', '984', '988'):
        btn = actions.find(f"control[@id='{cid}']")
        assert btn.find('onleft') is None
        assert btn.find('onup') is None
        assert btn.find('onfocus') is None
        assert btn.find("include[@content='DetailInlineTab']") is not None
    inline = root.find(".//control[@id='9880']")
    assert inline.findtext('content') == '$VAR[DetailInlineFeed]'
    assert inline.findtext('enable') == '$EXP[DetailInlineReady]'
    assert actions.findtext("defaultcontrol[@always='true']") == '985'
    for direction in ('onup', 'onleft'):
        assert inline.findtext(direction) == 'SetFocus($VAR[DetailInlineOrigin])'
    for direction in ('ondown', 'onright'):
        assert inline.findtext(direction) == 'noop'
    for when in ('onload', 'onunload'):
        assert root.findtext(when) == 'ClearProperty(Bobbi.Detail.Pane,movieinformation)'
    views = ET.parse(SKIN / 'Includes_Views.xml')
    origin = views.find("variable[@name='DetailInlineOrigin']")
    assert [value.text for value in origin] == ['985', '984', '988', '981']
    # A script alone allows the same physical Back action to reach the dialog.
    assert [(b.get('condition'), b.text) for b in inline.findall('onback')] == [
        (v.get('condition'), v.text) for v in origin
    ]
    assert all(f'Control.IsVisible({v.text})' in v.get('condition') for v in origin[:-1])
    feed = views.find("variable[@name='DetailInlineFeed']")
    assert all(v.get('condition') and '$EXP[DetailHas' in v.get('condition') for v in feed)
    retry = '$INFO[Window(movieinformation).Property(Bobbi.Detail.Retry),&retry=]'
    assert all(v.text.endswith(retry) for v in feed)
    assert [v.text.removesuffix(retry) for v in feed] == ['$INFO[ListItem.Property(Bobbi.Catalog.Variants)]',
        '$INFO[ListItem.Property(Bobbi.Relationships)]&pane=cast',
        '$INFO[ListItem.Property(Bobbi.Relationships)]&pane=related']
    scrollbar = root.find(".//control[@id='983']")
    for direction in ('onleft', 'onright', 'ondown', 'onback'):
        assert scrollbar.findtext(direction) == '981'
    assert 'Control.IsVisible(986)' in play_btn.find('onright').get('condition')
    assert actions.find("include[param='986']/param[@name='onclick']").text.endswith('/detail_plot.py)')


def test_dialog_settings_and_settings_category_avoid_traps_and_wrapping_jumps():
    dlg = ET.parse(SKIN / 'DialogSettings.xml').getroot()
    g5 = dlg.find(".//control[@id='5']")
    assert g5.findtext('onup') == 'noop'
    assert g5.findtext('ondown') == '9000'
    assert dlg.find(".//control[@id='60']").findtext('onback') == '5'

    cat = ET.parse(SKIN / 'SettingsCategory.xml').getroot()
    g3 = cat.find(".//control[@id='3']")
    assert g3.findtext('onup') == 'noop'
    assert g3.findtext('ondown') == 'noop'
    assert cat.find(".//control[@id='5']").findtext('ondown') == 'noop'
    assert cat.find(".//control[@id='60']").findtext('onback') == '5'

    settings_root = ET.parse(SKIN / 'Settings.xml').getroot()
    assert settings_root.find(".//control[@id='9010']").findtext('onback') == '9000'


def test_fuse3_juku_settings_hub_zero_scroll_six_categories_and_setup_submenus(monkeypatch):
    root = ET.parse(SKIN / 'Settings.xml').getroot()
    cat_list = root.find(".//control[@id='9000']")
    cat_items = cat_list.findall('content/item')
    assert len(cat_items) == 6
    assert int(cat_list.findtext('height')) >= len(cat_items) * int(cat_list.find('itemlayout').get('height'))

    # Top-edge Up must never yank open left SideNav when TopBar is off
    for cid in ('9000', '9010'):
        ctrl = root.find(f".//control[@id='{cid}']")
        assert [(e.get('condition'), e.text) for e in ctrl.findall('onup')] == [
            ('Control.IsEnabled(9731)', '9701'),
            ('!Control.IsEnabled(9731)', 'noop'),
        ]

    # Right column exposes Phone QR, Accounts, Search Sources, Quick Playback Prefs, More Media & single plugin settings
    clicks = [c.text for item in root.findall(".//control[@id='9010']/content/item") for c in item.findall('onclick')]
    for expected in (
        'RunPlugin(plugin://plugin.video.bobbi/?action=source_import_manage_phone)',
        'RunScript(script.bobbi.setup,accounts)',
        'RunPlugin(plugin://plugin.video.bobbi/?action=manage_search_sources)',
        'RunScript(script.bobbi.setup,playback_prefs)',
        'RunScript(script.bobbi.setup,more_media)',
        'RunScript(script.bobbi.setup,about)',
    ):
        assert expected in clicks

    # Exercise show_playback_prefs and show_more_media in script.bobbi.setup
    from test_onboarding import setup_ui  # noqa: F401
    import importlib.util

    settings_store = {'skip_intro_enabled': 'false', 'subtitle_automation': 'true'}
    opened = []
    builtins = []

    class _Addon:
        def __init__(self, addon_id):
            self.addon_id = addon_id

        def getSetting(self, key):
            return settings_store.get(key, 'false')

        def setSetting(self, key, val):
            settings_store[key] = val

        def openSettings(self):
            opened.append(self.addon_id)

        def getLocalizedString(self, code):
            return ''

        def getAddonInfo(self, key):
            return str(ROOT / 'addons' / self.addon_id)

    xbmc_stub = types.ModuleType('xbmc')
    xbmc_stub.LOGWARNING = 2
    xbmc_stub.LOGERROR = 3
    xbmc_stub.log = lambda *a, **k: None
    xbmc_stub.Monitor = lambda: types.SimpleNamespace(abortRequested=lambda: False)
    xbmc_stub.executebuiltin = builtins.append
    xbmc_stub.getCondVisibility = lambda expr: expr == 'System.HasPVRAddon'
    xbmc_stub.getInfoLabel = lambda k: 'resource.language.zh_cn'
    xbmc_stub.getLanguage = lambda *a: 'Chinese'
    xbmc_stub.executeJSONRPC = lambda *a: '{"result":{"value":"resource.language.zh_cn"}}'
    xbmc_stub.getSkinDir = lambda: 'skin.bobbi.cinema'

    xbmcaddon_stub = types.ModuleType('xbmcaddon')
    xbmcaddon_stub.Addon = _Addon
    xbmcgui_stub = types.ModuleType('xbmcgui')
    xbmcgui_stub.INPUT_NUMERIC = 1
    xbmcgui_stub.Dialog = object
    xbmcvfs_stub = types.ModuleType('xbmcvfs')
    xbmcvfs_stub.translatePath = lambda p: p

    for name, mod in (
        ('xbmc', xbmc_stub),
        ('xbmcaddon', xbmcaddon_stub),
        ('xbmcgui', xbmcgui_stub),
        ('xbmcvfs', xbmcvfs_stub),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    for rel in ('addons/script.module.bobbi.platform/lib', 'addons/script.module.bobbi.core/lib'):
        p = str(ROOT / rel)
        if p not in sys.path:
            sys.path.insert(0, p)

    spec = importlib.util.spec_from_file_location('bobbi_setup_dpad_test', ROOT / 'addons/script.bobbi.setup/default.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Toggle skip_intro_enabled (index 2), then press Back (-1)
    picks = iter([2, -1])
    seen_preselects = []

    def _select(title, rows, preselect=-1):
        seen_preselects.append(preselect)
        return next(picks)

    dialog = types.SimpleNamespace(select=_select)
    assert mod.show_playback_prefs(dialog) is True
    assert settings_store['skip_intro_enabled'] == 'true'
    assert seen_preselects == [0, 2]

    cold = []
    mod.show_playback_prefs(types.SimpleNamespace(
        select=lambda title, rows, preselect: cold.append((title, rows)) or -1), full=True)
    assert not opened and '重新打开 Kodi' in cold[0][0]
    assert len(cold[0][1]) == 7 and all(cold[0][1])

    # Exercise show_more_media: pick Weather (index 8 when PVR enabled)
    media_rows = []

    def _select_media(title, rows):
        media_rows.extend(rows)
        return len(rows) - 1  # Kodi Video Sources

    assert mod.show_more_media(types.SimpleNamespace(select=_select_media)) is True
    assert builtins == ['ActivateWindow(Videos,sources://video/,return)']
    assert len(media_rows) == 12


def _eval_kodi_condition(expr: str | None, *, has_parent: bool, top_bar: bool) -> bool:
    """Evaluate the exact skin boolean conditions used in Custom_1199_HomeSection.xml."""
    if not expr:
        return True
    env = {
        '!String.IsEmpty(Window(Home).Property(Bobbi.CustomParent))': has_parent,
        'String.IsEmpty(Window(Home).Property(Bobbi.CustomParent))': not has_parent,
        'Skin.HasSetting(BobbiNavTopBar)': top_bar,
        '!Skin.HasSetting(BobbiNavTopBar)': not top_bar,
    }
    if expr in env:
        return env[expr]
    raise AssertionError(f'Unexpected condition in Custom_1199_HomeSection navigation: {expr!r}')


def _model_kodi_onmove(
    actions: list[tuple[str | None, str]],
    from_control: int,
    focusable_ids: set[int],
    *,
    has_parent: bool,
    top_bar: bool,
) -> dict[str, object]:
    """Model Kodi Omega CGUIWindow::OnMove + CGUIAction::ExecuteActions/GetNavigation."""
    active = [
        text
        for cond, text in actions
        if _eval_kodi_condition(cond, has_parent=has_parent, top_bar=top_bar)
    ]
    builtins = [value for value in active if not value.isdecimal()]
    target = next((int(value) for value in active if value.isdecimal()), 0)
    handled = target != 0 and target != from_control and target in focusable_ids
    return {'builtins': builtins, 'navigation_target': target, 'handled': handled}


def test_custom_section_1199_back_navigation_consumes_once_and_never_traps_empty_state():
    """UI-01: Custom_1199 / Includes_CustomSection follow Kodi Omega CGUIWindow::OnMove semantics."""
    custom_inc = ET.parse(SKIN / 'Includes_CustomSection.xml').getroot()
    window = ET.parse(SKIN / 'Custom_1199_HomeSection.xml').getroot()
    includes = ET.parse(SKIN / 'Includes.xml').getroot()

    # 1. Horizontal rail (strip) and poster wall use pure integer <onback>$PARAM[nav]</onback> (no SetFocus builtin).
    for control_id, sample_id in (('$PARAM[strip]', 9301), ('$PARAM[wall]', 9401)):
        ctrl = custom_inc.find(f".//control[@id='{control_id}']")
        assert ctrl is not None
        onbacks = [(el.get('condition'), el.text.replace('$PARAM[nav]', '9141')) for el in ctrl.findall('onback')]
        assert onbacks == [(None, '9141')], (control_id, onbacks)
        for top_bar in (False, True):
            res = _model_kodi_onmove(onbacks, sample_id, {9141, 9151}, has_parent=False, top_bar=top_bar)
            assert res == {'builtins': [], 'navigation_target': 9141, 'handled': True}
            # Up reaches TopNav when TopBar is enabled, and returns to slot nav in SideNav mode.
            onups = [(el.get('condition'), el.text.replace('$PARAM[nav]', '9141')) for el in ctrl.findall('onup')]
            up_res = _model_kodi_onmove(onups, sample_id, {9141, 9701}, has_parent=False, top_bar=top_bar)
            assert up_res['navigation_target'] == (9701 if top_bar else 9141)
            assert up_res['handled'] is True

    # 2. Custom_1199 grouplist 9100 inherits conditional pure-integer <onback> onto direct children (9141..9148, 9150, 9151).
    assert window.findtext('defaultcontrol') == '9100'
    nav_rail = window.find(".//control[@id='9100']")
    assert nav_rail is not None and nav_rail.get('type') == 'grouplist'
    nav_onbacks = [(el.get('condition'), el.text) for el in nav_rail.findall('onback')]
    assert nav_onbacks == [('!String.IsEmpty(Window(Home).Property(Bobbi.CustomParent))', '9152')]

    # Offscreen sub-space Back handler 9152 exists outside 9100, is visible only in sub-space, and runs back=1 onfocus.
    assert nav_rail.find("control[@id='9152']") is None
    back_sink = window.find("controls/control[@id='9152']")
    assert back_sink is not None and back_sink.get('type') == 'button'
    assert back_sink.findtext('visible') == '!String.IsEmpty(Window(Home).Property(Bobbi.CustomParent))'
    assert back_sink.findtext('onfocus') == 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_open_section&back=1)'
    assert back_sink.find('hitrect').attrib == {'x': '0', 'y': '0', 'w': '0', 'h': '0'}
    for edge in ('onleft', 'onright', 'onup', 'ondown', 'onback'):
        assert back_sink.findtext(edge) == '9100'

    # 3. Sub-space Back: handled ONCE via numeric target 9152, zero PreviousWindow bubble, zero competing builtins on 9100.
    for child_id in (9141, 9151):
        sub_res = _model_kodi_onmove(nav_onbacks, child_id, {9141, 9151, 9152}, has_parent=True, top_bar=False)
        assert sub_res == {'builtins': [], 'navigation_target': 9152, 'handled': True}

    # 4. Root-space Back: no matching <onback> action -> zero builtins, handled=False -> single native PreviousWindow exit.
    for child_id in (9141, 9150, 9151):
        root_res = _model_kodi_onmove(nav_onbacks, child_id, {9141, 9150, 9151}, has_parent=False, top_bar=False)
        assert root_res == {'builtins': [], 'navigation_target': 0, 'handled': False}

    # 5. Empty state (0 rails / all CustomSlotNav 9141..9148 and 9150 hidden):
    # Edit button 9151 stays unconditionally visible inside 9100, and both SideNav & TopNav remain reachable.
    edit_btn = nav_rail.find("control[@id='9151']")
    assert edit_btn is not None and edit_btn.get('type') == 'button'
    assert edit_btn.find('visible') is None
    assert 'bobbi_edit_sections' in (edit_btn.findtext('onclick') or '')

    nav_onups = [(el.get('condition'), el.text) for el in nav_rail.findall('onup')]
    nav_onlefts = [(el.get('condition'), el.text) for el in nav_rail.findall('onleft')]
    assert nav_onups == [
        ('Skin.HasSetting(BobbiNavTopBar)', '9701'),
        ('!Skin.HasSetting(BobbiNavTopBar)', 'noop'),
    ]
    assert nav_onlefts == [
        ('!Skin.HasSetting(BobbiNavTopBar)', '9701'),
        ('Skin.HasSetting(BobbiNavTopBar)', 'noop'),
    ]
    assert nav_rail.findtext('ondown') == 'noop'
    assert nav_rail.findtext('onright') == 'noop'

    # SideNav mode: Left from 9151 reaches 9701; Up does not yank open SideNav.
    assert _model_kodi_onmove(nav_onlefts, 9151, {9151, 9701}, has_parent=False, top_bar=False)['navigation_target'] == 9701
    assert _model_kodi_onmove(nav_onups, 9151, {9151, 9701}, has_parent=False, top_bar=False)['navigation_target'] == 0
    # TopNav mode: Up from 9151 (skipping hidden 9150/9148..9141) reaches 9701; Left is noop.
    assert _model_kodi_onmove(nav_onups, 9151, {9151, 9701}, has_parent=False, top_bar=True)['navigation_target'] == 9701
    assert _model_kodi_onmove(nav_onlefts, 9151, {9151, 9701}, has_parent=False, top_bar=True)['navigation_target'] == 0

    # TopBar on 1199 returns pure integer 9100 on Back in both SideNav and TopNav (Home consumes extra Back presses).
    topbar = window.find("controls/include[@content='TopBar']")
    assert topbar is not None
    assert topbar.find("param[@name='down']").get('value') == '9100'
    for form in ('SideNav', 'TopNav'):
        inc = includes.find(f"include[@name='{form}']")
        for cid in ('9701', '9730'):
            backs = [(b.get('condition'), b.text) for b in inc.find(f".//control[@id='{cid}']").findall('onback')]
            assert ('!$PARAM[home_nav] + !$PARAM[video_nav]', '$PARAM[down]') in backs
            assert ('$PARAM[home_nav] + Window.IsActive(home) + Player.HasMedia + !Window.IsVisible(shutdownmenu)', 'Fullscreen') in backs
            assert ('$PARAM[home_nav] + Window.IsActive(home) + !Player.HasMedia + !Window.IsVisible(shutdownmenu)', 'noop') in backs


def _parse_po_entries(path: Path) -> dict[int, tuple[str, str]]:
    import re
    text = path.read_text(encoding='utf-8')
    entries: dict[int, tuple[str, str]] = {}
    pattern = re.compile(
        r'msgctxt\s+"#(\d+)"\s*\nmsgid\s+"((?:\\.|[^"\\])*)"\s*\nmsgstr\s+"((?:\\.|[^"\\])*)"',
        re.MULTILINE,
    )
    for match in pattern.finditer(text):
        sid = int(match.group(1))
        msgid = match.group(2).replace('\\"', '"').replace('\\n', '\n')
        msgstr = match.group(3).replace('\\"', '"').replace('\\n', '\n')
        entries[sid] = (msgid, msgstr)
    return entries


def _has_get_setting_call(tree, key: str) -> bool:
    import ast
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if name == 'get_setting' and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == key:
            return True
    return False


def _has_call_name(tree, target: str) -> bool:
    import ast
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
            if name == target:
                return True
    return False


def test_playback_prefs_omits_dead_skip_intro_auto_and_every_toggle_has_live_consumer(monkeypatch):
    """UI-02: Quick Playback Preferences hides unconsumed skip_intro_auto and only exposes live runtime toggles."""
    import ast
    import importlib.util

    setup_path = ROOT / 'addons/script.bobbi.setup/default.py'
    setup_tree = ast.parse(setup_path.read_text(encoding='utf-8'))
    func_node = next(
        node for node in setup_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == 'show_playback_prefs'
    )
    toggles_assign = next(
        stmt for stmt in func_node.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == 'toggles' for t in stmt.targets)
    )
    exposed = ast.literal_eval(toggles_assign.value)
    exposed_keys = [key for key, _sid, _zh, _en in exposed]
    assert 'skip_intro_auto' not in exposed_keys
    assert 'skip_intro_enabled' in exposed_keys
    assert len(exposed) == len(set(exposed_keys)) == 7

    # 1. Verify bilingual PO files for script.bobbi.setup remain synced and cover every exposed playback_prefs string.
    en_po = _parse_po_entries(ROOT / 'addons/script.bobbi.setup/resources/language/resource.language.en_gb/strings.po')
    zh_po = _parse_po_entries(ROOT / 'addons/script.bobbi.setup/resources/language/resource.language.zh_cn/strings.po')
    assert set(en_po) == set(zh_po)
    assert 32078 not in en_po and 32078 not in zh_po
    for _key, sid, zh, en in exposed:
        assert sid in en_po and sid in zh_po
        assert en_po[sid][0] == en
        assert zh_po[sid] == (en, zh)
    for sid, expected_en, expected_zh in (
        (32074, 'Quick Playback Preferences', '常用播放偏好'),
        (32082, 'On', '已开启'),
        (32083, 'Off', '已关闭'),
        (32084, 'Open Full bobbi Add-on Settings...', '打开波比核心插件全部设置…'),
    ):
        assert en_po[sid][0] == expected_en
        assert zh_po[sid] == (expected_en, expected_zh)

    # 2. Verify every exposed setting is visible + boolean in plugin.video.bobbi settings.xml,
    #    while skip_intro_auto remains hidden.
    settings_root = ET.parse(ROOT / 'addons/plugin.video.bobbi/resources/settings.xml').getroot()
    assert settings_root.find(".//setting[@id='skip_intro_auto']/visible").text == 'false'
    for key in exposed_keys:
        node = settings_root.find(f".//setting[@id='{key}']")
        assert node is not None and node.get('type') == 'boolean'
        assert node.findtext('visible') != 'false', f'Quick playback toggle {key} is hidden in settings.xml'

    # 3. Verify every exposed setting maps to a real runtime consumer (not merely a dead assignment or setSetting).
    lib = ROOT / 'addons/plugin.video.bobbi/lib'
    def tree(name):
        return ast.parse((lib / name).read_text(encoding='utf-8'))

    standard, tracks = tree('services/standard_playback.py'), tree('services/startup_tracks.py')
    osd = tree('services/standard_osd.py')
    search_tree, kodi_settings_tree = tree('search.py'), tree('utils/kodi/settings.py')
    # The stock OSD acts on a user gesture and validates the actual playback clock.
    assert not _has_get_setting_call(osd, 'skip_intro_auto')
    assert 'BobbiTap.skip_intro.' in (ROOT / 'addons/skin.bobbi.cinema/1080p/VideoOSD.xml').read_text(encoding='utf-8')
    consumer_checks = {
        'cinema_continuity_enabled': lambda: _has_get_setting_call(standard, 'cinema_continuity_enabled'),
        'silent_resume': lambda: _has_get_setting_call(search_tree, 'silent_resume'),
        'skip_intro_enabled': lambda: _has_get_setting_call(osd, 'skip_intro_enabled'),
        'subtitle_automation': lambda: _has_get_setting_call(kodi_settings_tree, 'subtitle_automation') and _has_call_name(tracks, 'subtitle_automation_enabled'),
        'auto_play': lambda: _has_get_setting_call(kodi_settings_tree, 'auto_play') and _has_call_name(search_tree, 'auto_play_enabled'),
        'autoscrape_next_episode': lambda: _has_get_setting_call(standard, 'autoscrape_next_episode'),
        'source_retry_once': lambda: any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'setting'
            and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 'source_retry_once'
            for node in ast.walk(search_tree)),
    }
    assert set(exposed_keys) == set(consumer_checks), f'Unverified quick playback keys: {set(exposed_keys) ^ set(consumer_checks)}'
    for key, check in consumer_checks.items():
        assert check(), f'Quick playback toggle {key} lacks a live runtime consumer'

    # 4. Execute actual show_playback_prefs in both zh_cn and en_gb, verifying skip_intro_enabled persistence
    #    and absence of skip_intro_auto reads/writes/labels.
    for rel in ('addons/script.module.bobbi.platform/lib', 'addons/script.module.bobbi.core/lib'):
        p = str(ROOT / rel)
        if p not in sys.path:
            sys.path.insert(0, p)

    for locale, expected_title, expected_skip_label, on_lbl, off_lbl in (
        ('resource.language.zh_cn', '常用播放偏好', '显示跳过片头按钮', '已开启', '已关闭'),
        ('resource.language.en_gb', 'Quick Playback Preferences', 'Show Skip Intro Button', 'On', 'Off'),
    ):
        store = {'skip_intro_enabled': 'false'}
        reads = []
        writes = []
        opened = []

        class _Addon:
            def __init__(self, addon_id):
                self.addon_id = addon_id

            def getSetting(self, key):
                reads.append(key)
                return store.get(key, 'false')

            def setSetting(self, key, val):
                writes.append((key, val))
                store[key] = val

            def openSettings(self):
                opened.append(self.addon_id)

            def getLocalizedString(self, code):
                if self.addon_id == 'plugin.video.bobbi' and code == 91100:
                    return 'Interface'
                if self.addon_id == 'script.bobbi.setup':
                    if locale == 'resource.language.zh_cn' and code in zh_po:
                        return zh_po[code][1]
                    if code in en_po:
                        return en_po[code][0]
                return ''

            def getAddonInfo(self, key):
                return str(ROOT / 'addons' / self.addon_id)

        xbmc_stub = types.ModuleType('xbmc')
        xbmc_stub.LOGWARNING = 2
        xbmc_stub.LOGERROR = 3
        xbmc_stub.log = lambda *a, **k: None
        xbmc_stub.Monitor = lambda: types.SimpleNamespace(abortRequested=lambda: False)
        xbmc_stub.executebuiltin = lambda *a, **k: None
        xbmc_stub.getCondVisibility = lambda *a: False
        xbmc_stub.getInfoLabel = lambda k: locale if k == 'System.Language' else ''
        xbmc_stub.getLanguage = lambda *a: 'Chinese' if 'zh' in locale else 'English'
        xbmc_stub.executeJSONRPC = lambda *a: '{"result":{"value":"' + locale + '"}}'
        xbmc_stub.getSkinDir = lambda: 'skin.bobbi.cinema'

        xbmcaddon_stub = types.ModuleType('xbmcaddon')
        xbmcaddon_stub.Addon = _Addon
        xbmcgui_stub = types.ModuleType('xbmcgui')
        xbmcgui_stub.INPUT_NUMERIC = 1
        xbmcgui_stub.Dialog = object
        xbmcvfs_stub = types.ModuleType('xbmcvfs')
        xbmcvfs_stub.translatePath = lambda p: p

        for name, stub in (
            ('xbmc', xbmc_stub),
            ('xbmcaddon', xbmcaddon_stub),
            ('xbmcgui', xbmcgui_stub),
            ('xbmcvfs', xbmcvfs_stub),
        ):
            monkeypatch.setitem(sys.modules, name, stub)

        spec = importlib.util.spec_from_file_location(f'bobbi_setup_ui02_{locale}', setup_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        snapshots = []
        titles = []
        # Toggle skip_intro_enabled off->on->off, then open full settings.
        picks = iter([2, 2, len(exposed)])

        def _select(title, rows, preselect=-1):
            titles.append(title)
            snapshots.append(list(rows))
            return next(picks)

        assert mod.show_playback_prefs(types.SimpleNamespace(select=_select)) is True
        assert titles == [expected_title, expected_title, expected_title]
        assert len(snapshots[0]) == len(exposed) + 1
        assert snapshots[0][2] == f'{expected_skip_label}  ·  {off_lbl}'
        assert snapshots[1][2] == f'{expected_skip_label}  ·  {on_lbl}'
        assert snapshots[2][2] == f'{expected_skip_label}  ·  {off_lbl}'
        assert all('自动跳过片头' not in row and 'Auto-Skip Intro' not in row for snap in snapshots for row in snap)
        assert 'skip_intro_auto' not in reads
        assert writes == [('skip_intro_enabled', 'true'), ('skip_intro_enabled', 'false')]
        assert store['skip_intro_enabled'] == 'false'
        assert opened == ['plugin.video.bobbi']
        mod.show_playback_prefs(types.SimpleNamespace(), full=True)
        assert opened == ['plugin.video.bobbi'] * 2
