"""Every stock window must work when it is the first one opened in this skin."""
from collections import defaultdict
from pathlib import Path
import re
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
LOCAL = {f'Includes_{name}.xml' for name in ('PVR', 'Weather', 'Controllers', 'MusicInfo')}


def references(node):
    result = set()
    for inc in node.iter('include'):
        name = inc.get('content') or (inc.text or '').strip()
        if name:
            result.add(('include', name))
    for kind, name in re.findall(r'\$(?:ESC)?(VAR|EXP)\[([^,\]]+)', ET.tostring(node, encoding='unicode')):
        result.add(('variable' if kind == 'VAR' else 'expression', name))
    return result


def test_cold_window_closures_do_not_borrow_definitions_from_other_windows():
    docs = {p.name: ET.parse(p).getroot() for p in SKIN.glob('*.xml')}
    windows = {name: tree for name, tree in docs.items() if tree.tag == 'window'}
    assert {'AddonBrowser.xml', 'LoginScreen.xml', 'Pointer.xml', 'MyWeather.xml', 'DialogVideoInfo.xml',
            'DialogGameControllers.xml', 'DialogMusicInfo.xml', 'MyPVRGuide.xml'} <= windows.keys()
    assert 'custom_1118_addoninfo.xml' not in docs
    definitions = defaultdict(dict)
    for file, root in docs.items():
        if root.tag == 'includes':
            for child in root:
                if child.tag in ('include', 'variable', 'expression') and child.get('name'):
                    definitions[file][child.tag, child.get('name')] = references(child)

    def files(seeds):
        remaining = list(seeds)
        found = set()
        while remaining:
            name = remaining.pop()
            if name not in found:
                found.add(name)
                remaining.extend(n.get('file') for n in docs[name].iter('include') if n.get('file'))
        return found

    global_files = files(['Includes.xml'])
    assert LOCAL.isdisjoint(global_files)
    assert (SKIN / 'Includes_Compatibility.xml').stat().st_size < 90_000
    used = set()
    for name, root in windows.items():
        live = files([name]) | global_files
        scope = {k: v for file in live for k, v in definitions[file].items()}
        pending = references(root)
        seen = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            assert key in scope, (name, key)
            seen.add(key)
            pending.update(scope[key])
        used.update(seen)
        if name in ('Home.xml', 'DialogVideoInfo.xml', 'AddonBrowser.xml', 'LoginScreen.xml', 'Pointer.xml'):
            assert LOCAL.isdisjoint(live)
    for file in LOCAL | {'Includes_Compatibility.xml'}:
        assert definitions[file] and not definitions[file].keys() - used, file


def test_cinema_and_legacy_skin_have_no_retired_person_lookup_or_music_self_hiding_layers():
    for name in ('Includes_Compatibility.xml', 'DialogVideoInfo.xml', 'Includes_Views.xml', 'Custom_1142_OSD_Cast.xml'):
        raw = (SKIN / name).read_text(encoding='utf-8')
        assert 'script.embuary.info' not in raw and 'Path_OSD_Cast' not in raw
    lyrics = (SKIN / 'script-cu-lrclyrics-main.xml').read_text(encoding='utf-8')
    assert '!Window.IsVisible(script-cu-lrclyrics-main.xml)' not in lyrics
    assert ET.fromstring(lyrics).find(".//control[@id='110']") is not None
