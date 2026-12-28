"""Check real skin windows and transitive include references, not unused legacy stubs."""
from collections import defaultdict
from pathlib import Path
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def active_markup():
    documents = {p.name: ET.parse(p).getroot() for p in SKIN.glob('*.xml')}
    loaded, pending = set(), ['Includes.xml']
    pending.extend(inc.get('file') for doc in documents.values() if doc.tag == 'window'
                   for inc in doc.iter('include') if inc.get('file'))
    definitions = defaultdict(list)
    while pending:
        name = pending.pop()
        if name in loaded:
            continue
        loaded.add(name)
        for child in documents[name].findall('include'):
            if child.get('file'):
                pending.append(child.get('file'))
            elif child.get('name'):
                definitions[child.get('name')].append((name, child))

    pending = [(name, None, root) for name, root in documents.items() if root.tag == 'window']
    seen = set()
    while pending:
        path, name, node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield path, name, node
        for item in node.iter('include'):
            ref = item.get('content') or (item.text or '').strip()
            pending.extend((file, ref, child) for file, child in definitions.get(ref, ()))


def test_all_reachable_effects_and_list_artwork_timings_share_motion_policy():
    missed = []
    for path, name, node in active_markup():
        for animation in node.iter('animation'):
            if name == 'LGProbePulse':
                # A one-pixel capture marker submits the handshake, even when
                # all visible motion is disabled. It stops after qualification.
                assert animation.get('condition') == 'String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),probe)'
                continue
            if any(part.get('time') not in (None, '0') for part in animation.iter()):
                if 'Skin.HasSetting(BobbiReduceMotion)' not in animation.get('condition', ''):
                    missed.append((path, name, 'animation'))
        for tag, owner in [('scrolltime', 'MotionListTravel'), ('fadetime', 'MotionArtBlend')]:
            if name != owner and any((part.text or '').strip() != '0' for part in node.iter(tag)):
                missed.append((path, name, tag))
    # Textbox auto-reading, image display duration and instant state offsets
    # are not decorative transition lengths; disabling them can hide content.
    assert not missed, missed


def test_page_and_busy_transitions_do_not_hold_back_or_replay_a_half_open_window():
    includes = ET.parse(SKIN / 'Includes.xml')
    for scope in (includes.find("include[@name='PageOpen']"), ET.parse(SKIN / 'DialogBusy.xml').getroot()):
        entrances = [n for n in scope.findall('animation') if (n.text or '').strip() == 'WindowOpen']
        assert len(entrances) == 1
        assert entrances[0].get('reversible') == 'false'
        assert 'BobbiReduceMotion' in entrances[0].get('condition')
        assert not any((n.get('type') or (n.text or '').strip()) == 'WindowClose' for n in scope.iter('animation'))


def test_sidebar_and_home_content_slide_together_and_reduce_motion_is_instant():
    sidebar = ET.parse(SKIN / 'Includes.xml').find(".//control[@id='9700']")
    content = ET.parse(SKIN / 'Includes_Home.xml').find("include[@name='HomeSidebarInset']")
    outgoing, hidden = sidebar.findall('animation')
    shift, still = content.findall('animation')
    slide = outgoing.find("effect[@type='slide']")
    fade = outgoing.find("effect[@type='fade']")
    # Kodi reverses elapsed time for the condition that becomes false.
    focus = 'ControlGroup(9700).HasFocus()'
    assert outgoing.get('condition').startswith('!' + focus)
    assert shift.get('condition').startswith(focus)
    assert outgoing.get('reversible') == shift.get('reversible') == 'true'
    assert slide.get('tween') == shift.get('tween') == fade.get('tween') == 'cubic'
    assert slide.get('easing') == fade.get('easing') == 'in'
    assert shift.get('easing') == 'out'
    assert int(slide.get('time')) == int(shift.get('time')) > 0
    assert int(fade.get('time')) <= int(slide.get('time'))
    assert hidden.find('effect').get('time') == still.get('time') == '0'
    assert still.get('end') == shift.get('end')
