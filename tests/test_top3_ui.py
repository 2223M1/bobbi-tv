"""Settings destinations and shared row drift are contracts across two windows."""
import importlib.util
from pathlib import Path
import shutil
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'


def test_settings_shortcuts_focus_existing_controls_without_toggling_and_name_full_dialog():
    settings = ET.parse(SKIN / 'Settings.xml')
    rows = settings.findall(".//control[@id='9010']/content/item")
    # Fuse 3 x Juku Settings Hub: direct toggles with live status values + zero 4x duplicate plugin settings
    nav_row, = [r for r in rows if 'Skin.ToggleSetting(BobbiNavTopBar)' in [c.text for c in r.findall('onclick')]]
    assert nav_row.findtext("property[@name='Bobbi.Value']") == '$VAR[BobbiNavStyleLabel]'
    assert [c.text for c in nav_row.findall('onclick')] == ['Skin.ToggleSetting(BobbiNavTopBar)', 'ReloadSkin()']
    glass_row, = [r for r in rows if r.findtext('onclick') == 'RunScript(script.bobbi.setup,liquid_glass)']
    assert glass_row.findtext("property[@name='Bobbi.Value']") == '$VAR[BobbiGlassSettingsState]'
    osd_row, = [r for r in rows if r.findtext('onclick') == 'Skin.ToggleSetting(OSDAutoClose)']
    assert osd_row.findtext("property[@name='Bobbi.Value']") == '$VAR[BobbiOSDAutoCloseLabel]'
    assert any(r.findtext('onclick') == 'ActivateWindow(SkinSettings)' for r in rows)
    general = [r for r in rows if r.findtext('onclick') == 'Addon.OpenSettings(plugin.video.bobbi)']
    assert len(general) == 1
    assert general[0].findtext("property[@name='Bobbi.Value']") == '$LOCALIZE[32400]'


def test_stale_shared_rows_fail_check_and_rebuild_without_overwriting_window_navigation(tmp_path):
    spec = importlib.util.spec_from_file_location('source_rows', ROOT / 'tools/generate_source_rows.py')
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    gen.sync_source_rows(ROOT)
    dest = tmp_path / gen.WINDOWS
    dest.mkdir(parents=True)
    for name in ('source_select.xml', 'source_select_direct.xml'):
        shutil.copyfile(ROOT / gen.WINDOWS / name, dest / name)
    master, direct = dest / 'source_select.xml', dest / 'source_select_direct.xml'
    # A new badge in the authored layout must reach the direct window only inside its list row.
    master.write_bytes(master.read_bytes().replace(b'Property(seeders)', b'Property(new_badge)'))
    before, _, after = gen._parts(direct)
    with pytest.raises(ValueError, match='Source rows are stale'):
        gen.sync_source_rows(tmp_path)
    gen.sync_source_rows(tmp_path, check=False)
    gen.sync_source_rows(tmp_path)
    actual_before, _, actual_after = gen._parts(direct)
    assert (actual_before, actual_after) == (before, after)
    def list_layout(path):
        ctl = ET.parse(path).find(".//control[@id='1000']")
        return [ET.tostring(ctl.find(tag)) for tag in ('itemlayout', 'focusedlayout')]
    assert list_layout(direct) == list_layout(master)
