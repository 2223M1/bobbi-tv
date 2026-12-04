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
    assert sort_dir.findtext('label') == '$LOCALIZE[32382]'
    assert sort_dir.findtext('altlabel') == '$LOCALIZE[32383]'
    vis = sort_dir.findtext('visible') or ''
    assert 'Control.IsEnabled(3)' in vis
    assert 'Control.IsEnabled(4)' in vis
    assert '!$EXP[BobbiIsCategoryGrid]' in vis

    search_btn = toolbar.find("control[@id='9052']")
    assert search_btn.get('type') == 'button'
    assert search_btn.findtext('label') == '$LOCALIZE[32012]'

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
        ('Integer.IsGreater(Container(50).NumItems,0)', '50'),
        ('!Integer.IsGreater(Container(50).NumItems,0)', 'noop'),
    ]
    actions = root.find(".//control[@id='9000']")
    assert actions.findtext('onup') == 'noop'
    for cid in ('985', '984'):
        btn = actions.find(f"control[@id='{cid}']")
        assert btn.find('onleft') is None
        assert btn.find('onup') is None
    scrollbar = root.find(".//control[@id='983']")
    assert scrollbar.findtext('ondown') == '981'
    plot = root.find(".//control[@id='4']")
    assert plot.findtext('autoscroll') == '!Skin.HasSetting(BobbiReduceMotion)'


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
            ('Skin.HasSetting(BobbiNavTopBar)', '9701'),
            ('!Skin.HasSetting(BobbiNavTopBar)', 'noop'),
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

    # Exercise show_more_media: pick Weather (index 8 when PVR enabled)
    media_rows = []

    def _select_media(title, rows):
        media_rows.extend(rows)
        return len(rows) - 1  # Kodi Video Sources

    assert mod.show_more_media(types.SimpleNamespace(select=_select_media)) is True
    assert builtins == ['ActivateWindow(Videos,sources://video/,return)']
    assert len(media_rows) == 12
