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


def test_page_and_busy_dismissal_respect_reduced_motion_and_keep_the_busy_debounce():
    includes = ET.parse(SKIN / 'Includes.xml')
    for scope, opening, delay, closing in (
        (includes.find("include[@name='PageOpen']"), '150', '0', '100'),
        (ET.parse(SKIN / 'DialogBusy.xml').getroot(), '200', '350', '120'),
    ):
        assert {(n.text, n.get('time'), n.get('delay', '0')) for n in scope.findall('animation')} == {
            ('WindowOpen', opening, delay), ('WindowClose', closing, '0')}
        assert all(n.get('condition') == '!Skin.HasSetting(BobbiReduceMotion)' for n in scope.findall('animation'))


def test_dialog_backdrops_do_not_extend_the_foreground_dismissal():
    includes = ET.parse(SKIN / 'Includes.xml')
    entrance, = includes.findall("include[@name='DialogBackdropOpen']/animation")
    assert entrance.text == 'WindowOpen' and entrance.get('reversible') == 'false'
    assert entrance.get('condition') == '!Skin.HasSetting(BobbiReduceMotion)'
    for owner, count in ((includes.find("include[@name='DialogScrim']"), 2),
                         (ET.parse(SKIN / 'DialogButtonMenu.xml').getroot(), 1)):
        assert len(owner.findall(".//include[.='DialogBackdropOpen']")) == count
        assert owner.find(".//include[.='PageOpen']") is None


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


def test_browsing_windows_keep_a_single_native_video_layer_without_forcing_gui_redraw():
    includes = ET.parse(SKIN / 'Includes.xml')
    control = includes.find("include[@name='BackgroundVideoLayer']/control")
    assert control is not None and control.attrib == {'type': 'videowindow'}
    assert control.findtext('visible') == 'false'
    assert not any(tag in ('animation', 'onclick', 'onfocus') for tag in (n.tag for n in control.iter()))
    # Kodi calls RenderEx only on the active primary window. Sharing this
    # control through Canvas would also place it on unrelated surfaces.
    owners = set()
    for path in SKIN.glob('*.xml'):
        window = ET.parse(path).getroot()
        links = window.findall(".//include[.='BackgroundVideoLayer']")
        if links:
            assert links == [window.find('controls/include')]
            assert not links[0].attrib and window.find(".//control[@type='videowindow']") is None
            owners.add(path.stem)
    assert owners == {'Home', 'MyVideoNav', 'Settings', 'Custom_1195_AM6BStreamingHub',
                      'Custom_1196_BobbiSearch', 'Custom_1197_BobbiPersonal',
                      'Custom_1198_BobbiAnime', 'Custom_1199_HomeSection'}


def test_background_video_focus_settles_early_and_respects_reduced_motion():
    focus = ET.parse(SKIN / 'Includes.xml').findall("include[@name='Lift']/definition/animation")
    assert sorted((a.get('condition'), int(a.get('time'))) for a in focus) == [
        ('!Skin.HasSetting(BobbiReduceMotion) + !Player.HasVideo', 150),
        ('!Skin.HasSetting(BobbiReduceMotion) + Player.HasVideo', 48),
    ]
    assert all(a.text == 'Focus' and a.get('reversible') == 'true' for a in focus)
