"""Review today's shipped appearance, with failures localized to a file.

Focus, navigation, empty states, glass fallback and generated selectors have
behavioral tests in test_skin_*, test_home_* and test_glass_*. The snapshot
protects the remaining artwork and geometry without reversing years of edits.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('appearance_snapshot', ROOT/'tools/appearance_snapshot.py')
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


def test_reviewed_appearance():
    expected = snapshot.load(ROOT/snapshot.SNAPSHOT)
    different = snapshot.changes(expected, snapshot.capture(ROOT))
    assert not different, '\n'.join(f'{reason} {name}' for name, reason in different.items())


@pytest.mark.parametrize('name, needle, changed', [
    ('skin.bobbi.cinema/1080p/Includes_Views.xml',
     b'<width>1194</width>', b'<width>1195</width>'),
    ('skin.bobbi.cinema/colors/defaults.xml', b'FFCED1D8', b'FFCED1D9'),
    ('plugin.video.bobbi/resources/skins/Default/1080i/source_select_direct.xml',
     b'<width>764</width>', b'<width>763</width>'),
    ('plugin.video.bobbi/resources/skins/Default/1080i/customdialog.xml',
     b'<width>1000</width><height>520</height>', b'<width>1001</width><height>520</height>'),
    ('plugin.video.bobbi/resources/skins/Default/1080i/customdialog.xml',
     b'<defaultcontrol always="true">32503</defaultcontrol>', b'<defaultcontrol always="true">32502</defaultcontrol>'),
    ('plugin.video.bobbi/resources/skins/Default/1080i/search_status.xml',
     b'colordiffuse="FF50545C" border="46"', b'colordiffuse="FF50545D" border="46"'),
    ('skin.bobbi.cinema/1080p/Variables.xml',
     b'Skin.HasSetting(BobbiLiquidGlassAuto)', b'true'),
    ('skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     b'true) + !Control.IsVisible(310)</visible>', b'true)</visible>'),
    ('skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     b'<onleft>noop</onleft><onright>9000</onright>', b'<onleft>9000</onleft><onright>9000</onright>'),
    ('skin.bobbi.cinema/1080p/Includes_Dialogs.xml',
     b'bobbi/glass/glass-modal.png', b'bobbi/glass/modal-glass.png'),
])
def test_snapshot_reports_the_exact_changed_file(monkeypatch, name, needle, changed):
    target = ROOT/'addons'/name
    read_bytes = Path.read_bytes
    assert needle in read_bytes(target)

    def altered(path):
        raw = read_bytes(path)
        return raw.replace(needle, changed, 1) if path == target else raw

    monkeypatch.setattr(Path, 'read_bytes', altered)
    expected = snapshot.load(ROOT/snapshot.SNAPSHOT)
    assert snapshot.changes(expected, snapshot.capture(ROOT)) == {'addons/' + name: 'changed'}


def test_xml_comments_and_addon_version_do_not_change_appearance():
    before = b'<addon id="skin.bobbi.cinema" version="0.1.1"><extension point="skin" /></addon>'
    after = before.replace(b'0.1.1', b'0.1.999').replace(b'<extension', b'<!-- review --> <extension')
    # Keep whitespace stable. Layout text still belongs to the reviewed source.
    after = after.replace(b'--> ', b'-->')
    assert snapshot.fingerprint('skin/addon.xml', before) == snapshot.fingerprint('skin/addon.xml', after)


def test_added_and_removed_files_are_visible_to_review():
    assert snapshot.changes({'old.xml':'a','same.xml':'b'}, {'new.xml':'c','same.xml':'b'}) == {
        'new.xml':'added', 'old.xml':'removed'}


def test_snapshot_check_and_record_use_the_same_interface(tmp_path):
    folder = tmp_path/'source'
    for name in snapshot.PATHS:
        (folder/name).mkdir(parents=True)
    path = folder/snapshot.PATHS[0]/'test.xml'
    path.write_text('<includes><include name="Focus" /></includes>', encoding='utf-8')
    target = tmp_path/'appearance.json'
    args = ['--root', str(folder), '--snapshot', str(target)]
    assert snapshot.main(args + ['--record']) == 0
    assert snapshot.main(args) == 0
    path.write_text('<includes><include name="Changed" /></includes>', encoding='utf-8')
    assert snapshot.main(args) == 1
    data = json.loads(target.read_text(encoding='utf-8'))
    assert data['schema'] == 1
