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
        for tag, owners in [('scrolltime', ('MotionListTravel',)),
                            ('fadetime', ('MotionArtBlend', 'MotionBackdropBlend', 'MotionGlassBlend'))]:
            if name not in owners and any((part.text or '').strip() != '0' for part in node.iter(tag)):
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


def test_browsing_windows_cover_the_active_video_plane_before_drawing_their_artwork():
    includes = ET.parse(SKIN / 'Includes.xml')
    group = includes.find("include[@name='Background_Video_Offscreen']/control[@type='group']")
    assert group is not None
    assert group.findtext('visible') == 'Player.HasVideo + !Window.IsVisible(fullscreenvideo)'
    video, black = group.findall('control')
    assert (video.get('type'), black.get('type')) == ('videowindow', 'image')
    for item in (video, black):
        assert [item.findtext(k) for k in ('left', 'top', 'width', 'height')] == ['0', '0', '1920', '1080']
        assert item.find('visible') is None
    assert black.findtext('texture') == 'bobbi/white.png'
    assert black.find('texture').get('colordiffuse') == 'FF000000'
    assert group.find('.//animation') is None
    # Kodi sends clicks on uncovered areas to the video control by default.
    hit = video.find('hitrect')
    assert int(hit.get('x')) + int(hit.get('w')) <= 0
    layer = includes.find("include[@name='BackgroundVideoLayer']")
    assert layer.findtext('include') == 'Background_Video_Offscreen'
    assert layer.findtext("control[include='Canvas']/visible") == '!Player.HasVideo'
    owners = {}
    for path in SKIN.glob('*.xml'):
        window = ET.parse(path).getroot()
        if window.tag != 'window':
            continue
        links = [n for n in window.iter('include')
                 if n.text in ('BackgroundVideoLayer', 'Background_Video_Offscreen')]
        if links:
            assert links == [window.find('controls/include')]
            assert not links[0].attrib and window.find(".//control[@type='videowindow']") is None
            assert window.find("controls/include[.='Canvas']") is None
            owners[path.stem] = links[0].text
    assert {k for k, v in owners.items() if v == 'BackgroundVideoLayer'} == {
        'Home', 'MyVideoNav', 'Custom_1195_AM6BStreamingHub', 'Custom_1196_BobbiSearch', 'Custom_1198_BobbiAnime'}
    assert {k for k, v in owners.items() if v == 'Background_Video_Offscreen'} == {
        'Settings', 'Custom_1197_BobbiPersonal', 'Custom_1199_HomeSection'}


def test_home_yields_its_capture_after_opaque_detail_opens_without_unmounting_rows():
    home = ET.parse(SKIN/'Home.xml')
    stage = ET.parse(SKIN/'Includes_Home.xml')
    directory = ET.parse(SKIN/'MyVideoNav.xml')
    effect, reduced = ET.parse(SKIN/'Includes.xml').findall("include[@name='CoveredByDetail']/animation")[:2]
    duration = ET.parse(SKIN/'Includes.xml').find("include[@name='PageOpen']/animation[.='WindowOpen']")
    assert effect.text == 'Conditional' and effect.get('condition') == 'Window.IsActive(movieinformation) + !Skin.HasSetting(BobbiReduceMotion)'
    assert reduced.get('condition') == 'Window.IsActive(movieinformation) + Skin.HasSetting(BobbiReduceMotion)'
    assert reduced.get('time') == '0' and reduced.get('reversible') == 'false'
    assert effect.get('reversible') == 'false' and int(effect.get('delay')) >= int(duration.get('time'))
    assert (effect.get('effect'), effect.get('start'), effect.get('end')) == ('fade', '100', '0')
    for body in (stage.find(".//control[@id='9600']"), home.find(".//control[@id='9000']"),
                 home.find("controls/control/include[@content='TopBar']/.."),
                 directory.find("controls/control[@id='500']"),
                 directory.find("controls/control/include[.='DirectoryHeader']/.."),
                 directory.find("controls/control/include[@content='TopBar']/..")):
        assert body.find("include[.='CoveredByDetail']") is not None
        assert body.find('visible') is None


def test_source_picker_cover_requires_the_active_bobbi_xml_and_an_opaque_canvas():
    includes = ET.parse(SKIN/'Includes.xml')
    identity = includes.findtext("expression[@name='BobbiSourcePicker']")
    folder = '/addons/plugin.video.bobbi/resources/skins/Default/1080i/'
    names = ('source_select.xml', 'source_select_direct.xml')
    for number in (13001, 13000):
        paths = ' | '.join(f'String.EndsWith(Window({number}).Property(xmlfile),{folder}{name})'
                           for name in names)
        assert f'[Window.IsActive({number}) + [{paths}]]' in identity
    fade, reduced = includes.findall("include[@name='CoveredByDetail']/animation")[2:]
    assert fade.get('condition') == '$EXP[BobbiSourcePicker] + !Skin.HasSetting(BobbiReduceMotion)'
    assert reduced.get('condition') == '$EXP[BobbiSourcePicker] + Skin.HasSetting(BobbiReduceMotion)'
    assert reduced.get('time') == '0' and not reduced.get('delay')
    for effect in (fade, reduced):
        assert effect.text == 'Conditional' and effect.get('reversible') == 'false'
        assert (effect.get('effect'), effect.get('start'), effect.get('end')) == ('fade', '100', '0')
    for name in names:
        picker = ET.parse(SKIN.parents[2] / folder.lstrip('/') / name)
        opening = picker.find("animation[.='WindowOpen']")
        assert int(fade.get('delay')) >= int(opening.get('time')) + int(opening.get('delay', 0))
        canvas = picker.find('controls/control')
        assert canvas.findtext('texture').endswith('/skin.bobbi.cinema/media/bobbi/glass/settings-bg.png')
        assert not canvas.find('texture').attrib and canvas.find('visible') is None
        assert [canvas.findtext(k) for k in ('left', 'top', 'width', 'height')] == ['0', '0', '1920', '1080']


def test_long_fade_belongs_only_to_the_full_size_backdrops():
    owners = [
        (ET.parse(SKIN / 'Includes_Home.xml').find("include[@name='HomeStage']"), 1),
        (ET.parse(SKIN / 'Includes_Views.xml').find("include[@name='DirectoryHeader']"), 4),
        (ET.parse(SKIN / 'DialogVideoInfo.xml').getroot(), 1),
    ]
    for owner, count in owners:
        art = [n for n in owner.iter('control') if n.find("texture[@background='true']") is not None
               and n.findtext('width') == '1920' and n.findtext('height') == '1080']
        assert len(art) == count
        assert all(n.findtext('include') == 'BackdropFade' for n in art)
    assert sum(len(node.findall(".//include[.='BackdropFade']")) for _, _, node in active_markup()) == 6


def test_background_video_focus_settles_early_and_respects_reduced_motion():
    focus = ET.parse(SKIN / 'Includes.xml').findall("include[@name='Lift']/definition/animation")
    assert sorted((a.get('condition'), int(a.get('time'))) for a in focus) == [
        ('!Skin.HasSetting(BobbiReduceMotion) + !Player.HasVideo', 150),
        ('!Skin.HasSetting(BobbiReduceMotion) + Player.HasVideo', 48),
    ]
    assert all(a.text == 'Focus' and a.get('reversible') == 'true' for a in focus)
