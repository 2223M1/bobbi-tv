"""The approved artwork is a release input, independent of Kodi's addon version."""
import hashlib
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
from build_release import files
from approved_xbt import approved_digest, rekey, MIXED
import pytest


def fingerprint(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def tv_layout_edits(filename):
    # Each entry is [path, final line numbers, reviewed text, prior text].
    # Exact, reversible edits keep the signed originals authoritative, even in a
    # source archive with no Git directory. Never normalize whitespace globally.
    edits = {}
    for line in (ROOT/'tests/fixtures'/filename).read_text(encoding='utf-8').splitlines():
        name, offsets, new, old = json.loads(line)
        for offset in offsets:
            edits.setdefault(ROOT/'addons'/name, []).append((offset - 1, new.encode(), old.encode()))
    return edits


TV_EDITS = tv_layout_edits('tv_layout_edits.jsonl')
TV27_EDITS = tv_layout_edits('tv27_layout_edits.jsonl')
SIDEBAR_EDITS = tv_layout_edits('tv27_sidebar_edits.jsonl')
EXPERIENCE_EDITS = tv_layout_edits('tv27_experience_edits.jsonl')
SKIN = ROOT/'addons/skin.bobbi.cinema'


def before_skin_numbering(raw):
    # Reverse only the two previously unused skin ranges. Keep plugin strings,
    # script identifiers, window numbers and unrelated localized labels intact.
    def restore(match):
        number = int(match[0])
        if 31520 <= number <= 31899:
            return str(number + 480).encode()
        if 31440 <= number <= 31499:
            return str(number + 940).encode()
        return match[0]
    return re.sub(rb'(?:(?<=\$LOCALIZE\[)|(?<=msgctxt "#))31\d{3}', restore, raw)


def before_automatic_glass(path, raw):
    # Restore only the reviewed default preference and toggle. The original
    # capture gate still pins the live/probe evidence and every other byte.
    if path == SKIN / '1080p/Variables.xml':
        changes = (
            (b'  <expression name="BobbiGlassEnabled">[Skin.HasSetting(BobbiLiquidGlassEnabled) | '
             b'Skin.HasSetting(BobbiLiquidGlassAuto)]</expression>\n', b''),
            (b'<expression name="BobbiGlassCapture">[$EXP[BobbiGlassEnabled] + ',
             b'<expression name="BobbiGlassCapture">[Skin.HasSetting(BobbiLiquidGlassEnabled) + '),
            (b'$EXP[BobbiGlassEnabled] + !String.IsEqual(Window(Home).Property(Bobbi.Glass.State),pending_restart)',
             b'Skin.HasSetting(BobbiLiquidGlassEnabled) + String.IsEqual(Window(Home).Property(Bobbi.Glass.Observer),service)'),
        )
    elif path == SKIN / '1080p/Includes_Dialogs.xml':
        old = (b'[!$PARAM[invert] + Skin.HasSetting($PARAM[setting])] | '
               b'[$PARAM[invert] + !Skin.HasSetting($PARAM[setting])]')
        changes = ((b'[$PARAM[glass] + $EXP[BobbiGlassEnabled]] | [!$PARAM[glass] + [' + old + b']]', old),)
    else:
        return raw
    for new, previous in changes:
        assert raw.count(new) == 1
        raw = raw.replace(new, previous)
    return raw


def before_layout(path):
    raw = path.read_bytes()
    if SKIN in path.parents and path.suffix in ('.xml', '.po'):
        raw = before_edits(path, raw, EXPERIENCE_EDITS)
        raw = before_automatic_glass(path, raw)
        raw = before_edits(path, raw, SIDEBAR_EDITS)
        raw = before_skin_numbering(raw)
        raw = before_edits(path, raw, TV27_EDITS)
    return before_edits(path, raw, TV_EDITS)


def before_edits(path, raw, edits):
    if path not in edits:
        return raw
    lines = raw.splitlines(keepends=True)
    limit = len(lines)
    for start, new, old in sorted(edits[path], reverse=True):
        end = start + len(new.splitlines())
        assert 0 <= start <= end <= limit, (path, start)
        assert b''.join(lines[start:end]) == new, (path, start + 1)
        lines[start:end] = old.splitlines(keepends=True)
        limit = start
    return b''.join(lines)


def visual_rows(root, rows, addon=None):
    # Baselines computed from the signed CE2174 user ZIP (4349d5c8…).
    # Keep every image, font, script, XML value and layout; XML comments do
    # not render. New license notices are still pinned by the raw package hash.
    for name in rows:
        if root/name in TV_EDITS or (root == SKIN and name != 'addon.xml' and name.endswith(('.xml', '.po'))):
            rows[name] = hashlib.sha256(before_layout(root/name)).hexdigest()
    result = dict(rows)
    for name in rows:
        if name in {'licenses/fontawesome.txt', 'licenses/roboto.txt', 'licenses/misans-apache.txt', 'licenses/noto-ofl.txt'}:
            del result[name]
        elif name.endswith('.xml'):
            raw = addon if name == 'addon.xml' and addon is not None else before_layout(root/name)
            result[name] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    return result

ITEM = rb'(?ms)^[ \t]*<item>\r?\n(?:(?!^[ \t]*</?item>).)*?^[ \t]*</item>\r?\n'
MEDIA_CATEGORY = 'String.IsEqual(Container(9000).ListItem.Property(cat),media_tools)'
MEDIA_ROUTES = {
    91942: 'Music', 91943: 'MusicPlaylist,playlistmusic://,return', 91944: 'Pictures',
    91945: 'TVChannels', 91946: 'TVGuide', 91947: 'TVTimers', 91948: 'TVRecordings',
    91949: 'Weather', 91950: 'Games', 91951: 'FileManager',
    91952: 'AddonBrowser,addons://all/xbmc.pvrclient,return',
    91980: 'Games,addons://sources/game/,return',
    91981: 'Videos,sources://video/,return',
}


def before_media_settings(raw):
    """Remove only reviewed additions. A change to any original row still fails the freeze."""
    expected = {'$ADDON[plugin.video.bobbi %d]' % k: (k, v) for k, v in MEDIA_ROUTES.items()}
    seen = set()

    def project(match):
        item = ET.fromstring(match[0])
        if item.findtext("property[@name='cat']") == 'media_tools':
            assert 'category' not in seen
            assert [e.tag for e in item] == ['label', 'label2', 'icon', 'property', 'onclick']
            assert [e.text for e in item] == ['$ADDON[plugin.video.bobbi 91940]', '$ADDON[plugin.video.bobbi 91941]',
                                               'bobbi/glass/icons/film.png', 'media_tools', 'SetFocus(9010)']
            seen.add('category')
        elif item.findtext('label') == '$ADDON[script.bobbi.setup 32073]':
            assert 'layout' not in seen and [e.tag for e in item] == ['label', 'onclick', 'visible']
            assert item.findtext('onclick') == 'RunScript(script.bobbi.setup,home_layout)'
            assert item.findtext('visible') == 'String.IsEqual(Container(9000).ListItem.Property(cat),home_nav)'
            seen.add('layout')
        elif item.findtext('label') in expected:
            key, window = expected[item.findtext('label')]
            assert key not in seen and [e.tag for e in item] == ['label', 'onclick', 'visible']
            gate = ' + System.HasPVRAddon' if 91945 <= key <= 91948 else ' + !System.HasPVRAddon' if key == 91952 else ''
            assert item.findtext('visible') == MEDIA_CATEGORY + gate
            assert item.findtext('onclick') == 'ActivateWindow(%s)' % window
            seen.add(key)
        else:
            return match[0]
        return b''

    original = re.sub(ITEM, project, raw)
    assert seen == set(MEDIA_ROUTES) | {'category', 'layout'}
    return original


def before_weather_setup(raw):
    # Existing forecast controls are kept byte for byte inside a visibility group.
    tree = ET.fromstring(raw)
    forecast, empty, button = tree.findall('./controls/control')
    assert forecast.attrib == empty.attrib == {'type': 'group'}
    assert forecast.findtext('visible') == '!String.IsEmpty(Weather.Plugin)'
    assert empty.findtext('visible') == 'String.IsEmpty(Weather.Plugin)'
    assert empty.findtext('include') == 'Canvas'
    assert empty.findtext("control[@type='image']/texture") == 'bobbi/glass/settings-bg.png'
    block = empty.find("include[@content='StateBlock']")
    assert {p.get('name'): p.text for p in block} == dict(y='335', empty='true',
        emptytitle='$ADDON[plugin.video.bobbi 91953]', emptyhint='$ADDON[plugin.video.bobbi 91954]')
    assert button.get('type') == 'button' and button.findtext('visible') == 'String.IsEmpty(Weather.Plugin)'
    assert button.get('id') == '9094' and button.findtext('onclick') == 'ActivateWindow(ServiceSettings,weather,return)'
    assert [button.findtext(k) for k in ('centerleft','top','width','height','font','label')] == [
        '50%','640','440','66','Label28','$ADDON[plugin.video.bobbi 91955]']
    for tag, color in [('texturefocus','FFFFFFFF'), ('texturenofocus','22FFFFFF')]:
        tex = button.find(tag)
        assert tex.text == 'bobbi/glass/capsule-66.png' and tex.attrib == {'border':'33,0,33,0','colordiffuse':color}
    assert tree.find('onload').attrib == {'condition':'String.IsEmpty(Weather.Plugin)'}
    assert tree.findtext('onload') == 'SetFocus(9094)'
    # Only the old first-use wizard hook was replaced. Pin the remainder to the
    # approved archive, without normalizing whitespace or advancing its hash.
    raw, n = re.subn(rb'<onload condition="String.IsEmpty\(Weather.Plugin\)">SetFocus\(9094\)</onload>',
                     b'<onload condition="!Skin.HasSetting(FirstTimeRun)">ActivateWindow(1112)</onload>', raw)
    assert n == 1
    raw, n = re.subn(rb'    <control type="group">\r?\n      <visible>!String.IsEmpty\(Weather.Plugin\)</visible>\r?\n', b'', raw)
    assert n == 1
    raw, n = re.subn(rb'(?s)    </control>\r?\n    <control type="group">\r?\n      <visible>String.IsEmpty\(Weather.Plugin\)</visible>.*?    </control>\r?\n(?=  </controls>)', b'', raw)
    assert n == 1
    return raw


def before_daily_data_check(raw):
    # CE2209 forecast layouts are unchanged. A provider can advertise extended
    # forecasts yet supply only Kodi's basic Day0 fields. Require an actual row.
    condition = b'String.IsEmpty(Window.Property(Daily.IsFetched))'
    name = b'$EXP[BobbiWeatherHasDailyRows]'
    fields = b' | '.join(b'!String.IsEmpty(Window.Property(Daily.%d.Outlook))' % d for d in range(1,15))
    added = b'  <expression name="BobbiWeatherHasDailyRows">!' + condition + b' + [' + fields + b']</expression>\n'
    assert raw.count(added) == 1
    raw = raw.replace(added, b'')
    assert raw.count(b'!'+name) == 3 and raw.count(name) == 6
    raw = raw.replace(b'!'+name, condition).replace(name, b'!'+condition)
    outlook = b'!String.IsEmpty(Window.Property(Day$PARAM[item_id].Outlook))'
    full = b'['+outlook+b' | !String.IsEmpty(Window.Property(Day$PARAM[item_id].HighTemp))]'
    assert raw.count(full) == 1
    return raw.replace(full, outlook)


def before_home_onback_absolute(raw):
    # HOME-01 r2: only add ,absolute on HomeRail/HomeRailWide <onback> so Back
    # jumps to item 1 instead of viewport slot 0; every visual byte stays pinned.
    new = b'<onback condition="!Integer.IsEqual(Container($PARAM[id]).CurrentItem,1)">SetFocus($PARAM[id],0,absolute)</onback>'
    old = b'<onback condition="!Integer.IsEqual(Container($PARAM[id]).CurrentItem,1)">Control.SetFocus($PARAM[id],0)</onback>'
    assert raw.count(new) == 2
    return raw.replace(new, old)


GLASS_PREFERENCE = b'Skin.HasSetting(BobbiLiquidGlassEnabled)'
GLASS_LIVE = b'String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),live)'
GLASS_CAPTURE = (b'[' + GLASS_PREFERENCE + b' + [' + GLASS_LIVE
                 + b' | String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),probe)]]')
GLASS_DIALOGS = {
    # Indentation, exact approved panel geometry, and remaining label/scrim gates.
    'customdialog.xml': (6, b'<width>1000</width><height>520</height>', 1),
    'custom_progress_dialog.xml': (4, b'<left>0</left><top>0</top><width>1000</width><height>460</height>', 2),
    'download_manager.xml': (4, b'<left>324</left><top>84</top><width>1272</width><height>912</height>', 5),
    'filter_items.xml': (6, b'<left>20</left><top>28</top><width>676</width><height>1024</height>', 2),
    'filter_type.xml': (6, b'<left>20</left><top>28</top><width>676</width><height>1024</height>', 2),
    'playing_next.xml': (4, b'<left>0</left><top>0</top><width>760</width><height>380</height>', 2),
    'qr_dialog.xml': (4, b'<width>900</width><height>460</height>', 0),
    'resume_dialog.xml': (6, b'<left>0</left><top>0</top><width>640</width><height>344</height>', 1),
    'search_status.xml': (4, b'<left>480</left><top>120</top><width>960</width><height>840</height>', 14),
    'terminal-actions.xml': (6, b'<width>1080</width><height>440</height>', 2),
}


def before_filter_checkmarks(raw, name):
    # Preserve both original whole-tree pins. Reverse only the exact three
    # image states and the text space reviewed on the signed Bobbi picker.
    is_type = name == 'filter_type.xml'
    x, new, old = (536, 492, 520) if is_type else (568, 524, 556)
    gate = 'String.IsEqual(ListItem.Property(filter_active),true)'
    for color, visible in [('FFF5F5F7', gate), ('FFF5F5F7', gate + ' + !Control.HasFocus(2000)'),
                           ('FF1D1D1F', gate + ' + Control.HasFocus(2000)')]:
        block = '\r\n'.join([
            '          <control type="image">',
            f'            <left>{x}</left><top>27</top><width>24</width><height>24</height>',
            f'            <texture colordiffuse="{color}">bobbi/glass/icons/checkmark.png</texture>',
            f'            <visible>{visible}</visible>',
            '          </control>', '',
        ]).encode()
        assert raw.count(block) == 1
        raw = raw.replace(block, b'')
    def text_box(width):
        return f'<left>32</left><top>6</top><width>{width}</width><height>66</height>'.encode()
    assert raw.count(text_box(new)) == 3
    return raw.replace(text_box(new), text_box(old))


def before_glass_dialog(raw, name):
    """Reverse only the reviewed tag/classic-face merge; leave focus and geometry frozen."""
    indent, geometry, label_gates = GLASS_DIALOGS[name]
    pad, child = b' ' * indent, b' ' * (indent + 2)
    reviewed = b'\r\n'.join([
        pad + b'<control type="image">', child + b'<width>1</width><height>1</height>',
        child + b'<texture colordiffuse="01FFFFFF">bobbi/glass/lg-barrier-modal.png</texture>',
        child + b'<visible>' + GLASS_CAPTURE + b'</visible>', pad + b'</control>',
        pad + b'<control type="image">', child + geometry,
        child + b'<texture diffuse="bobbi/glass/lg-modal-panel.png" colordiffuse="FF50545C" border="46">bobbi/glass/modal-glass.png</texture>',
    ]) + b'\r\n' + pad + b'</control>\n'
    original = b''
    for color, gate in ((b'FF25252C', GLASS_PREFERENCE), (b'FF50545C', b'!' + GLASS_PREFERENCE)):
        original += b'\n'.join([
            pad + b'<control type="image">', child + geometry,
            child + b'<texture colordiffuse="' + color + b'" border="46">bobbi/glass/modal-glass.png</texture>',
            child + b'<visible>' + gate + b'</visible>', pad + b'</control>', b'',
        ])
    assert raw.count(reviewed) == 1, name
    raw = raw.replace(reviewed, original)
    assert raw.count(GLASS_LIVE) == label_gates and GLASS_CAPTURE not in raw, name
    return raw.replace(GLASS_LIVE, GLASS_PREFERENCE)


def before_glass_skin(raw, name):
    if name == 'Variables.xml':
        expression = b'  <expression name="BobbiGlassCapture">' + GLASS_CAPTURE + b'</expression>\n'
        assert raw.count(expression) == 1
        raw = raw.replace(expression, b'')
        matte = b'  <variable name="BobbiMattePanelColor">\n    <value>classic_panel</value>\n  </variable>\n'
        assert raw.count(matte) == 1
        raw = raw.replace(matte, b'  <variable name="BobbiMattePanelColor">\n'
                          b'    <value condition="!' + GLASS_PREFERENCE + b'">classic_panel</value>\n'
                          b'    <value>FF25252C</value>\n  </variable>\n')
        short_state = (b'    <value condition="!String.IsEmpty(Window(Home).Property(Bobbi.Glass.StateLabel))">'
                       b'$INFO[Window(Home).Property(Bobbi.Glass.StateLabel)]</value>\n')
        assert raw.count(short_state) == 1
        raw = raw.replace(short_state, short_state + b'    <value condition="' + GLASS_PREFERENCE + b'">$LOCALIZE[32129]</value>\n')
        live, capture = 8, 0
    else:
        live, capture = {'DialogButtonMenu.xml': (0, 3), 'DialogKeyboard.xml': (1, 0),
                         'Includes.xml': (8, 10)}[name]
    if name == 'Includes.xml':
        reviewed = b'<texture diffuse="bobbi/glass/lg-sidebar.png">bobbi/glass/sidebar-classic.png</texture>'
        assert raw.count(reviewed) == 1
        raw = raw.replace(reviewed, b'<texture>bobbi/glass/sidebar-classic.png</texture>')
    assert raw.count(GLASS_LIVE) == live and raw.count(b'$EXP[BobbiGlassCapture]') == capture, name
    return raw.replace(GLASS_LIVE, GLASS_PREFERENCE).replace(b'$EXP[BobbiGlassCapture]', GLASS_PREFERENCE)


def before_optional_voice_key(raw):
    # Keep the neighbours and ordering pinned as well as the stock keyboard geometry.
    left = b'        <include content="KbSideButton"><param name="id">309</param><param name="label"></param></include>\r\n'
    right = b'        <control type="radiobutton" id="310">'
    key = (b'        <include content="KbSideButton">\n'
           b'          <param name="id">315</param><param name="label">$LOCALIZE[39177]</param>\n'
           b'          <visible>String.IsEqual(Window(10103).Property(BobbiVoice.Available),true) + !Control.IsVisible(310)</visible>\n'
           b'        </include>\n')
    assert raw.count(key) == raw.count(left + key + right) == 1
    return raw.replace(left + key + right, left + right)


def before_full_plot(raw):
    """Undo only the overflow action and its 72px TextPill clipping repair."""
    pill = (
        b'      <include content="TextPill">\n'
        b'        <param name="id">986</param><param name="label">$LOCALIZE[32409]</param><param name="width">184</param>\n'
        b'        <param name="visible">Container(4).HasNext | Container(4).HasPrevious</param>\n'
        b'        <param name="onclick">RunScript(special://skin/scripts/detail_plot.py)</param>\n'
        b'      </include>\n'
    )
    changes = [
        (pill, b''),
        (b' | Control.IsVisible(986)">9000</onright>', b'">9000</onright>'),
        (b'<top>621</top><width>1512</width><height>72</height>\n      <usecontrolcoords>true</usecontrolcoords>',
         b'<top>624</top><width>1512</width><height>66</height>'),
    ]
    for button in (985, 984):
        start = f'<control type="button" id="{button}">\n        '.encode()
        changes.append((start + b'<top>3</top>', start))
    for reviewed, original in changes:
        assert raw.count(reviewed) == 1
        raw = raw.replace(reviewed, original)
    return raw


def before_glass_help(raw, chinese):
    reviewed = b'msgid "Uses classic surfaces until live glass can be drawn. Turning off restores classic immediately."'
    original = b'msgid "Classic matte finish by default. Turning on explains real-time refraction vs static glass material for this host. Turning off restores classic immediately."'
    if chinese:
        reviewed += '\nmsgstr "只有实时玻璃可以绘制时才使用折射效果；不可用或关闭时使用经典外观。"'.encode()
        original += '\nmsgstr "默认使用经典外观。开启时会说明本机支持实时折射，还是仅支持玻璃材质。关闭后立即恢复经典外观。"'.encode()
    assert raw.count(reviewed) == 1
    return raw.replace(reviewed, original)


def before_fuse3_back_and_seekbar_and_detail_modal(raw, name):
    """Reverse only the reviewed Fuse3 Back/SeekBar/DetailVideoInfo modal fixes."""
    if name == 'DialogSeekBar.xml':
        prefix = b'<visible>[Window.IsActive(fullscreenvideo) | Window.IsActive(visualisation)] + '
        assert raw.count(prefix) == 1
        return raw.replace(prefix, b'<visible>')
    if name == 'Includes.xml':
        reviewed = (
            b'          <onback condition="$PARAM[home_nav] + Window.IsActive(home) + Player.HasMedia + !Window.IsVisible(shutdownmenu)">Fullscreen</onback>\r\n'
            b'          <onback condition="$PARAM[home_nav] + Window.IsActive(home) + !Player.HasMedia + !Window.IsVisible(shutdownmenu)">ActivateWindow(ShutdownMenu)</onback>'
        )
        original = b'          <onback condition="$PARAM[home_nav] + Window.IsActive(home) + !Window.IsVisible(shutdownmenu)">ActivateWindow(ShutdownMenu)</onback>'
        assert raw.count(reviewed) == 4
        return raw.replace(reviewed, original)
    if name == 'DialogVideoInfo.xml':
        reviewed = (
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">SetProperty(Bobbi.Detail.Target,"$INFO[ListItem.FilenameAndPath]",home)</onclick>\n'
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">Dialog.Close(movieinformation,true)</onclick>\n'
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">RunPlugin("$INFO[Window(Home).Property(Bobbi.Detail.Target)]")</onclick>\n'
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">ClearProperty(Bobbi.Detail.Target,home)</onclick>'
        )
        original = (
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">RunPlugin("$INFO[ListItem.FilenameAndPath]")</onclick>\n'
            b'        <onclick condition="String.StartsWith(ListItem.FilenameAndPath,plugin://plugin.video.bobbi/) + !ListItem.IsFolder">Dialog.Close(movieinformation)</onclick>'
        )
        assert raw.count(reviewed) == 1
        return raw.replace(reviewed, original)
    raise AssertionError(name)


def test_stable_uses_approved_opt_in_skin_and_plugin_dialogs():
    skin = ROOT/'addons/skin.bobbi.cinema'
    rows = files(skin)
    # Ignore only the root addon's numeric version; dependency versions and
    # every visual byte must still match the approved archive.
    data, count = re.subn(rb'(<addon id="skin\.bobbi\.cinema" version=")[0-9.]+(")',
                          rb'\g<1>0.1.34\g<2>', (skin/'addon.xml').read_bytes(), count=1)
    assert count == 1
    # Only the declared dependency floor changes with the newly required routes/strings.
    setup = b'<import addon="script.bobbi.setup" version="0.1.27" />'
    assert data.count(setup) == 1
    data = data.replace(setup, setup.replace(b'0.1.27', b'0.1.16'))
    floor = b'<import addon="plugin.video.bobbi" version="0.1.162" />'
    assert data.count(floor) == 1
    data = data.replace(floor, floor.replace(b'0.1.162', b'0.1.121'))
    rows['addon.xml'] = hashlib.sha256(data).hexdigest()
    # Both freeze checks still cover the entire original archive, including
    # frame offsets, pixels and padding. Only the two new lookup keys differ.
    rows['media/Textures.xbt'] = approved_digest((skin/'media/Textures.xbt').read_bytes())
    # CE2209: compare the reviewed card, entry focus and dependency floor byte for
    # byte before projecting them back onto the previous archive's full hashes.
    visual = visual_rows(skin, rows, data)
    helper = 'scripts/detail_plot.py'
    assert rows.pop(helper) == visual.pop(helper) == '4ae5dad687df9fea24c72c065b7b381f0630afb89df1c48e3ebc2a71474f6b4f'
    # Compare only the two reviewed selection-row changes against the original
    # skin. All existing whole-tree fingerprints and other controls stay pinned.
    pick = '1080p/Includes_Dialogs.xml'
    raw = before_layout(skin/pick)
    for row, x, n in ((b'SelectRow', b'692', 2), (b'SelectRowDetailed', b'688', 4)):
        start=raw.index(b'<include name="' + row + b'">'); end=raw.index(b'</definition>', start)
        block, count=re.subn(rb'<textcolor>([^<]+)</textcolor><selectedcolor>\1</selectedcolor>', rb'<textcolor>\1</textcolor>', raw[start:end])
        assert count==n and block.count(b'<left>'+x+b'</left>')==1
        block=block.replace(b'<left>'+x+b'</left>',b'<right>24</right>')
        if n==4:
            marker=b'<control type="group">\n        <left>24</left><top>16</top><width>540</width><height>84</height>\n'
            assert block.count(marker)==1
            block=block.replace(marker,marker.replace(b'type="group"',b'type="grouplist"')+b'        <orientation>vertical</orientation><itemgap>0</itemgap>\n')
            for y,h in ((b'0',b'44'),(b'44',b'36')):
                dims=b'<width>540</width><height>'+h+b'</height>'; line=b'<top>'+y+b'</top>'+dims
                assert block.count(line)==2
                block=block.replace(line,dims)
        raw=raw[:start]+block+raw[end:]
    rows[pick]=hashlib.sha256(raw).hexdigest()
    visual[pick]=hashlib.sha256(ET.canonicalize(raw,with_comments=False).encode()).hexdigest()
    # The only permitted change here is when the existing, localized track
    # placeholders appear. Leave all other variables, labels and layout pinned.
    variables = '1080p/Variables.xml'
    raw = before_glass_skin(before_layout(skin / variables), 'Variables.xml')
    # Only this cache readout changed. Keep its 140px text box, the capsule,
    # animation, surrounding controls and all established fingerprints pinned.
    cache_variable = (b'  <variable name="BobbiBufferingLabel">\n'
                      b'    <value condition="Integer.IsGreater(Player.CacheLevel,0)">$LOCALIZE[439] $INFO[Player.CacheLevel,,%]</value>\n'
                      b'    <value>$LOCALIZE[15107]</value>\n  </variable>\n')
    assert raw.count(cache_variable) == 1
    raw = raw.replace(cache_variable, b'')
    full = '1080p/VideoFullScreen.xml'
    screen = before_layout(skin / full)
    # The Info key now opens Kodi's own Info window. Its reviewed shell owns
    # Back and the animation. Move its contents back before checking the old skin.
    info = '1080p/DialogFullScreenInfo.xml'
    dialog = before_layout(skin / info)
    assert rows.pop(info) == hashlib.sha256(dialog).hexdigest()
    # Restore only CE2228's blocking close for the historic fingerprint.
    # The shipped dialog releases the next key immediately on Back.
    controls = b'  <controls>\n'
    close = (b'  <animation effect="fade" start="100" end="0" time="140" '
             b'condition="!Skin.HasSetting(BobbiReduceMotion)">WindowClose</animation>\n')
    assert dialog.count(controls) == 1 and close not in dialog
    dialog = dialog.replace(controls, close + controls)
    assert hashlib.sha256(dialog).hexdigest() == '651ef5c1b5d411e5a25309d6fbe09550ac35830e7c2af3b1f150aadd9e6236ad'
    visual.pop(info)
    group = dialog.split(b'  <controls>\n', 1)[1].split(b'  </controls>', 1)[0]
    anim = dialog.split(b'  <depth>DepthOSD</depth>\n', 1)[1].split(b'  <controls>', 1)[0]
    anim = b''.join(b'    ' + line for line in anim.splitlines(keepends=True))
    anim = anim.replace(b'type="WindowOpen"', b'type="Visible"')
    anim = anim.replace(b'time="140" condition=', b'time="140" type="Hidden" condition=')
    anim = anim.replace(b'>WindowClose</animation>', b' />')
    group = group.replace(b'<visible>!', b'<visible>Player.ShowInfo + !', 1)
    group = group.replace(b'</visible>\n', b'</visible>\n' + anim, 1)
    anchor = b'    <control type="group" id="9841">'
    assert screen.count(anchor) == 1
    screen = screen.replace(anchor, group + b'\n' + anchor)
    # Kodi reserves id 0 for the fullscreen debug overlay. Project out only the
    # six assigned cache IDs; the frozen bytes still cover every control and style.
    cache_ids = (9841, 9844, 9845, 9846, 9847, 9842)
    start = screen.index(b'<control type="group" id="9841">')
    end = screen.index(b'</controls>', start)
    cache = screen[start:end]
    assert ET.fromstring(cache.strip()).findtext('visible') == 'Player.Caching'
    assert tuple(int(el.get('id')) for el in ET.fromstring(cache.strip()).iter('control')) == cache_ids
    for cid in cache_ids:
        attr = f' id="{cid}"'.encode()
        assert screen.count(attr) == 1
        cache = cache.replace(attr, b'')
    screen = screen[:start] + cache + screen[end:]
    label = b'<label>$VAR[BobbiBufferingLabel]</label>'
    assert screen.count(label) == 1
    screen = screen.replace(label, '<label>$INFO[Player.CacheLevel,缓冲 ,%]</label>'.encode())
    rows[full] = hashlib.sha256(screen).hexdigest()
    visual[full] = hashlib.sha256(ET.canonicalize(screen, with_comments=False).encode()).hexdigest()
    def verdict(prop, label):
        return (f'    <value condition="String.IsEqual(Window(Home).Property(Bobbi.OSD.{prop}),'
                f'Window(Home).Property(Bobbi.OSD.StreamPanel))">$LOCALIZE[{label}]</value>\n').encode()
    reviewed = (verdict('FailedStreamPanel', 32294) + verdict('EmptyStreamPanel', 32295)
                + b'    <value>$LOCALIZE[32293]</value>\n')
    original = (b'    <value condition="String.IsEqual(Window(Home).Property(Bobbi.OSD.Mode),unavailable)">'
                b'$LOCALIZE[32294]</value>\n    <value>$LOCALIZE[32295]</value>\n')
    assert raw.count(reviewed) == 1
    raw = raw.replace(reviewed, original)
    rows[variables] = hashlib.sha256(raw).hexdigest()
    visual[variables] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    for name in ('Includes.xml', 'DialogButtonMenu.xml', 'DialogKeyboard.xml'):
        file = '1080p/' + name
        raw = before_glass_skin(before_layout(skin / file), name)
        if name == 'Includes.xml':
            raw = before_fuse3_back_and_seekbar_and_detail_modal(raw, name)
        if name == 'DialogKeyboard.xml':
            raw = before_optional_voice_key(raw)
        rows[file] = hashlib.sha256(raw).hexdigest()
        visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    for name in ('DialogSeekBar.xml', 'DialogVideoInfo.xml'):
        file = '1080p/' + name
        raw = before_fuse3_back_and_seekbar_and_detail_modal(before_layout(skin / file), name)
        if name == 'DialogVideoInfo.xml':
            raw = before_full_plot(raw)
        rows[file] = hashlib.sha256(raw).hexdigest()
        visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    for locale in ('en_gb', 'zh_cn'):
        file = 'language/resource.language.' + locale + '/strings.po'
        raw = before_glass_help(before_layout(skin / file), locale == 'zh_cn')
        label = '完整剧情' if locale == 'zh_cn' else ''
        suffix = f'\nmsgctxt "#32409"\nmsgid "Full Plot"\nmsgstr "{label}"\n'.encode()
        assert raw.endswith(suffix)
        raw = raw[:-len(suffix)]
        rows[file] = visual[file] = hashlib.sha256(raw).hexdigest()
    # Project the opt-in section row out of Includes_HomeNav.generated.xml.
    # Settings.xml is pinned directly in the reviewed CE2236 Fuse3xJuku deltas below.
    for file, action in (
        ('1080p/Includes_HomeNav.generated.xml','bobbi_open_section'),
    ):
        raw = before_layout(skin/file)
        item, = [m for m in re.finditer(ITEM, raw) if ('?action='+action+')').encode() in m[0]]
        assert ET.fromstring(item[0]).findtext('onclick') == 'RunPlugin(plugin://plugin.video.bobbi/?action='+action+')'
        raw = raw[:item.start()] + raw[item.end():]
        rows[file] = hashlib.sha256(raw).hexdigest()
        visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    weather = '1080p/MyWeather.xml'
    raw = before_weather_setup(before_layout(skin/weather))
    rows[weather] = hashlib.sha256(raw).hexdigest()
    visual[weather] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    for name in ('1080p/Includes_Compatibility.xml', '1080p/ViewsWeather.xml'):
        raw = before_daily_data_check(before_layout(skin/name))
        rows[name] = hashlib.sha256(raw).hexdigest()
        visual[name] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    home_inc = '1080p/Includes_Home.xml'
    raw = before_home_onback_absolute(before_layout(skin/home_inc))
    rows[home_inc] = hashlib.sha256(raw).hexdigest()
    visual[home_inc] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    # These are separate, optional windows. They are composed from the
    # externally-pinned cards, fonts and textures; they cannot replace an old file.
    for file in ('1080p/Custom_1199_HomeSection.xml','1080p/Includes_CustomSection.xml'):
        del rows[file], visual[file]
    # M0 changes the search-hub entry, adds a conditional nav item and a settings
    # category using the existing row templates. All artwork stays byte-pinned.
    for file, new, ce2209 in (
        ('1080p/Custom_1195_AM6BStreamingHub.xml',
         ('ced8f4c6eabde9b14e41aa24df8b8e26ef1ea4d4ccf0b7c0f4da0c857114f9a2','b0f99bdeba9081cd30985690259c820209c927023262d690374818d4126f4a3e'),
         ('5a0494a0a9f296e42276530695aa79d2c3e2b4919324630091a6bb1eb925f15c','fa6f3b6a1825e6ccea12e1b2ea50304b358289aaabe3f4e5823e2336e24e0e85')),
        ('1080p/Includes_HomeNav.generated.xml',
         ('49bfca26fd401c4814e4b1863d4d6eacd98f098ba0c7e11a54fa8d195a3f3ff3','baf61a64e81a19385981c1cf45e91c8b598832853ccb2b3ff7bdfa001eb62583'),
         ('57b03c6800c7d444ed5e20260e6e779ae25683da50358d708800c49be99bb216','2b4341e23d9374423a0fde8c3ae1bc72b6ca017892b7964a8265ae6818618d0d')),
        ('1080p/Settings.xml',
         ('34bd19017629ee3a02f4625752c84f5059ac5c7fadc2fe387fb3671c9a78526f','6c5f97c3ba61755aa2abfef38f24a95593e1d837e0a62483f37e0487dad966f9'),
         ('62ccc55bef6295c5f556ae92f82521348e09d62c8eefc7c7b953b54ac4217cac','96c3c643a8d9f232797d0b72619f21dbe6146ea79863c1585143dc16f0dbf210')),
    ):
        assert (rows[file], visual[file]) == new
        rows[file], visual[file] = ce2209
    deltas = {
        '1080p/Custom_1195_AM6BStreamingHub.xml': (
            ('5a0494a0a9f296e42276530695aa79d2c3e2b4919324630091a6bb1eb925f15c', 'fa6f3b6a1825e6ccea12e1b2ea50304b358289aaabe3f4e5823e2336e24e0e85'),
            ('225ce49e8740725117f54764689e6f9efa5a3d0a9a713618a9f9b6cc1b408693', '9ca2fd47a8288ebf4bf06eabbd252f4c00b60616c6cba5e931b4d3b00bc2468c')),
        '1080p/Custom_1196_BobbiSearch.xml': (
            ('2064e19a328c97868ccffaae659b6ec00e0d210dad876e28f44a7523b9605214', 'ff3b489846076ee623bcc0158083e303741fe7cb44e010a25e4dd90c9dffda3a'),
            ('e9c819b8f21146fa89220d7e9a57b92de46bbe206e03bb32bf112cd090fb80be', '79751d7c3de47acb6593df06ed85c173747717833fca9044305a5cd88120295e')),
        '1080p/Custom_1197_BobbiPersonal.xml': (
            ('01e63db01db9bd73a0f463dfa3e6708d441fce1eb57984a1d811723dc7b46d0e', 'dd4e72e38e09fb00264c1f7f90a44924b8de44478c89805d91c5ae4398306fa0'),
            ('c3db10f53fe0be2d996a96d77cb74fa971294059d2b7c9f94d4e00af4e001c86', '2a0b764b6afdba91510aee25d2cb08f29158dbd9663aee65dee135550e507c9a')),
        '1080p/Custom_1198_BobbiAnime.xml': (
            ('a861a6030df485ba11840ac41fb717821be04bfca46501d9ea7d4c41914995fc', '3cdff86fcb466dd704b88f76998c2e769bc0cb5bb435f3b23fd5775d2efab66d'),
            ('3a1b1377ee0e0fe20751a6ea5d75d9168019acf932866a8b435bf6eda3bbae83', 'd00a4988cc31c1767035f049aa5d66068f390eb97f9a3ad424fb8769b3ab5787')),
        '1080p/DialogAddonSettings.xml': (
            ('74a21cd3756217ac5f0bdd548111f1971306b71abd7d78dc2c76771d640b7842', '5eace74bb0eb387ccbbe3d15b6f505be925e317950fc8d71415a411f3b96a657'),
            ('1a64ddec80ed3119ecf4ed00d894fe904ba11b4823ace066b5ac5b03e3fd75b6', 'f55d1f9b72950a47d5e5c6c366d54d5a2e4eb7a783af8380462eb249b275f09b')),
        '1080p/DialogSettings.xml': (
            ('ef76441454f52b7c05d67c6e7169933dd9c484e40d02c3fa7c943424edc34ae1', '98610961e3c9cd3d45a7f0e8659be2b09defb3466ff93c5c8dfb4ec9c6972e4d'),
            ('a9f2a2a17ab451779e53c344d5ae714bad4d9e4d0c306fc72825cbcc142338ba', '095d82727ac59094c066b2f328bfb3eaac331f5e14a148b7e640b55b95e6cb49')),
        '1080p/DialogVideoInfo.xml': (
            ('e54f23f4e363ead3e379858283fb09845eac728f38dc4390c21e65012c6eae56', 'fb1905f6986597b4688670b3b02970bf3f53711dd62347a7a697fcd50d59f140'),
            ('9b59a00efcd66442099b62c33149261815078e8ff6da6e11423b593c84d8ba11', 'ceeed19e9dcb15037ae0ecd89bd4ad87380eb6208c4b63d313f86e1dbd0bcaa9')),
        '1080p/Includes.xml': (
            ('28bd788c8bc88754297e944ca3a17fdacb9544678c12d05f8568967a71221d59', '824c8bfc6f768a44efc5ce503c93f9e3b0993b839de43b5fbff38db07e0adb09'),
            ('3b28d672bfdc586b2499ac1eabf793aa9febeed4689d6d9b4d9258b8fe99695f', '8d49903abfffc76fd389fb40c439d66f0d742b23b77d1a7f511090edf8399dba')),
        '1080p/Includes_Dialogs.xml': (
            ('5ea78f819bb5a003003528d7b4b6b9605344165158024326ac93cfa941a44fd0', '2addc055d82e6d94fb5d03543ba8ad7e3893473c9e3218a9a68060e3057b9f47'),
            ('1c6c486d8a55867c141dc1f07f53ae72900e57a3209500007c219860489e4b41', 'def54a8ac9a4914451f9a5aa14a5c221d0945e6de35d0bad3de20e66ca88f661')),
        '1080p/Includes_Views.xml': (
            ('08edfca2a4609b04b6efb0d5220d9daa244dda94e0aa73007d85c625e071aea4', '0c9c4234112ac9ad477956bfe17a07e9fc1e6f8c1aa29c8944143f1aa5b90bdd'),
            ('2fdc5190260b6317af09a0ff982d6422204a98f87cb132f2b365619b0d3297ef', 'e034dced5ea948638bb41dfcb6df8370795cccea84f27b11da4fed9459616192')),
        '1080p/MyFavourites.xml': (
            ('6a2964953a999f6029b9fa905ad03571a56e99e5253289092074f31233eb8836', 'fc61c8efec8461c160d47a0bcc552c4907674e4719701f2cf6f6e5b04d2c2ab9'),
            ('3ff958d02f928cd3d6c9fb41025036d7340a0523a37581709bf2a2c8ad5e5545', '93bf391bf717b1ad2978a9d1986a6cf004e36e528de13d37b8d075c25d5af4e1')),
        '1080p/MyVideoNav.xml': (
            ('6f5d96454c5f7a43ee3d7b5488408e57a2c995e42b243a1ee157393370ce9848', '3e45ca9061ad38c1aead72c7a4882b4d118bb51422a6aff4d316058ae7b9a3e3'),
            ('c7b811dcc98bd77da7b8f013f61b9615ce63b5b21b2ca47c868c81016e6d913d', '2178cda6b6b8d42d681f7d8c973708a14f2b860a782311999f21bf0d566eb878')),
        '1080p/SettingsCategory.xml': (
            ('3b68324e8335af04974bf66e145b357e2fb1b32d0915465b425e5978d17bc7c8', '48d2c6791be31963104c285f67606e4daaa7465f6f27e52eba36331d53eb33a8'),
            ('eb8a0b56ed4ec6e49859207c74dcae6bd443d35090e450442cb7ccf01bcfc244', '6815ecc89a74e48126445c7cb4068d1e943e48e33aad2b5a062ba488e9056623')),
        '1080p/SkinSettings.xml': (
            ('3c6488785467c1f8b2743de835ee92008d474e0e0a219cdd5dc4588a64741489', '0c70aa34315ae935c1b505c985d43d80ff0895deb1daeb3b2f968c0c0c0c7638'),
            ('7e16049eb12fa3e84d4f486a439e4b87f9f1ca28d63181c267f545177497c0be', 'a1c7598fcb5581498026581cc4de1c5c63aa56763d0f1b4f0b168daf6de90ecb')),
        '1080p/Variables.xml': (
            ('b09290c9d4d2fc45625f3a6671768ad1e6fcd7b1a93da0c19a1bc316e532b0e7', 'a17fa0104bd3ccd891157baf25eed2545e10293edde4065dae46406e637a981a'),
            ('32a70e4b28418bb08f761db4307fa4c6f49a53fe5bc992552fa8d6e02b98086c', 'c7ea07bd1fe9871b7204049b1d6b2dc141bffbf33baeeeea22918a2bc214078a')),
        '1080p/VideoOSD.xml': (
            ('9ada3ba8da424c14ea18e4b2212b99e410a6c042d8ca2a17e57bb6c9888f9ac6', '61be955ba51146f7e879b114f3ffacca6d55d59ac3c352bb735aacabc9c41ad2'),
            ('8ad7fe83d84841237588054350e4d93d41fb8a00f74482400c0d92f4a9ca9127', '48e63f602844205242c33b9b9a6dfb48e0f8ed873debef7ecff7fa7b2901e88b')),
        'language/resource.language.en_gb/strings.po': (
            ('2078cfda4c8567a9a0530d0f1466e324b77344645e824c79a978f5ece77423dd', '2078cfda4c8567a9a0530d0f1466e324b77344645e824c79a978f5ece77423dd'),
            ('7f039b900e361f306b4e2041580f2f9124feee380e124c01d2f2323ee02f10bf', '7f039b900e361f306b4e2041580f2f9124feee380e124c01d2f2323ee02f10bf')),
        'language/resource.language.zh_cn/strings.po': (
            ('c5e8aba00665d6db364a9f195fd3828eca368c79aa03137395facb77a6067842', 'c5e8aba00665d6db364a9f195fd3828eca368c79aa03137395facb77a6067842'),
            ('3780b2a1c6954bd0151c59c5bdf2306648ec4b7c2d4ef07f7fc22720c578bf28', '3780b2a1c6954bd0151c59c5bdf2306648ec4b7c2d4ef07f7fc22720c578bf28')),
        'addon.xml': (
            ('7750c751b3dfcadb76625e146718ffe51efd5e878ede4dacade146bcd57cd99f', '703e239e8d9174b30be8171ba8416f999265cf70ee298aac768aa2b64e3ff6f0'),
            ('38db997eecbfd310c2bb5ad8a014a1ec4d539644b4c97ba90ee5ed9225f10bd4', '9f436057cdf95b790257e6a17da9a66951c8780ac851ad2acbbb114ab16ec15a')),
    }
    for name, (reviewed, previous) in deltas.items():
        assert (rows[name], visual[name]) == reviewed
        rows[name], visual[name] = previous
    assert fingerprint(visual) == '9a4c7bdc047d8bf1d99a6d9ea32d3602ce6c146614811b66cd4db7fe8166d4b8'
    assert fingerprint(rows) == 'd7c99a0e687ea64e8a4787561d0e8a4ed635923f87f2879743a85df5ed0a12c4'
    mirror = ROOT/'addons/plugin.video.bobbi/resources/skins/Default'
    mirrored = files(mirror)
    visual = visual_rows(mirror, mirrored)
    for name in GLASS_DIALOGS:
        file = '1080i/' + name
        raw = before_layout(mirror / file)
        if name in ('filter_type.xml', 'filter_items.xml'):
            raw = before_filter_checkmarks(raw, name)
        raw = before_glass_dialog(raw, name)
        mirrored[file] = hashlib.sha256(raw).hexdigest()
        visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    file = '1080i/extras.xml'
    raw = before_layout(mirror / file)
    assert raw.count(GLASS_CAPTURE) == 1
    raw = raw.replace(GLASS_CAPTURE, GLASS_PREFERENCE)
    mirrored[file] = hashlib.sha256(raw).hexdigest()
    visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    # Only the two bilingual picker captions changed. Reconstruct their prior
    # text; the frozen aggregate still checks every byte of layout and focus.
    file = '1080i/source_pack_select.xml'
    raw = before_layout(mirror / file)
    for field, caption in (('heading', '选择剧集文件'),
                           ('count', '$INFO[Container(1000).NumItems,合集内共 , 个文件]')):
        label = f'<label>$INFO[Window().Property(pack.{field})]</label>'.encode()
        assert raw.count(label) == 1
        raw = raw.replace(label, f'<label>{caption}</label>'.encode())
    mirrored[file] = hashlib.sha256(raw).hexdigest()
    visual[file] = hashlib.sha256(ET.canonicalize(raw, with_comments=False).encode()).hexdigest()
    # CE2201: reviewed both picker windows with recommendation/edition labels
    # and separate diagnostics. Pin the exact shipped XML, including those labels;
    # the complete mirror still covers every other pixel, control and texture.
    assert mirrored['1080i/source_select.xml'] == 'f54142d3544f92b1c22a01a0633785d0d7500edc364c6b7f8f8c6e0c445baf8e'
    assert mirrored['1080i/source_select_direct.xml'] == 'aa6fdb8ca77c4e9d7f2bc1d1c2bedafac7ab4ac087f8e0a39a61fc4260ad97f3'
    assert fingerprint(visual) == 'f5dc3c648e02aadc8ebd5b3bb9eaad18c26be45ba6934df4710ad586e6a1670a'
    assert fingerprint(mirrored) == '522f304bfe46540a9030dfb9a1171a3185289137f0c5212b70c05363e238afb2'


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
    ('plugin.video.bobbi/resources/skins/Default/1080i/customdialog.xml',
     GLASS_CAPTURE, GLASS_CAPTURE.replace(b',probe)', b',classic)')),
    ('skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     b'true) + !Control.IsVisible(310)</visible>', b'true)</visible>'),
    ('skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     b'<onleft>noop</onleft><onright>9000</onright>', b'<onleft>9000</onleft><onright>9000</onright>'),
    ('skin.bobbi.cinema/1080p/Includes_Dialogs.xml',
     b'bobbi/glass/glass-modal.png', b'bobbi/glass/modal-glass.png'),
    ('skin.bobbi.cinema/1080p/Variables.xml',
     b'Skin.HasSetting(BobbiLiquidGlassAuto)', b'true'),
])
def test_glass_projection_rejects_unreviewed_layout_focus_material_or_capture(monkeypatch, name, needle, changed):
    target = ROOT / 'addons' / name
    read_bytes = Path.read_bytes
    assert needle in read_bytes(target)

    def altered(path):
        raw = read_bytes(path)
        return raw.replace(needle, changed, 1) if path == target else raw

    # Exercise the full frozen-tree assertion with an in-memory mutation. The
    # projection must not erase unrelated layout, focus, texture or gate edits.
    monkeypatch.setattr(Path, 'read_bytes', altered)
    with pytest.raises(AssertionError):
        test_stable_uses_approved_opt_in_skin_and_plugin_dialogs()


def test_new_texture_keys_cannot_hide_a_pixel_change_or_a_mixed_case_key():
    raw = (ROOT/'addons/skin.bobbi.cinema/media/Textures.xbt').read_bytes()
    with pytest.raises(ValueError, match='differs beyond'):
        approved_digest(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValueError, match='Missing approved rename'):
        approved_digest(rekey(raw, {v: k for k, v in MIXED.items()}))
