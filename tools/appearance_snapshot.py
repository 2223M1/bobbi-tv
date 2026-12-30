"""Semantic UI contract validator and binary visual-asset manifest check.

Run without arguments to validate all semantic appearance contracts (XML parse,
include/VAR/EXP/font integrity, focus graph, layout geometry, motion, sound
resources, BOBILG glass tags, bilingual localization) plus the PNG artwork manifest. Use --record after
intentionally changing PNG artwork. XML formatting, comments, Python modules,
locales, and addon.xml versions are never SHA-locked here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import sys
import wave
import xml.etree.ElementTree as ET
import zlib

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path('tests/fixtures/appearance.json')
ASSET_PATHS = (
    'addons/skin.bobbi.cinema/media',
)
SKIN_REL = Path('addons/skin.bobbi.cinema')
PLUGIN_SKIN_DIRS = (
    Path('addons/plugin.video.bobbi/resources/skins/Default/1080i'),
    Path('addons/script.module.bobbi.platform/resources/skins/Default/1080i'),
    Path('addons/script.bobbi.setup/resources/skins/Default/1080i'),
)
SPECIAL_SKIN_XMLS = frozenset({'Font.xml', 'Timers.xml', 'Pointer.xml', 'Includes.xml', 'Startup.xml', 'Home.xml'})
BOBBI_FOCUS_WINDOWS = (
    'Home.xml', 'MyVideoNav.xml', 'MyFavourites.xml', 'AddonBrowser.xml',
    'MyMusicNav.xml', 'MyPics.xml', 'MyPrograms.xml', 'MyGames.xml',
    'Settings.xml', 'SkinSettings.xml', 'SettingsCategory.xml',
    'DialogButtonMenu.xml', 'DialogKeyboard.xml', 'DialogVideoInfo.xml',
    'DialogContextMenu.xml', 'DialogSettings.xml', 'DialogAddonSettings.xml',
    'VideoOSD.xml', 'Custom_1196_BobbiSearch.xml', 'Custom_1197_BobbiPersonal.xml',
    'Custom_1198_BobbiAnime.xml', 'Custom_1199_HomeSection.xml',
)


def capture(root: Path = ROOT) -> dict[str, str]:
    """Fingerprint genuine binary PNG visual assets only (never XML/code/locales)."""
    root = Path(root)
    result: dict[str, str] = {}
    for source in ASSET_PATHS:
        folder = root / source
        if not folder.is_dir():
            raise ValueError('Appearance artwork directory missing: ' + source)
        for path in sorted(folder.rglob('*.png')):
            if path.is_symlink():
                raise ValueError('Appearance symlink: ' + str(path))
            if path.is_file():
                name = path.relative_to(root).as_posix()
                result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def changes(expected: dict[str, str], actual: dict[str, str]) -> dict[str, str]:
    """Identify each added, removed, or changed PNG artwork file."""
    return {
        name: ('added' if name not in expected else
               'removed' if name not in actual else 'changed')
        for name in sorted(expected.keys() | actual.keys())
        if expected.get(name) != actual.get(name)
    }


def load(path: Path) -> dict[str, str]:
    return json.loads(Path(path).read_text(encoding='utf-8'))['files']


def _crc8_bobilg(payload: bytes) -> int:
    crc = 0x5A
    for b_val in payload:
        crc ^= b_val
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def decode_bobilg_png(raw: bytes, label: str = '<png>') -> bytes:
    """Decode and validate a 16x4 RGBA green-channel LSB BOBILG tag PNG."""
    if raw[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError(f'{label}: invalid PNG signature')
    pos = 8
    idat = bytearray()
    dims = None
    while pos + 8 <= len(raw):
        length = struct.unpack_from('>I', raw, pos)[0]
        ctype = raw[pos + 4:pos + 8]
        chunk = raw[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b'IHDR':
            dims = struct.unpack('>IIBBBBB', chunk)
        elif ctype == b'IDAT':
            idat.extend(chunk)
        elif ctype == b'IEND':
            break
    if dims is None or dims[:4] != (16, 4, 8, 6):
        raise ValueError(f'{label}: expected 16x4 8-bit RGBA, got {dims}')
    decomp = zlib.decompress(bytes(idat))
    stride = 16 * 4
    prev = bytearray(stride)
    pixels = bytearray()
    idx = 0
    for _ in range(4):
        ftype = decomp[idx]
        row = bytearray(decomp[idx + 1:idx + 1 + stride])
        idx += 1 + stride
        if ftype == 1:
            for x in range(4, stride):
                row[x] = (row[x] + row[x - 4]) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                row[x] = (row[x] + prev[x]) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                row[x] = (row[x] + ((a + prev[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                b = prev[x]
                c = prev[x - 4] if x >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (row[x] + pr) & 0xFF
        pixels.extend(row)
        prev = row
    msg = bytearray(16)
    for i in range(64):
        r, g, b, a = pixels[i * 4:i * 4 + 4]
        if (r, b, a) != (255, 255, 255) or not (252 <= g <= 255):
            raise ValueError(f'{label}: pixel {i} out of white/LSB range ({r},{g},{b},{a})')
        msg[i >> 2] |= (g & 0x03) << ((3 - (i & 3)) * 2)
    if bytes(msg[:6]) != b'BOBILG':
        raise ValueError(f'{label}: missing BOBILG magic')
    if _crc8_bobilg(bytes(msg[:15])) != msg[15]:
        raise ValueError(f'{label}: BOBILG CRC-8 mismatch')
    if msg[6] not in (1, 2):
        raise ValueError(f'{label}: invalid BOBILG kind {msg[6]}')
    return bytes(msg)


def _parse_xml(path: Path) -> ET.Element:
    return ET.fromstring(path.read_text(encoding='utf-8'))


def _sub_params(value: str, params: dict[str, str]) -> str:
    return re.sub(r'\$PARAM\[([^]]+)\]', lambda m: params.get(m[1], m[0]), value)


def _load_skin_includes(skin_1080p: Path) -> tuple[set[str], dict[str, ET.Element]]:
    loaded: set[str] = set()
    defs: dict[str, ET.Element] = {}

    def walk(filename: str) -> None:
        if filename in loaded:
            return
        loaded.add(filename)
        root = _parse_xml(skin_1080p / filename)
        for child in root:
            if child.tag == 'include' and child.get('file'):
                walk(child.get('file'))
            elif child.tag == 'include' and child.get('name'):
                defs[child.get('name')] = child

    walk('Includes.xml')
    # Also scan window-local <include file="..."> declarations (e.g. Custom_1199 -> Includes_CustomSection.xml).
    for xml_path in sorted(skin_1080p.glob('*.xml')):
        root = _parse_xml(xml_path)
        if root.tag == 'window':
            for inc in root.iter('include'):
                if inc.get('file'):
                    walk(inc.get('file'))
    return loaded, defs


def validate_xml_integrity(root: Path = ROOT) -> list[str]:
    """Validate XML parsing, zero orphan includes, and include/VAR/EXP/font resolution."""
    root = Path(root)
    skin_1080p = root / SKIN_REL / '1080p'
    errors: list[str] = []

    skin_docs: dict[str, tuple[str, ET.Element]] = {}
    for xml_path in sorted(skin_1080p.glob('*.xml')):
        raw = xml_path.read_text(encoding='utf-8')
        try:
            skin_docs[xml_path.name] = (raw, ET.fromstring(raw))
        except ET.ParseError as exc:
            errors.append(f'XML parse error in {xml_path.name}: {exc}')

    plugin_docs: list[tuple[str, str, ET.Element]] = []
    for rel_dir in PLUGIN_SKIN_DIRS:
        folder = root / rel_dir
        if not folder.is_dir():
            continue
        for xml_path in sorted(folder.glob('*.xml')):
            raw = xml_path.read_text(encoding='utf-8')
            try:
                plugin_docs.append((xml_path.relative_to(root).as_posix(), raw, ET.fromstring(raw)))
            except ET.ParseError as exc:
                errors.append(f'XML parse error in {xml_path}: {exc}')

    if errors:
        return errors

    loaded_includes, _ = _load_skin_includes(skin_1080p)
    for name, (_, tree) in skin_docs.items():
        if tree.tag != 'window' and name not in loaded_includes and name not in SPECIAL_SKIN_XMLS:
            errors.append(f'Unloaded orphan skin XML: {name}')

    defined_inc: set[str] = set()
    defined_var: set[str] = set()
    defined_exp: set[str] = set()
    defined_font: set[str] = set()
    unique_faces: set[tuple[str, str]] = set()

    for name, (_, tree) in skin_docs.items():
        if tree.tag == 'includes':
            for node in tree:
                nm = node.get('name')
                if not nm:
                    continue
                if node.tag == 'include':
                    defined_inc.add(nm)
                elif node.tag == 'variable':
                    defined_var.add(nm)
                elif node.tag == 'expression':
                    defined_exp.add(nm)
        elif name == 'Font.xml':
            for font in tree.findall('.//font'):
                fn = (font.findtext('name') or '').strip()
                ttf = (font.findtext('filename') or '').strip()
                sz = (font.findtext('size') or '').strip()
                if fn:
                    defined_font.add(fn)
                if ttf and sz:
                    unique_faces.add((ttf, sz))
                    if not (root / SKIN_REL / 'fonts' / ttf).is_file():
                        errors.append(f'Font.xml references missing TTF: {ttf}')

    if len(unique_faces) > 20:
        errors.append(f'Font.xml exceeds ARM32 VSize face budget: {len(unique_faces)} unique (file,size) faces > 20')

    for name, (raw, tree) in skin_docs.items():
        for inc in tree.iter('include'):
            if inc.get('file'):
                if not (skin_1080p / inc.get('file')).is_file():
                    errors.append(f'{name}: missing included file {inc.get("file")}')
                if inc.get('content') and inc.get('content') not in defined_inc:
                    errors.append(f'{name}: undefined include {inc.get("content")}')
                continue
            ref = inc.get('content') or (inc.text or '').strip()
            if ref and '$PARAM[' not in ref and ref not in defined_inc:
                errors.append(f'{name}: undefined include {ref}')
        for ref in re.findall(r'\$(?:ESC)?VAR\[([^,\]]+)', raw):
            if '$PARAM[' not in ref and ref not in defined_var:
                errors.append(f'{name}: undefined $VAR[{ref}]')
        for ref in re.findall(r'\$EXP\[([^\]]+)', raw):
            if '$PARAM[' not in ref and ref not in defined_exp:
                errors.append(f'{name}: undefined $EXP[{ref}]')
        for node in tree.iter('font'):
            if node.find('name') is not None:
                continue
            ref = (node.text or '').strip()
            if ref and '$PARAM[' not in ref and ref not in defined_font:
                errors.append(f'{name}: undefined <font>{ref}</font>')

    for rel, raw, tree in plugin_docs:
        for ref in re.findall(r'\$(?:ESC)?VAR\[([^,\]]+)', raw):
            if '$PARAM[' not in ref and ref not in defined_var:
                errors.append(f'{rel}: undefined $VAR[{ref}]')
        for ref in re.findall(r'\$EXP\[([^\]]+)', raw):
            if '$PARAM[' not in ref and ref not in defined_exp:
                errors.append(f'{rel}: undefined $EXP[{ref}]')
        for node in tree.iter('font'):
            if node.find('name') is not None:
                continue
            ref = (node.text or '').strip()
            if ref and '$PARAM[' not in ref and ref not in defined_font:
                errors.append(f'{rel}: undefined <font>{ref}</font>')

    return errors


def validate_focus_graph(root: Path = ROOT) -> list[str]:
    """Verify unconditional numeric focus targets resolve inside each window + empty-list guards."""
    root = Path(root)
    skin_1080p = root / SKIN_REL / '1080p'
    _, defs = _load_skin_includes(skin_1080p)
    errors: list[str] = []

    def expand_window(node: ET.Element, params: dict[str, str], stack: tuple[str, ...]):
        ids: set[str] = set()
        edges: list[tuple[str, str, str, str | None]] = []
        if node.tag == 'include' and (not node.get('file') or node.get('content')):
            nm = _sub_params(node.get('content') or (node.text or '').strip(), params)
            if nm in defs and nm not in stack:
                defn = defs[nm]
                args = {p.get('name'): _sub_params(p.get('default', p.text or ''), params) for p in defn.findall('param')}
                args.update({p.get('name'): _sub_params(p.get('value', p.text or ''), params) for p in node.findall('param')})
                body = defn.find('definition')
                if body is None:
                    body = defn
                for child in body:
                    if child.tag != 'param':
                        ci, ce = expand_window(child, args, stack + (nm,))
                        ids |= ci
                        edges.extend(ce)
            return ids, edges
        if node.tag == 'control' and node.get('id'):
            cid = _sub_params(node.get('id'), params)
            if cid.isdecimal():
                ids.add(cid)
            for tag in ('onleft', 'onright', 'onup', 'ondown', 'onback'):
                for edge in node.findall(tag):
                    tgt = _sub_params((edge.text or '').strip(), params)
                    cond = _sub_params(edge.get('condition'), params) if edge.get('condition') else None
                    if tgt.isdecimal():
                        edges.append((cid, tag, tgt, cond))
        if node.tag == 'window':
            dc = node.find('defaultcontrol')
            if dc is not None and (dc.text or '').strip().isdecimal():
                edges.append(('window', 'defaultcontrol', dc.text.strip(), None))
        for child in node:
            ci, ce = expand_window(child, params, stack)
            ids |= ci
            edges.extend(ce)
        return ids, edges

    for win_name in BOBBI_FOCUS_WINDOWS:
        win_path = skin_1080p / win_name
        if not win_path.is_file():
            errors.append(f'Missing expected window XML: {win_name}')
            continue
        ids, edges = expand_window(_parse_xml(win_path), {}, ())
        for src, tag, tgt, cond in edges:
            if tgt in ids:
                continue
            if cond is not None:
                # Statically false param-gated branch or optional-control guard
                if re.search(r'(?:^|\+\s*)false(?:\s*\+|$)', cond):
                    continue
                if f'Control.IsVisible({tgt})' in cond:
                    continue
                if any(tok in cond for tok in ('$EXP[LibraryShelf]', '$EXP[PreviewSearch]', '$EXP[PreviewShow]', '$EXP[PreviewShowPlay]')):
                    continue
            errors.append(f'{win_name}: dead focus target {src}.{tag} -> {tgt} (cond={cond})')

    for rel_dir in PLUGIN_SKIN_DIRS:
        folder = root / rel_dir
        if not folder.is_dir():
            continue
        for xml_path in sorted(folder.glob('*.xml')):
            ids, edges = expand_window(_parse_xml(xml_path), {}, ())
            for src, tag, tgt, cond in edges:
                if tgt not in ids and (cond is None or f'Control.IsVisible({tgt})' not in cond):
                    errors.append(f'{xml_path.name}: dead focus target {src}.{tag} -> {tgt}')

    # Live empty-list focus guards (Control 50 & Control 9810)
    myvideo = _parse_xml(skin_1080p / 'MyVideoNav.xml')
    group = myvideo.find("controls/control[@type='group'][@id='500']")
    if (myvideo.findtext("defaultcontrol[@always='true']") != '500' or myvideo.findtext('views') != '50'
            or group is None or group.find("include[.='DirectoryPanel']") is None):
        errors.append('MyVideoNav.xml: <defaultcontrol always="true">500 must own the registered view 50')
    elif (group.findtext("defaultcontrol[@always='true']") != '9080'
          or group.findtext("control[@type='button'][@id='9080']/visible") != '$EXP[DirectoryEmpty]'
          or group.findtext("control[@type='button'][@id='501']/visible[@allowhiddenfocus='true']") != 'false'
          or not group.findtext("control[@id='501']/enable")):
        errors.append('MyVideoNav.xml: group 500 needs empty action 9080 and a temporary focus target 501')

    picker = _parse_xml(root / 'addons/script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml')
    dc9810 = picker.find('defaultcontrol')
    if dc9810 is not None and dc9810.get('always') == 'true' and (dc9810.text or '').strip() == '9810':
        errors.append('source-picker.xml: <defaultcontrol always="true">9810 must be removed (onInit sets focus)')

    views = _parse_xml(skin_1080p / 'Includes_Views.xml')
    panel = views.find("include[@name='DirectoryPanel']/control[@type='panel'][@id='50']")
    if (panel is None or panel.find('visible') is not None
            or 'Integer.IsGreater(Container(50).NumItems,0)' not in panel.findtext('enable', '')):
        errors.append('DirectoryPanel: keep view 50 registered and disable parent-only video results')
    for inc_name in ('StorefrontFilterStrip', 'PreviewPageControls', 'LibraryShelfNavigation'):
        inc_node = views.find(f"include[@name='{inc_name}']")
        if inc_node is None:
            errors.append(f'Includes_Views.xml: missing include {inc_name}')
            continue
        for tag in ('ondown', 'onback', 'onright'):
            for edge in inc_node.iter(tag):
                if (edge.text or '').strip() == '50' and 'Integer.IsGreater(Container(50).NumItems,0)' not in (edge.get('condition') or ''):
                    errors.append(f'Includes_Views.xml ({inc_name}): unguarded <{tag}>50</{tag}>')

    timers = _parse_xml(skin_1080p / 'Timers.xml')
    first_card = timers.find("timer[name='bobbi_first_card']")
    if first_card is None:
        errors.append('Timers.xml: missing bobbi_first_card timer')
    else:
        skip_action = next((a for a in first_card.findall('onstart') if (a.text or '').strip() == 'SetFocus(50,1,absolute)'), None)
        # Kodi NumItems excludes the parent. Its sole child must remain reachable.
        condition = skip_action.get('condition', '') if skip_action is not None else ''
        if ('Integer.IsGreater(Container(50).NumItems,0)' not in first_card.findtext('start', '')
                or 'ListItem.IsParentFolder' not in condition or 'NumItems,1)' in condition):
            errors.append('Timers.xml: focus the first real row only when a child and its parent exist')

    return errors


def home_condition_sizes(rails, hero):
    """Count the actual predicate text Kodi compiles after recursive $EXP substitution."""
    expressions = {x.get('name'): x.text or '' for root in (rails, hero) for x in root.findall('expression')}
    def expand(text, path=()):
        def substitute(match):
            key = match[1]
            if key in path:
                raise ValueError(f'Cyclic skin expression {key}')
            return '[' + expand(expressions[key], (*path, key)) + ']'
        return re.sub(r'\$EXP\[([^]]+)\]', substitute, text)

    result = {}
    for root, names in ((rails, ('HomeContentFocus', 'HomeRailUp', 'HomeRailDown', 'HomeFocusedPosition')),
                        (hero, ('HomeNextRail', 'HomeDisplayPosition'))):
        for name in names:
            node = root.find(f"variable[@name='{name}']")
            if node is None:
                raise ValueError('Missing Home variable ' + name)
            result[name] = sum(len(expand(item.get('condition', ''))) for item in node)
    for node in rails.findall('variable'):
        name = node.get('name', '')
        if name.startswith('BobbiRailRank_'):
            result[name] = sum(len(expand(item.get('condition', ''))) for item in node)
    return result


def _source_capsule_errors(name: str, window: ET.Element) -> list[str]:
    """Keep the visible 54 px pill centred within a full 66 px input target."""
    errors = []
    base = 'special://home/addons/skin.bobbi.cinema/media/bobbi/glass/capsule-56'

    def capsule(texture, rim=False):
        return (texture is not None and texture.get('border') == '28,0,28,0'
                and texture.text == base + ('-rim.png' if rim else '.png'))

    def face(control, top='6'):
        return control.findtext('top') == top and control.findtext('height') == '54'

    if name == 'source_pack_select.xml':
        # The pack chooser has file rows instead of a quality and filter strip.
        for kind, states in (('itemlayout', {''}), ('focusedlayout', {'Control.HasFocus(1000)', '!Control.HasFocus(1000)'})):
            layout = window.find(f".//control[@type='list'][@id='1000']/{kind}")
            if layout is None or layout.get('height') != '66':
                errors.append(f'{name}: file list 1000 {kind} must retain its 66 px target')
                continue
            pills = layout.findall("control[@type='image'][width='900']")
            labels = layout.findall("control[@type='label'][label='$INFO[ListItem.Label]']")
            if (any(len(parts) != len(states) or {c.findtext('visible', '') for c in parts} != states
                    for parts in (pills, labels))
                    or not all(face(c) for c in pills + labels)
                    or not all(capsule(c.find('texture')) for c in pills)):
                errors.append(f'{name}: file list 1000 {kind} needs centred 54 px capsules and filenames')
        return errors

    quality = window.find(".//control[@type='list'][@id='1300']")
    if quality is None or quality.findtext('top') != '161' or quality.findtext('height') != '66':
        errors.append(f'{name}: quality list 1300 must retain its 66 px target')
    else:
        for kind, fills, texts in (('itemlayout', 3, 1), ('focusedlayout', 2, 2)):
            layout = quality.find(kind)
            images = quality.findall(f"{kind}/control[@type='image']")
            labels = quality.findall(f"{kind}/control[@type='label']")
            if (layout is None or layout.get('height') != '66' or len(images) != fills or len(labels) != texts
                    or not all(face(c) for c in images + labels)
                    or not all(capsule(c.find('texture'), rim=i == 2) for i, c in enumerate(images))):
                errors.append(f'{name}: quality list 1300 {kind} must use centred 54 px capsules and labels')

    filters = window.find(".//control[@type='group']/control[@id='1400']/..")
    if (filters is None or filters.findtext('top') != '161' or filters.findtext('height') != '66'
            or len(filters.findall("control[@type='label']")) != 2
            or not all(face(c) for c in filters.findall("control[@type='label']"))):
        errors.append(f'{name}: align both filter labels with the 54 px capsule')
    buttons = [('1400', '6', '0')]  # Local to the filter group.
    if name == 'source_select.xml':
        buttons.append(('1500', '167', '161'))
    for control_id, top, hit_top in buttons:
        button = window.find(f".//control[@type='button'][@id='{control_id}']")
        hit = button.find('hitrect') if button is not None else None
        if (button is None or not face(button, top) or hit is None
                or (hit.get('y'), hit.get('h')) != (hit_top, '66')
                or (hit.get('x'), hit.get('w')) != (button.findtext('left'), button.findtext('width'))
                or not all(capsule(button.find(tag)) for tag in ('texturefocus', 'texturenofocus'))):
            errors.append(f'{name}: button {control_id} needs a 54 px capsule and a 66 px target')
    return errors


def validate_layout_and_typography_contracts(root: Path = ROOT) -> list[str]:
    """Verify key visual layout geometry, typography, and dialog contracts."""
    root = Path(root)
    skin = root / SKIN_REL
    skin_1080p = skin / '1080p'
    errors: list[str] = []

    # 1. Palette tokens
    colors = {c.get('name'): (c.text or '').strip() for c in _parse_xml(skin / 'colors/defaults.xml').iter('color')}
    for token in ('classic_panel', 'glass_blur', 'focus', 'on_focus', 'accent', 'ok', 'error', 'text', 'text2', 'page_title'):
        if token not in colors:
            errors.append(f'colors/defaults.xml: missing semantic token {token}')
    if colors.get('page_title') != 'FFCED1D8':
        errors.append(f'colors/defaults.xml: page_title expected FFCED1D8, got {colors.get("page_title")!r}')

    # 2. Control Center geometry & typography
    cc = _parse_xml(skin_1080p / 'DialogButtonMenu.xml')
    cc_group = cc.find(".//control[@id='9000']")
    if cc_group is None or (cc_group.findtext('left'), cc_group.findtext('top'), cc_group.findtext('width')) != ('1421', '52', '437'):
        errors.append('DialogButtonMenu.xml: Control Center cluster 9000 geometry drifted')
    if len(cc.findall(".//control[@type='button']")) != 11:
        errors.append('DialogButtonMenu.xml: expected 11 Control Center buttons')

    # 3. DialogKeyboard gates & modal frame
    kb_raw = (skin_1080p / 'DialogKeyboard.xml').read_text(encoding='utf-8')
    kb_tree = ET.fromstring(kb_raw)
    side = kb_tree.find(".//control[@id='9000']")
    actions = [] if side is None else [
        item.findtext("param[@name='id']") for item in side.findall("include[@content='KbSideButton']")]
    if (actions != ['300', '301', '512', '309'] or 'BobbiVoice.' in kb_raw
            or kb_tree.find(".//control[@id='310'][@type='radiobutton']") is None
            or kb_tree.find(".//control[@id='308']") is None or 'SendClick(10103,308)' not in kb_raw):
        errors.append('DialogKeyboard.xml: preserve Kodi confirm, cancel, clear, layout and password controls')
    for row_id in ('312', '8100', '8001', '8002', '8003', '8004'):
        row = kb_tree.find(f".//control[@id='{row_id}']")
        if row is None or row.findtext('onleft') != 'noop' or row.findtext('onright') != '9000':
            errors.append(f'DialogKeyboard.xml: control {row_id} must wire onleft=noop, onright=9000')
    dialogs_tree = _parse_xml(skin_1080p / 'Includes_Dialogs.xml')
    modal_textures = [
        (tex.text or '').strip()
        for tex in dialogs_tree.iter('texture')
        if tex.get('diffuse') == 'bobbi/glass/lg-modal-panel.png'
    ]
    faces = dialogs_tree.findall(".//include[@content='BobbiModalFace']")
    if len(faces) < 3 or modal_textures != ['bobbi/glass/glass-modal.png']:
        errors.append(f'Includes_Dialogs.xml: every lg-modal-panel texture must be bobbi/glass/glass-modal.png (got {modal_textures})')

    # 4. Includes_Views row & grid width contracts
    views_tree = _parse_xml(skin_1080p / 'Includes_Views.xml')
    # The source menu reserves more space for status than a regular file
    # listing. Focus must not move either column or cover the disclosure icon.
    for row_inc, title_width, status_left in (('MenuRow', 970, 1064), ('FileRow', 1194, 1300)):
        inc = views_tree.find(f"include[@name='{row_inc}']")
        labels = inc.findall(".//control[@type='label']") if inc is not None else []
        actual = [(label.findtext('left'), label.findtext('width')) for label in labels]
        expected = [('78', str(title_width))] * 2 + [(str(status_left), str(1696 - status_left))] * 2
        if actual != expected:
            errors.append(f'Includes_Views.xml: {row_inc} expected label positions and widths {expected}')

    # 5. Home hero / rail / SideNav performance & layout contracts
    home = _parse_xml(skin_1080p / 'Home.xml')
    vp = home.find(".//control[@id='9000']")
    if vp is None or (vp.findtext('top'), vp.findtext('height')) != ('580', '420'):
        errors.append('Home.xml: viewport 9000 geometry drifted')
    inc_home = _parse_xml(skin_1080p / 'Includes_Home.xml')
    for rail_inc in ('HomeRail', 'HomeRailWide'):
        lst = inc_home.find(f"include[@name='{rail_inc}']/definition/control/control[@type='list']")
        for layout in ('itemlayout', 'focusedlayout'):
            vis = lst.find(f'{layout}/control').findtext('visible') if lst is not None else None
            if vis != '$PARAM[vis] | $EXP[HomeBehindModal]':
                errors.append(f'Includes_Home.xml: {rail_inc}/{layout} missing $PARAM[vis] visibility gate')
    inc_root = _parse_xml(skin_1080p / 'Includes.xml')
    row_group = inc_root.find("include[@name='SideNavSpaceRow']/definition/control[@type='group']")
    gate = inc_root.findtext("expression[@name='HomeBehindModal']")
    if gate != 'Window.IsVisible(home) + System.HasVisibleModalDialog':
        errors.append('Includes.xml: Home backdrop requires visible Home and a modal')
    if row_group is None or row_group.findtext('visible') != 'ControlGroup(9700).HasFocus() | $EXP[HomeBehindModal]':
        errors.append('Includes.xml: SideNavSpaceRow must be gated on ControlGroup(9700).HasFocus()')

    rails_gen = _parse_xml(skin_1080p / 'Includes_HomeRails.generated.xml')
    hero_gen = _parse_xml(skin_1080p / 'Includes_HomeHero.generated.xml')
    rows = json.loads((root / 'ui/rails/home_rails.json').read_text(encoding='utf-8'))['rails']
    for var_name in ('StagePlot', 'StageTitlePrimary'):
        v = rails_gen.find(f"variable[@name='{var_name}']")
        if v is None or len(v) != len(rows):
            errors.append(f'Includes_HomeRails.generated.xml: {var_name} needs one branch per declared row')
    try:
        sizes = home_condition_sizes(rails_gen, hero_gen)
        if any('BobbiRailRank_' + str(row['control_id']) not in sizes for row in rows):
            errors.append('Home navigation: missing rank for a declared row')
        if not all(sizes.values()) or sum(sizes.values()) > 65_000:
            errors.append(f'Home navigation expanded condition budget exceeded or empty: {sizes}')
    except (KeyError, ValueError) as error:
        errors.append(f'Home navigation: {error}')

    # 6. Plugin dialog geometry contracts
    plugin_1080i = root / 'addons/plugin.video.bobbi/resources/skins/Default/1080i'
    ssd = _parse_xml(plugin_1080i / 'source_select_direct.xml')
    errors.extend(_source_capsule_errors('source_select_direct.xml', ssd))
    errors.extend(_source_capsule_errors('source_select.xml', _parse_xml(plugin_1080i / 'source_select.xml')))
    errors.extend(_source_capsule_errors('source_pack_select.xml', _parse_xml(plugin_1080i / 'source_pack_select.xml')))
    ssd_list = ssd.find(".//control[@id='1000']")
    ssd_w764 = [
        lbl for lbl in (ssd_list.iter('control') if ssd_list is not None else ())
        if lbl.get('type') == 'label' and lbl.findtext('left') == '80' and lbl.findtext('width') == '764'
    ]
    if len(ssd_w764) != 8:
        errors.append(f'source_select_direct.xml: expected 8 wide row labels with <width>764</width> (got {len(ssd_w764)})')

    cd = _parse_xml(plugin_1080i / 'customdialog.xml')
    coords = cd.find('coordinates')
    top_group = cd.find('controls/control')
    if (coords is None or (coords.findtext('width'), coords.findtext('height')) != ('1000', '520')
            or top_group is None or (top_group.findtext('width'), top_group.findtext('height')) != ('1000', '520')):
        errors.append('customdialog.xml: expected 1000x520 window coordinates and main group')
    if (cd.findtext('defaultcontrol') or '').strip() != '32503':
        errors.append('customdialog.xml: expected defaultcontrol 32503')

    ss = _parse_xml(plugin_1080i / 'search_status.xml')
    ss_modal = next(
        (tex for tex in ss.iter('texture') if tex.get('diffuse') == 'special://home/addons/skin.bobbi.cinema/media/bobbi/glass/lg-modal-panel.png'),
        None,
    )
    if ss_modal is None or ss_modal.get('colordiffuse') != 'FF50545C' or ss_modal.get('border') != '46':
        errors.append('search_status.xml: expected modal panel colordiffuse="FF50545C" border="46"')

    return errors


def validate_motion(root: Path = ROOT) -> list[str]:
    """Protect the measured baseline and the independently switchable timing trials."""
    skin = Path(root) / SKIN_REL / '1080p'
    includes = _parse_xml(skin / 'Includes.xml')
    home = _parse_xml(skin / 'Includes_Home.xml')
    errors = []
    reduced = 'Skin.HasSetting(BobbiReduceMotion)'
    normal = '!' + reduced

    def event(animation):
        return animation.get('type') or (animation.text or '').strip()

    for name, animations, entrance, delay, exit_time in (
        ('PageOpen', includes.findall("include[@name='PageOpen']/animation"), '150', '0', '100'),
        ('DialogBusy', _parse_xml(skin / 'DialogBusy.xml').findall('animation'), '200', '350', '120'),
    ):
        for kind, start, end, duration, wait, ease in (
            ('WindowOpen', '0', '100', entrance, delay, 'out'),
            ('WindowClose', '100', '0', exit_time, '0', 'in'),
        ):
            fades = [a for a in animations if event(a) == kind]
            if len(fades) != 1:
                errors.append(f'{name}: expected one {kind} animation, found {len(fades)}')
                continue
            fade = fades[0]
            if (fade.get('effect') != 'fade' or fade.get('condition') != normal
                    or (fade.get('start'), fade.get('end')) != (start, end)
                    or (fade.get('time'), fade.get('delay', '0')) != (duration, wait)
                    or fade.get('reversible', 'true') != 'true'
                    or (name == 'PageOpen' and (fade.get('tween'), fade.get('easing')) != ('cubic', ease))):
                errors.append(f'{name}: expected one motion-aware {kind} fade of {duration} ms, delay {wait} ms')
    for name in ('Home.xml', 'MyVideoNav.xml', 'Settings.xml', 'DialogVideoInfo.xml', 'Custom_1196_BobbiSearch.xml',
                 'Custom_1197_BobbiPersonal.xml', 'Custom_1198_BobbiAnime.xml', 'Custom_1199_HomeSection.xml'):
        page = _parse_xml(skin / name)
        refs = [inc for inc in page.iter('include') if (inc.get('content') or inc.text or '').strip() == 'PageOpen']
        if (len(refs) != 1 or refs[0] not in page or refs[0].get('condition')
                or any(event(a) in ('WindowOpen', 'WindowClose') for a in page.iter('animation'))):
            errors.append(f'{name}: apply PageOpen once to the entire window without extra transitions')

    for name, tag, moving, still, durations in (
        ('ListMotion', 'scrolltime', 'MotionListTravel', 'MotionListStill', ('88', '145')),
        ('ArtFade', 'fadetime', 'MotionArtBlend', 'MotionArtStill', ('110', '0')),
    ):
        branches = [(inc.get('condition'), (inc.text or '').strip())
                    for inc in includes.findall(f"include[@name='{name}']/include")]
        if (len(branches) != 2 or set(branches) != {(normal, moving), (reduced, still)}
                or includes.findtext(f"include[@name='{moving}']/{tag}") not in durations
                or includes.findtext(f"include[@name='{still}']/{tag}") != '0'):
            errors.append(f'{name}: expected {durations} ms and an instant reduced-motion branch')

    # A new alpha is a new backdrop for the blur. Keep the short glass
    # blend independent of runtime probe changes and of the classic fade.
    backdrop = includes.findall("include[@name='BackdropFade']/include")
    branches = {
        (normal + ' + $EXP[BobbiGlassEnabled]', 'MotionGlassBlend'): '150',
        (normal + ' + !$EXP[BobbiGlassEnabled]', 'MotionBackdropBlend'): '400',
        (reduced, 'MotionArtStill'): '0',
    }
    if (len(backdrop) != len(branches)
            or {(inc.get('condition'), (inc.text or '').strip()) for inc in backdrop} != branches.keys()
            or any(includes.findtext(f"include[@name='{name}']/fadetime") != duration
                   for (_, name), duration in branches.items())):
        errors.append('BackdropFade: expected 150 ms with glass, 400 ms classic and zero for reduced motion')

    def conditional(nodes, *terms):
        return next((node for node in nodes if event(node) == 'Conditional'
                     and {part.strip() for part in node.get('condition', '').split('+')} == set(terms)), ET.Element('missing'))

    offsets = home.findall("include[@name='HomeStageOffset']/definition/animation")
    moving = conditional(offsets, '$EXP[HomeStageOpen]', normal)
    still = conditional(offsets, '$EXP[HomeStageOpen]', reduced)
    if (len(offsets) != 2 or any(a.get('effect') != 'slide' or a.get('start') != '0,0'
                                 or a.get('end') != '0,$PARAM[y]' or a.get('delay', '0') != '0'
                                 for a in (moving, still))
            or (moving.get('time'), moving.get('tween'), moving.get('easing')) != ('180', 'cubic', 'out')
            or moving.get('reversible') != 'true' or still.get('time') != '0'):
        errors.append('HomeStageOffset: use a reversible 180 ms slide and the same instant reduced-motion offset')

    page = _parse_xml(skin / 'Home.xml')
    stage = "include[@name='HomeStage']/control[@id='9600']"
    if page.find("controls/include[.='HomeStage']") is None:
        errors.append('Home.xml: missing HomeStage')
    for group, y in (
        (page.find("controls/control[@id='9000']"), '137'),
        (home.find(stage + "/control/control[label='$VAR[StageTitlePrimary]']/.."), '80'),
        (home.find(stage + "/control/control[label='$VAR[StagePlot]']/.."), '52'),
        (home.find(stage + "/control[@id='9680']"), '132'),
        (home.find(stage + "/control/include[.='HomeDotsIndicator']/.."), '166'),
    ):
        shifts = group.findall("include[@content='HomeStageOffset']") if group is not None else []
        if len(shifts) != 1 or shifts[0].get('condition') or shifts[0].findtext("param[@name='y']") != y:
            errors.append(f'HomeStageOffset: missing or incorrect placement of the {y} px group')

    sidebar = includes.findall("include[@name='SideNav']//control[@id='9700']/animation")
    inset = home.findall("include[@name='HomeSidebarInset']/animation")
    focus = 'ControlGroup(9700).HasFocus()'
    side = '!Skin.HasSetting(BobbiNavTopBar)'
    hide = conditional(sidebar, '!' + focus, normal)
    move = conditional(inset, focus, side, normal)
    effects = {e.get('type'): e for e in hide.findall('effect')}
    slide = effects.get('slide', ET.Element('missing'))
    fade = effects.get('fade', ET.Element('missing'))
    timings = slide.get('time'), move.get('time'), fade.get('time')
    if (timings not in {('115', '125', '150'), ('180', '180', '150'), ('180', '180', '180')}
            or any(a.get('reversible') != 'true' for a in (hide, move)) or move.get('effect') != 'slide'):
        errors.append(f'SideNav/HomeSidebarInset: unexpected slide, content and fade timings {timings}')
    if (len(hide.findall('effect')) != 2 or slide.get('end') != '-420,0'
            or move.get('end') != '350,0' or fade.get('end') != '0'):
        errors.append('SideNav: keep the side rail and page offset moving in opposite directions')
    # In the synchronised trial the hide condition becomes false on entry.
    # Kodi runs its curve backwards while page content runs forwards.
    if timings[0] == '180' and any(effect.get('tween') != 'cubic' or effect.get('easing') != direction
                                    for effect, direction in ((slide, 'in'), (fade, 'in'), (move, 'out'))):
        errors.append('SideNav: match the reversed hide curve to the forward HomeSidebarInset curve')
    instant = conditional(inset, focus, side, reduced)
    hidden = conditional(sidebar, '!' + focus, reduced)
    if (instant.get('effect') != 'slide' or instant.get('end') != move.get('end') or instant.get('time') != '0'
            or hidden.find("effect[@type='fade'][@time='0'][@end='0']") is None):
        errors.append('SideNav: reduced motion must still hide the rail and offset its content instantly')

    # These instant transforms and a one-tick OnFocus deferral serve layout
    # and Kodi binding. They must also run with decorative motion disabled.
    views = _parse_xml(skin / 'Includes_Views.xml')
    panel = views.find("include[@name='DirectoryPanel']/control[@id='50']")
    animations = panel.findall('animation') if panel is not None else []
    if not any(event(a) == 'Focus' and a.get('effect') == 'fade' and a.get('delay') == '1'
               and a.get('time') == '0' and a.get('start') == a.get('end') == '100'
               and a.get('reversible') == 'false' and not a.get('condition') for a in animations):
        errors.append('DirectoryPanel: preserve the 1 ms OnFocus deferral at full opacity')
    for condition, zoom, offset in (('$EXP[LibraryShelf] + !$EXP[LibraryShelfWall]', '80', '0,-102'),
                                    ('$EXP[LibraryShelfWall]', '80,110', '0,-205')):
        changes = {a.get('effect'): a.get('end') for a in animations if event(a) == 'Conditional'
                   and a.get('condition') == condition and a.get('time') == '0'}
        if changes.get('zoom') != zoom or changes.get('slide') != offset:
            errors.append(f'DirectoryPanel: missing scale or offset compensation for {condition}')
    for name, owner in [('DirectoryPanel', panel), ('SideNav', includes.find(".//control[@id='9701']"))] + [
            (rail, home.find(f"include[@name='{rail}']//control[@type='list']"))
            for rail in ('HomeRail', 'HomeRailWide')]:
        if owner is None or not any((inc.text or '').strip() == 'ListMotion' for inc in owner.findall('include')):
            errors.append(f'{name}: expected a reachable ListMotion branch')
    return errors


def validate_font_hierarchy(root: Path = ROOT) -> list[str]:
    """Resolve actual text controls through Font.xml, including aliases such as Hero76."""
    skin = Path(root) / SKIN_REL / '1080p'
    sizes = {}
    errors = []
    for font in _parse_xml(skin / 'Font.xml').findall("fontset[@id='Default']/font"):
        name, size = font.findtext('name', '').strip(), font.findtext('size', '').strip()
        if not name or name in sizes or not size.isdecimal() or int(size) <= 0:
            errors.append(f'Font.xml: missing, duplicate or invalid default font {name!r}')
            continue
        sizes[name] = int(size)

    def check(role, controls, allowed):
        actual = [sizes.get(node.findtext('font', '').strip()) for node in controls]
        if not actual or len(set(actual)) != 1 or actual[0] not in allowed:
            errors.append(f'{role}: expected consistent rendered size in {allowed}, got {actual}')

    def labels(scope, text):
        return [node for node in scope.iter('control') if node.findtext('label') == text]

    includes = _parse_xml(skin / 'Includes.xml')
    home = _parse_xml(skin / 'Includes_Home.xml')
    detail = _parse_xml(skin / 'DialogVideoInfo.xml')
    settings = _parse_xml(skin / 'Settings.xml')
    check('Sidebar items', includes.findall("include[@name='SideNavSpaceRow']//control[@type='label']"), (23, 24))
    check('Home title', labels(home, '$VAR[StageTitlePrimary]'), (74,))
    check('Home synopsis', labels(home, '$VAR[StagePlot]'), (24,))
    for name in ('HomeRail', 'HomeRailWide'):
        row = home.find(f"include[@name='{name}']")
        check(name + ' heading', labels(row, '$PARAM[title]') if row is not None else [], (28,))
    check('Settings page title', [node for node in labels(settings, '$LOCALIZE[31533]')
                                  if node.findtext('textcolor') == 'page_title'], (50,))
    titles = labels(detail, '$VAR[TitlePrimary]')
    if len(titles) != 2:
        errors.append('Detail title: expected exactly one standard and one wide headline')
    for wide, size in ((False, 74), (True, 50)):
        condition = ('String.IsEmpty(ListItem.Art(clearlogo)) + ' + ('!' if wide else '')
                     + 'String.IsEmpty(ListItem.Property(Bobbi.Title.Wide))')
        check('Detail title' + (' (wide)' if wide else ''),
              [title for title in titles if title.findtext('visible') == condition], (size,))
    check('Detail facts', labels(detail, '$VAR[DetailFacts]'), (23, 24))
    check('Detail synopsis', detail.findall(".//control[@type='textbox'][@id='4']"), (26, 29))
    return errors


def validate_ui_sounds(root: Path = ROOT) -> list[str]:
    """Check Kodi action resources. Theme ownership, readback and audibility need separate evidence."""
    theme = 'resource.uisounds.bobbi-modern'
    addon = Path(root) / 'addons' / theme
    resources = addon / 'resources'
    errors = []
    try:
        manifest = _parse_xml(addon / 'addon.xml')
        sounds = _parse_xml(resources / 'sounds.xml')
    except (OSError, ET.ParseError) as exc:
        return [f'{theme}: unreadable sound resource manifest: {exc}']
    if manifest.get('id') != theme or manifest.find("extension[@point='kodi.resource.uisounds']") is None:
        errors.append(f'{theme}: missing Kodi UI sound extension')
    actions = {}
    for action in sounds.findall('actions/action'):
        name = action.findtext('name', '').strip().lower()
        if name in actions:
            errors.append(f'{theme}: duplicate action {name!r}')
        actions[name] = action.findtext('file', '').strip()
    for name in ('left', 'right', 'up', 'down', 'select', 'previousmenu', 'parentdir', 'volumeup', 'volumedown'):
        if not actions.get(name):
            errors.append(f'{theme}: missing sound for {name}')
    files = set(actions.values())
    files.update((item.text or '').strip() for window in sounds.findall('windows/window')
                 for item in window if item.tag in ('activate', 'deactivate'))
    for file in sorted(files):
        path = resources / file
        if not re.fullmatch(r'[\w.-]+\.wav', file, re.I) or path.is_symlink():
            errors.append(f'{theme}: invalid sound path {file!r}')
            continue
        try:
            with wave.open(str(path), 'rb') as wav:
                data = wav.readframes(wav.getnframes())
                silence = b'\x80' if wav.getsampwidth() == 1 else b'\x00'
                if len(data) != wav.getnframes() * wav.getnchannels() * wav.getsampwidth() or not data.strip(silence):
                    errors.append(f'{theme}: empty, silent or truncated sound {file}')
        except (OSError, wave.Error, EOFError) as exc:
            errors.append(f'{theme}: unreadable sound {file}: {exc}')
    return errors


def validate_sound_choices(root: Path = ROOT) -> list[str]:
    """The skin may offer a choice. Loading a window or focusing a row must never make it."""
    skin = Path(root) / SKIN_REL / '1080p'
    setup = Path(root) / 'addons/script.bobbi.setup/resources'
    handler = Path(root) / 'addons/script.module.bobbi.platform/lib/bobbi_platform/sound_theme.py'
    errors = []
    choices = {'ui_sound_volume': [], 'ui_sound_theme': []}
    command = re.compile(r'RunScript\(\s*script\.bobbi\.setup\s*,\s*(ui_sound_theme|ui_sound_volume)\s*(,.*?)?\)', re.I)
    for folder in (skin, *(Path(root) / rel for rel in PLUGIN_SKIN_DIRS)):
        for path in sorted(folder.glob('*.xml')):
            doc = _parse_xml(path)
            items = doc.findall(".//control[@id='9010']/content/item") if path == skin / 'Settings.xml' else []
            clicks = {node: item for item in items for node in item.findall('onclick')}
            for node in doc.iter():
                if not node.tag.startswith('on'):
                    continue
                call = command.fullmatch((node.text or '').strip())
                if call is None:
                    continue
                name = call[1].lower()
                if node not in clicks or call[2]:
                    errors.append(f'{path.name}: {name} requires an explicit Settings click without preset arguments')
                else:
                    choices[name].append(clicks[node])

    # CE2261 and a full sound-theme rollback have just the volume dialog.
    # Reject a partial rollout even when the new Settings row itself is missing.
    locales = {}
    for lang in ('en_gb', 'zh_cn'):
        path = setup / f'language/resource.language.{lang}/strings.po'
        raw = path.read_text(encoding='utf-8')
        locales[lang] = {int(key): (translated if lang == 'zh_cn' else original).strip()
                         for key, original, translated in re.findall(
                             r'^msgctxt\s+"#(321\d\d)"\s+msgid\s+"([^"]*)"\s+msgstr\s+"([^"]*)"', raw, re.M)}
    theme_ids = set(range(32117, 32126))
    theme = handler.is_file() or bool(choices['ui_sound_theme']) or any(theme_ids.intersection(v) for v in locales.values())
    actions = {'ui_sound_volume': 31926}
    if theme:
        actions['ui_sound_theme'] = 31925
        if not handler.is_file():
            errors.append('Missing sound theme handler for the interactive choice')
        for lang, labels in locales.items():
            if (not all(labels.get(key) for key in theme_ids) or labels.get(32119) == labels.get(32120)
                    or labels.get(32124) == labels.get(32125)):
                errors.append(f'{lang}: provide distinct choices to keep, select and restore UI sounds')

    for name, code in actions.items():
        items = choices[name]
        if (len(items) != 1 or items[0].findtext('label') != f'$LOCALIZE[{code}]'
                or items[0].findtext('visible') != 'String.IsEqual(Container(9000).ListItem.Property(cat),language_display)'):
            errors.append(f'Settings.xml: expected one labelled and reachable {name} option')
    panel = _parse_xml(setup / 'skins/Default/1080i/ui-sound-volume.xml')
    progress = panel.find(".//control[@id='6103'][@type='progress']")
    if (progress is None or progress.findtext('width') != panel.findtext(".//control[@id='6101']/width")
            or progress.findtext('texturebg') != progress.findtext('midtexture') or not progress.findtext('midtexture')
            or any(progress.findtext(side) for side in ('lefttexture', 'righttexture'))
            or ((theme or progress.find('reveal') is not None) and progress.findtext('reveal') != 'true')):
        errors.append('ui-sound-volume.xml: reveal the full track with zero fill at mute')
    return errors


def validate_glass_tags_and_optin(root: Path = ROOT) -> list[str]:
    """Validate every BOBILG 16x4 LSB PNG CRC-8, shared dialog textures and BobbiGlassEnabled gating."""
    root = Path(root)
    skin_glass = root / SKIN_REL / 'media/bobbi/glass'
    errors: list[str] = []

    lg_pngs = sorted(skin_glass.glob('lg-*.png'))
    if len(lg_pngs) < 19:
        errors.append(f'Expected >=19 lg-*.png tags, found {len(lg_pngs)}')
    for png in lg_pngs:
        raw = png.read_bytes()
        try:
            decode_bobilg_png(raw, png.name)
        except ValueError as exc:
            errors.append(str(exc))

    dialogs = root / PLUGIN_SKIN_DIRS[0]
    if any((dialogs.parent / 'media').rglob('*.png')):
        errors.append('Unexpected duplicate plugin texture tree')
    prefix = 'special://home/addons/skin.bobbi.cinema/media/'
    for path in dialogs.glob('*.xml'):
        for node in _parse_xml(path).iter():
            for texture in ((node.text or '').strip(), node.get('diffuse', '')):
                if not texture.lower().endswith(('.png', '.jpg')):
                    continue
                rel = texture.removeprefix(prefix)
                if (not texture.startswith(prefix) or not rel.startswith('bobbi/') or '..' in Path(rel).parts
                        or not (root / SKIN_REL / 'media' / rel).is_file()):
                    errors.append(f'{path.name}: invalid shared dialog texture {texture}')

    vars_tree = _parse_xml(root / SKIN_REL / '1080p/Variables.xml')
    enabled_expr = (vars_tree.findtext("expression[@name='BobbiGlassEnabled']") or '').strip()
    if enabled_expr != '[Skin.HasSetting(BobbiLiquidGlassEnabled) | Skin.HasSetting(BobbiLiquidGlassAuto)]':
        errors.append(f'Variables.xml: BobbiGlassEnabled must stay opt-in/auto gated (got {enabled_expr!r})')
    capture_expr = (vars_tree.findtext("expression[@name='BobbiGlassCapture']") or '').strip()
    if '$EXP[BobbiGlassEnabled]' not in capture_expr or 'Bobbi.Glass.DrawMode' not in capture_expr:
        errors.append('Variables.xml: BobbiGlassCapture must require $EXP[BobbiGlassEnabled] and DrawMode')

    for folder in (root / SKIN_REL / '1080p', root / 'addons/plugin.video.bobbi/resources/skins/Default/1080i'):
        for xml_path in sorted(folder.glob('*.xml')):
            for ctrl in _parse_xml(xml_path).iter('control'):
                for tex in ctrl.findall('texture'):
                    if 'lg-barrier-' not in (tex.text or ''):
                        continue
                    cond = ctrl.findtext('visible') or ''
                    if tex.text.endswith('/lg-barrier-cc-backdrop.png'):
                        if cond != '!$EXP[BobbiGlassCapture]':
                            errors.append(f'{xml_path.name}: cc-backdrop barrier must gate on !$EXP[BobbiGlassCapture]')
                    elif tex.text == 'bobbi/glass/lg-barrier-modal.png':
                        if cond != '$EXP[BobbiModalGlass]':
                            errors.append('Modal capture must respect background video')
                    elif '$EXP[BobbiGlassCapture]' not in cond and not (
                        'Bobbi.Glass.DrawMode' in cond and ',probe)' in cond and ',live)' in cond
                    ):
                        errors.append(f'{xml_path.name}: barrier {tex.text} missing glass capture gate')
    return errors


def validate_bilingual_localization(root: Path = ROOT) -> list[str]:
    """Validate dual-language $LOCALIZE[31xxx/32xxx] coverage across zh_cn and en_gb."""
    root = Path(root)
    skin = root / SKIN_REL
    errors: list[str] = []
    locales: dict[str, dict[int, str]] = {}
    for locale in ('zh_cn', 'en_gb'):
        po_path = skin / 'language' / f'resource.language.{locale}' / 'strings.po'
        if not po_path.is_file():
            errors.append(f'Missing skin strings.po for {locale}')
            continue
        raw = po_path.read_text(encoding='utf-8')
        keys = [int(k) for k in re.findall(r'^msgctxt\s+"#(\d+)"', raw, re.M)]
        if len(keys) != len(set(keys)):
            errors.append(f'Duplicate msgctxt IDs in {locale} strings.po')
        entries: dict[int, str] = {}
        for m in re.finditer(
            r'msgctxt\s+"#(\d+)"\s+msgid\s+"((?:[^"\\]|\\.)*)"\s+msgstr\s+"((?:[^"\\]|\\.)*)"',
            raw,
        ):
            cid = int(m.group(1))
            entries[cid] = m.group(3) if m.group(3) else m.group(2)
        locales[locale] = entries

    if len(locales) == 2:
        zh_keys, en_keys = set(locales['zh_cn']), set(locales['en_gb'])
        if zh_keys != en_keys:
            errors.append(f'zh_cn/en_gb PO key mismatch: only_zh={sorted(zh_keys - en_keys)[:5]} only_en={sorted(en_keys - zh_keys)[:5]}')
        cjk_leaks = [
            cid for cid, val in locales['en_gb'].items()
            if 31000 <= cid <= 31999 and re.search(r'[\u4e00-\u9fff]', val)
        ]
        if cjk_leaks:
            errors.append(f'CJK characters leaked into en_gb strings.po IDs: {cjk_leaks[:10]}')
        for xml_path in sorted((skin / '1080p').glob('*.xml')):
            raw = xml_path.read_text(encoding='utf-8')
            # A local bundle scan does not populate Kodi's add-on string cache.
            if re.search(r'\$ADDON\[[^\s\]]*\.bobbi(?:\.|\s)', raw):
                errors.append(f'{xml_path.name}: use a skin $LOCALIZE key for Bobbi labels')
            for sid in re.findall(r'\$LOCALIZE\[(3[12]\d{3})\b', raw):
                cid = int(sid)
                if cid not in zh_keys or cid not in en_keys:
                    errors.append(f'{xml_path.name}: missing $LOCALIZE[{cid}] in zh_cn/en_gb')
    return errors


def validate_semantics(root: Path = ROOT) -> list[str]:
    """Run all semantic appearance contract validators."""
    errors: list[str] = []
    errors.extend(validate_xml_integrity(root))
    errors.extend(validate_focus_graph(root))
    errors.extend(validate_layout_and_typography_contracts(root))
    errors.extend(validate_font_hierarchy(root))
    errors.extend(validate_motion(root))
    errors.extend(validate_ui_sounds(root))
    errors.extend(validate_sound_choices(root))
    errors.extend(validate_glass_tags_and_optin(root))
    errors.extend(validate_bilingual_localization(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--record', action='store_true', help='Record reviewed binary PNG artwork manifest')
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--snapshot', type=Path, default=None)
    parser.add_argument('--assets-only', action='store_true', help='Skip semantic XML checks and check PNG assets only')
    args = parser.parse_args(argv)
    target = args.snapshot or args.root / SNAPSHOT
    actual = capture(args.root)
    if args.record:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({'schema': 2, 'kind': 'visual-png-assets', 'files': actual}, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8', newline='\n',
        )
        print('Recorded', len(actual), 'PNG artwork files in', target)
        return 0
    failed = False
    if not args.assets_only:
        sem_errors = validate_semantics(args.root)
        for err in sem_errors:
            print('SEMANTIC:', err)
        if sem_errors:
            failed = True
    different = changes(load(target), actual)
    for name, reason in different.items():
        print(reason, name)
    if different:
        print('Review these PNG files, then record intended artwork changes with --record.')
        failed = True
    if failed:
        return 1
    if not args.assets_only:
        print('Semantic contracts passed')
    print(len(actual), 'PNG artwork assets match')
    return 0


if __name__ == '__main__':
    sys.exit(main())
