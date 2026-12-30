"""Living-room layout checks, in the skin's 1920×1080 design coordinates.

References: the tvOS chapters of Apple's HIG Layout, Accessibility, Materials
and Focus and selection. These are measurable bounds for our Kodi adaptation,
not a certification of an Apple framework or pixel identity on physical TVs.
"""
from itertools import combinations
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ADDONS = Path(__file__).resolve().parents[1]/'addons'
SKIN = ADDONS/'skin.bobbi.cinema/1080p'
PICKERS = ADDONS/'plugin.video.bobbi/resources/skins/Default/1080i'
SOURCE = ADDONS/'script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml'
LEFT, TOP, RIGHT, BOTTOM = 80, 60, 1840, 1020


def test_addon_action_list_reserves_the_opaque_white_pill_for_focus():
    panel = ET.parse(SKIN/'DialogAddonInfo.xml')
    controls = panel.findall(".//control[@id='9000']/control")
    assert {c.get('id') for c in controls} == {'6', '7', '8', '9', '10', '11', '12', '13', '14'}
    assert all(c.findtext('include') == 'AddonInfoAction' and c.findtext('label') for c in controls)
    style = ET.parse(SKIN/'Includes_Dialogs.xml').find("include[@name='AddonInfoAction']")
    assert style.find('texturenofocus').get('colordiffuse') == '1CFFFFFF'
    assert style.findtext('textcolor') == 'FFF5F5F7' and style.findtext('focusedcolor') == 'FF1D1D1F'
    assert style.findtext('texturefocus') == style.findtext('texturenofocus')


def control(root, control_id):
    item = root.find(f".//control[@id='{control_id}']")
    assert item is not None, control_id
    return item


def bounds(item, origin=(0, 0), *, target=False):
    x, y = origin
    hit = item.find('hitrect') if target else None
    if hit is not None:
        left, top, w, h = [int(hit.get(k)) for k in ('x', 'y', 'w', 'h')]
    else:
        left, top, w, h = [int(item.findtext(k, '0')) for k in ('left', 'top', 'width', 'height')]
    return x+left, y+top, x+left+w, y+top+h


def within(frame, minimum=0):
    x, y, right, bottom = frame
    assert LEFT <= x < right <= RIGHT and TOP <= y < bottom <= BOTTOM, frame
    assert min(right-x, bottom-y) >= minimum, frame


def separate(rectangles):
    for a, b in combinations(rectangles, 2):
        assert a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3], (a,b)


def test_legible_typescale_within_original_arm_face_budget():
    fonts = list(ET.parse(SKIN/'Font.xml').iter('font'))
    sizes = {f.findtext('name'):int(f.findtext('size')) for f in fonts}
    # The noninteractive rating lives inside the original 26px high outline.
    assert sizes.pop('HomeRating17') == 17
    assert min(sizes.values()) >= 23
    assert sizes['HomeRail28'] == sizes['HomePlay28'] == sizes['Button28'] == 28
    assert sizes['Label24'] == 24 and sizes['Hero76'] == 74
    assert min(sizes[k] for k in ('Body26','Nav29','Plot26','Label28','Head30','RailTitle30')) >= 29
    assert len({(f.findtext('filename'), f.findtext('size')) for f in fonts}) <= 20
    sidebar = ET.parse(SKIN/'Includes.xml')
    row = sidebar.find("include[@name='SideNavSpaceRow']")
    labels = [node.text for node in row.iter('font')]
    labels.extend(control(sidebar, cid).findtext('font') for cid in (9705, 9732, 9730))
    assert {sizes[name] for name in labels} == {23}
    assert sizes['NavUser25'] > sizes[labels[0]]


def test_add_source_and_shared_sidebar_place_content_inside_the_safe_area():
    dialog = ET.parse(SOURCE)
    base = ET.parse(SKIN/'Includes.xml')
    for c in (control(dialog,9800),control(dialog,9810),control(dialog,9820)):
        within(bounds(c), 66)
    first = control(dialog,9800)
    assert first.findtext('onright') == '9810' and control(dialog,9810).findtext('onleft') == '9800'
    for c in dialog.findall('controls/control[@type="label"]'):
        within(bounds(c))
    # The shared sidebar retains the public reference's 35px outer inset.
    # The separate add-source sheet keeps its larger safe area.
    assert bounds(control(base,9701)) == (45,160,365,862)
    assert bounds(control(base,9730)) == (45,952,365,1024)
    for group in dialog.findall(".//control[@type='image']"):
        if (group.findtext('texture') or '').endswith('sidebar-classic.png'):
            assert int(group.findtext('left')) + 10 - 4 >= LEFT


@pytest.mark.parametrize('name', ['source_select.xml','source_select_direct.xml','source_pack_select.xml'])
def test_source_controls_have_room_for_focus_without_a_clock(name):
    root = ET.parse(PICKERS/name)
    markup = ET.tostring(root.getroot(), encoding='unicode')
    assert all(key not in markup for key in ('BobbiPickerClock', 'BobbiTimeAMPM', 'System.Time'))
    grid = control(root,1000)
    within(bounds(grid))
    assert min(int(grid.find(kind).get('height')) for kind in ('itemlayout','focusedlayout')) >= 66
    if name == 'source_pack_select.xml':
        for kind in ('itemlayout', 'focusedlayout'):
            row = grid.find(kind)
            assert int(row.get('height')) == 66
            for part in row.findall('control'):
                _, top, _, bottom = bounds(part)
                assert top + bottom == 66  # Include the film icon, chevron and focus shadow.
                if part.get('type') == 'label' or part.findtext('width') == '900':
                    assert (top, bottom) == (6, 60)
        assert control(root,1111).find('hitrect').get('w') == '66'
        return
    filters = control(root, 1400)
    owner = next(p for p in root.iter('control') if filters in list(p))
    quality = control(root,1300)
    rectangles = [bounds(quality)]
    for kind in ('itemlayout', 'focusedlayout'):
        layout = quality.find(kind)
        assert int(layout.get('height')) == 66
        # All, 4K, 1080, 720 and Other must fit before the filter button.
        step = int(layout.get('width'))
        assert step * 5 <= int(quality.findtext('width'))
        pill = int(layout.findtext("control[@type='image']/width"))
        assert pill < step
        for part in layout.findall('control'):
            left, top, right, bottom = bounds(part, bounds(quality)[:2])
            assert (top, bottom) == (167, 221)
            assert left + right == 2 * bounds(quality)[0] + pill
            if part.get('type') == 'label':
                assert right - left >= 116
    for part in owner.findall('control'):
        _, top, _, bottom = bounds(part, bounds(owner)[:2])
        assert top + bottom == 2 * 194
    buttons = [(filters, bounds(owner)[:2])]
    if name == 'source_select.xml':
        buttons.append((control(root,1500), (0,0)))
    for button, origin in buttons:
        target = bounds(button, origin, target=True)
        left, top, right, bottom = target
        assert (top, bottom) == (161, 227)
        assert bounds(button, origin) == (left, top + 6, right, bottom - 6)
        rectangles.append(target)
    for r in rectangles:
        within(r, 66)
    separate([*rectangles, bounds(grid)])


def test_checkmarks_remain_distinct_in_both_multiselect_focus_states():
    includes = ET.parse(SKIN/'Includes_Dialogs.xml')
    pane = includes.find("include[@name='BobbiSelectSheet']")
    box = next(g for g in pane.iter('control') if g.find("control[@id='3']") is not None)
    origin = (1920-int(box.findtext('width'))-int(box.findtext('right')),0)
    footer = bounds(control(pane,9000), origin)
    within(footer, 66)
    for number, name in ((3, 'SelectRow'), (6, 'SelectRowDetailed')):
        rows = control(pane,number)
        within(bounds(rows,origin))
        separate([bounds(rows,origin),footer])
        assert int(rows.find('itemlayout').get('height')) >= 66
        assert rows.findtext('ondown') == '9000'
        template = includes.find(f"include[@name='{name}']")
        ticks = [c for c in template.iter('control') if c.findtext('texture','').endswith('/checkmark.png')]
        assert len(ticks) == 2 and {c.find('texture').get('colordiffuse') for c in ticks} == {'ok','on_focus'}
        assert all('Control.IsVisible(5) + ListItem.IsSelected' in c.findtext('visible','') for c in ticks)


def test_native_transport_targets_and_caption_space():
    page = ET.parse(SKIN/'VideoOSD.xml')
    targets = []
    for cid in (600, 700, 710, 720, 87):
        action = control(page, cid)
        rect = bounds(action)
        within(rect,26 if cid == 87 else 66)
        targets.append(rect)
        if cid != 87:
            layout = action.find('itemlayout')
            assert min(int(layout.get(k)) for k in ('width','height')) >= 66
    separate(targets)
    assert control(page,87).findtext('onup') == '700'
    assert control(page,87).findtext('ondown') == '600'
    within(bounds(control(page,9651)))


def test_slider_hit_rectangle_preserves_a_thin_visual_track():
    panel = ET.parse(SKIN/'DialogSlider.xml')
    slider = control(panel,11)
    assert int(slider.findtext('height')) < 30
    for y in (804,644):
        within(bounds(slider,(360,y),target=True),66)


def test_personal_grid_card_spacing_and_scroll_viewport():
    dialog = ET.parse(SKIN/'Includes_Dialogs.xml')
    home = ET.parse(SKIN/'Custom_1197_BobbiPersonal.xml')
    within(bounds(control(home,9100)))
    panes = [dialog.find("include[@name='PersonalPosterPanel']/definition/control"),control(home,9205),control(home,9207)]
    for p, w, h in zip(panes,(200,200,440),(300,300,220)):
        pitch = int(p.find('itemlayout').get('width'))
        rows = int(p.find('itemlayout').get('height'))
        columns = int(p.findtext('width'))//pitch
        assert pitch-w >= 40 and rows-h >= 100
        start = int(p.findtext('left'))+20
        assert start+(columns-1)*pitch+w <= RIGHT
        assert int(p.findtext('top'))+int(p.findtext('height')) <= BOTTOM


def test_detail_preview_uses_two_complete_lines_and_keeps_full_plot_available():
    detail = ET.parse(SKIN/'DialogVideoInfo.xml')
    box = control(detail, 4)
    font = ET.parse(SKIN/'Font.xml').find(f".//font[name='{box.findtext('font')}']")
    assert (font.findtext('filename'), font.findtext('size')) == ('BobbiTV-Regular.ttf', '26')
    # Kodi floors page capacity after scaling the FreeType line height.
    # Measured with the bundled face and FT_LOAD_TARGET_LIGHT over Latin,
    # Han and full-width punctuation. All three tuple fields are device pixels.
    spacing = float(font.findtext('linespacing'))
    assert round(36 * spacing) == 48
    owner = next(group for group in detail.iter('control') if box in list(group))
    top = bounds(box, bounds(owner)[:2])[1]
    shift = box.find("animation[@condition='$EXP[DetailCompact]']")
    for screen, line, ink_top in ((720, 24, 3), (768, 26, 1), (900, 30, 2),
                                  (1080, 36, 2), (1440, 49, 5), (2160, 73, 8)):
        height = int(box.findtext('height')) * screen / 1080
        assert int(height / (line * spacing)) == 2
        for y in (top, top + int(shift.get('end').split(',')[1])):
            origin = y * screen / 1080
            assert round(origin + height) <= round(origin + 2 * line * spacing + ink_top)
    assert box.find('autoscroll') is None
    track = control(detail, box.findtext('pagecontrol'))
    assert bounds(track)[0] > bounds(box)[2]
    assert bounds(track)[1] == bounds(box)[1] + 2 and bounds(track)[3] == bounds(box)[3] - 2
    full = control(detail, 9000).find("include[param='986']")
    assert full.findtext("param[@name='visible']") == (
        '$EXP[DetailHasPlot] | !String.IsEmpty(ListItem.Property(Bobbi.Title.Wide))')
    views = ET.parse(SKIN/'Includes_Views.xml')
    assert views.findtext("expression[@name='DetailHasPlot']") == (
        '!String.IsEmpty(ListItem.Plot) + !String.IsEqual(ListItem.Plot,$LOCALIZE[20370])')
    assert full.findtext("param[@name='label']") == '$VAR[DetailReadLabel]'
    assert views.findtext("variable[@name='DetailReadLabel']/value[@condition='!$EXP[DetailHasPlot]']") == '$LOCALIZE[369]'
    assert full.findtext("param[@name='onclick']").endswith('/detail_plot.py)')
    assert 'Control.IsVisible(986)' in control(detail, 981).find('onright').get('condition')


def test_inline_detail_tabs_and_player_sheets_clear_control_rows():
    detail = ET.parse(SKIN/'DialogVideoInfo.xml')
    actions = bounds(control(detail,9000))
    within(actions, 66)
    for number in (50, 9880):
        _, top, _, bottom = bounds(control(detail,number))
        assert actions[3] < top < bottom <= BOTTOM
    for name in ('VideoOSDBookmarks.xml','custom_PlaySpeed.xml','DialogSlider.xml'):
        view = ET.parse(SKIN/name)
        assert view.find('controls/include[.="LGBarrierModal"]') is not None
        assert view.find(".//include[@content='BobbiModalFace']") is not None
        assert view.find(".//animation[@condition='VideoPlayer.SubtitlesEnabled']") is None


@pytest.mark.parametrize('page, number', [
    ('DialogSlider.xml',11), ('MusicOSD.xml',87), ('Includes_Dialogs.xml',13),
])
def test_native_knob_is_sized_from_intrinsic_texture_heights(page, number):
    import struct
    slider = ET.parse(SKIN / page).find(f".//control[@type='sliderex'][@id='{number}']")
    if slider is None:
        slider = control(ET.parse(SKIN / page), number)
        assert int(slider.find('hitrect').get('h')) >= 66
    else:
        assert int(slider.findtext('height')) >= 66
    def dimensions(field):
        path = SKIN.parent / 'media' / slider.findtext(field)
        return struct.unpack('>II', path.read_bytes()[16:24])
    h = int(slider.findtext('sliderheight',slider.findtext('height')))
    nibs = {node.tag for node in slider if node.tag.startswith('textureslidernib')}
    assert {'textureslidernib', 'textureslidernibfocus'} <= nibs
    for name in nibs:
        w, height = dimensions(name)
        assert h * height / dimensions('texturesliderbar')[1] == h
        assert 1 <= w / height <= 2


def test_personal_icons_fit_the_updated_rail_and_toolbar_aligns_with_clock():
    rail = control(ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml'), 9100)
    icons = ET.parse(SKIN / 'Includes_Dialogs.xml').find("include[@name='PersonalNavGlyph']")
    for item in icons.findall('definition/control'):
        assert int(rail.findtext('left')) + 16 <= int(item.findtext('left')) <= int(rail.findtext('left')) + 32
    header = ET.parse(SKIN / 'Includes_Views.xml')
    toolbar = bounds(control(header,9050))
    within(toolbar, 56)
    for item in header.find("include[@name='DirectoryCounter']").iter('control'):
        if item.get('type') == 'label':
            within(bounds(item))
            separate([toolbar, bounds(item)])
            assert toolbar[1] == bounds(item)[1]


def _grid(pitch, row_height, w, h, columns, zoom, x):
    # Grid spacing applies to unfocused faces. The focus ring can reach into
    # the empty space on both sides without covering a neighbouring title.
    assert pitch - w >= 40 and row_height - h >= 100
    assert (zoom - 1) * w + 2 * 6 < pitch - w
    assert (zoom - 1) * h + 2 * 6 < row_height - h
    assert x >= LEFT and x + (columns - 1) * pitch + w <= RIGHT


def test_three_four_and_seven_column_grids_use_the_tvos_content_widths():
    views = ET.parse(SKIN/'Includes_Views.xml')
    addons = views.find("include[@name='BrowserCardPanel']/control")
    panel = views.find("include[@name='DirectoryPanel']/control")
    browser = views.find("include[@name='BrowserCard']/definition/control")
    tile = views.find("include[@name='StoreCategoryTile']/definition/control")
    poster = views.find("include[@name='WallTile']")
    def lift(ctrl):
        return float(ctrl.findtext(".//include[@content='Lift']/param[@name='zoom']")) / 100
    for tag in ('itemlayout', 'focusedlayout'):
        row = addons.find(tag)
        assert row.find("include[@content='BrowserCard']") is not None
        assert int(row.get('width')) * 3 == int(addons.findtext('width'))
        x = int(browser.findtext('left')) + int(addons.findtext('left'))
        _grid(int(row.get('width')), int(row.get('height')), 560, 148, 3, lift(browser), x)
        assert len(browser.findall("control[width='560'][height='148']")) == 3
        row = panel.find(f"{tag}[@condition='$EXP[BobbiIsCategoryGrid]']")
        scale = float(tile.find('animation').get('end')) / 100
        w, h = (int(tile.findtext(size)) * scale for size in ('width','height'))
        assert round(w) == 410 and int(row.get('width')) * 4 == int(panel.findtext('width'))
        _grid(int(row.get('width')), int(row.get('height')), w, h, 4,
              lift(panel.find("focusedlayout[@condition='$EXP[BobbiIsCategoryGrid]']")),
              int(panel.findtext('left')) + int(tile.findtext('left')))
        row = next(r for r in panel.findall(tag) if r.find("include[@content='DirectoryPoster']") is not None)
        art = poster.find(".//include[@content='PosterArt']")
        scale = float(poster.findtext("param[@name='scale']")) / 100
        w, h = (int(art.findtext(f"param[@name='{size}']")) * scale for size in ('w','h'))
        assert w == 217 and h == 325.5
        _grid(int(row.get('width')), int(row.get('height')), w, h, 7,
              lift(views.find("include[@name='DirectoryPoster']")),
              int(panel.findtext('left')) + int(poster.findtext('definition/control/left')))


def test_grid_next_to_the_library_sidebar_preserves_readable_captions():
    views = ET.parse(SKIN/'Includes_Views.xml')
    home = ET.parse(SKIN/'Includes_Home.xml')
    fonts = ET.parse(SKIN/'Font.xml')
    side = control(views,9250)
    within(bounds(side))
    for glyph in views.find("include[@name='ShelfGlyph']").iter('control'):
        assert int(glyph.findtext('left')) == int(side.findtext('left')) + 21
    panel = views.find("include[@name='DirectoryPanel']/control")
    shrink = panel.find("animation[@effect='zoom']")
    scale = float(shrink.get('end'))/100
    origin = int(shrink.get('center').split(',')[0])
    left = origin + (int(panel.findtext('left')) - origin) * scale
    tile = home.find("include[@name='LibraryTile']")
    for tag in ('itemlayout','focusedlayout'):
        source, server = panel.findall(tag)[1:3]
        w, h = [int(tile.findtext(f"param[@name='{n}']")) * scale for n in ('w','h')]
        assert w == 320 and h == 180
        x = left + int(source.findtext('control/left')) * scale
        assert x - bounds(side)[2] == pytest.approx(40)
        _grid(scale*int(source.get('width')), scale*int(source.get('height')), w, h, 4, 1.05, x)
        params = {p.get('name'): p.text for p in server.findall('include/param')}
        card = views.find("include[@name='MediaPreviewTile']/definition/control")
        w, h = [int(card.findtext(n))*float(params['scale'])*scale/100 for n in ('width','height')]
        assert round(w) == 320 and round(h) == 180
        x = left + int(params['x'])*scale + (int(card.findtext('width'))*scale-w)/2
        _grid(scale*int(server.get('width')), scale*int(server.get('height')), w, h, 4, 1.05, x)
        for name in {n.text for n in tile.iter('font')} | {params['title_font'],params['info_font']}:
            for fontset in fonts.findall('fontset'):
                assert int(fontset.findtext(f"font[name='{name}']/size")) * scale >= 23


def test_focusable_actions_keep_minimum_target_size_on_all_tv_surfaces():
    # A toggle with enable=false is also used to draw noninteractive badges.
    # Mouse-only window decorations never receive a directional key.
    types = ('button','togglebutton','radiobutton','edit','spincontrol','spincontrolex','slider','sliderex')
    problems = []
    for path in [*SKIN.glob('*.xml'), SOURCE, *PICKERS.glob('*.xml')]:
        for c in ET.parse(path).iter('control'):
            if c.get('type') not in types or c.findtext('enable') == 'false':
                continue
            if c.findtext('visible','').lower() == 'system.getbool(input.enablemouse)':
                continue
            if path.name == 'VideoOSD.xml' and c.get('id') == '87':
                assert c.findtext('height') == '26' and c.findtext('width') == '1760'
                continue
            hit = c.find('hitrect')
            for key in ('width','height'):
                raw = hit.get(key[0], '') if hit is not None else c.findtext(key, '')
                if raw.isdecimal() and 2 < int(raw) < 56:
                    problems.append((path.name, c.get('id'), c.get('type'), key, raw))
    assert not problems


def test_storefront_and_settings_header_buttons_keep_their_full_hit_area():
    panel = ET.parse(SKIN/'Includes_Views.xml')
    bar = control(panel,9040)
    within(bounds(bar),66)
    assert bounds(bar)[3] < int(panel.findtext("include[@name='DirectoryPanel']/control/top"))
    template = panel.find("include[@name='StoreCategoryPill']")
    pill = template.find("definition/control[@type='togglebutton']")
    assert bar.findtext('usecontrolcoords') == 'true'
    hit = pill.find('hitrect')
    assert pill.findtext('width') == hit.get('w') == '$PARAM[width]'
    assert int(hit.get('h')) == int(bar.findtext('height')) == 66
    assert int(hit.get('x')) == int(hit.get('y')) == 0
    assert (int(pill.findtext('top')), int(pill.findtext('height'))) == (6, 54)
    assert pill.findtext('font') == 'Card24'
    assert pill.findtext('usealttexture') == '$PARAM[active]'
    for state in ('', 'alt'):
        assert pill.findtext(state+'texturefocus').endswith('/capsule-56.png')
        assert pill.find(state+'texturenofocus').get('diffuse').startswith('bobbi/glass/lg-nav-pill')
    default_width = int(template.findtext("param[@name='width']"))
    sections = {}
    for entry in bar.findall("include[@content='StoreCategoryPill']"):
        args = {p.get('name'): p.get('value') for p in entry.findall('param')}
        sections.setdefault(args['visible'], []).append(int(args.get('width', default_width)))
    assert len(sections) == 3
    for widths in sections.values():
        assert min(widths) >= 148
        assert sum(widths) + (len(widths) - 1) * int(bar.findtext('itemgap')) <= int(bar.findtext('width'))
    within(bounds(control(ET.parse(SKIN/'SettingsCategory.xml'),20)),66)
    # The two columns of the native guide finish before its button row.
    pvr = ET.parse(SKIN/'DialogPVRGuideSearch.xml')
    for group in pvr.findall('controls/control[top="345"]'):
        cells = [bounds(c,(0,345)) for c in group.findall('control') if c.get('id')]
        assert len(cells) == 8 and max(r[-1] for r in cells) < int(control(pvr,9000).findtext('top'))
        separate(cells)


def test_directory_heading_clears_back_button_filters_and_first_row():
    view = ET.parse(SKIN/'Includes_Views.xml')
    header = view.find("include[@name='DirectoryHeader']")
    stage = next(c for c in header.findall('control') if c.findtext('control/label') == '$VAR[DirKicker]')
    offset = stage.find("animation[@effect='slide']")
    assert 'BobbiInLibrary' in offset.get('condition') and 'episodes' in offset.get('condition')
    top = int(stage.findtext('top'))
    x, y = int(stage.findtext('left')), top + int(offset.get('end').split(',')[1])
    category = bounds(stage.find('control'), (x,y))
    title, location = [bounds(c, (x,y)) for c in stage.findall('control')[-1].findall('control')]
    for box in (category, title, location):
        within(box)
    assert category[1] >= bounds(control(view,9050))[3] + 12
    assert category[3] + 4 <= title[1] and title[3] + 2 <= location[1]
    assert location[3] + 24 <= int(view.findtext("include[@name='DirectoryPanel']/control/top"))
    assert title[3] + 8 <= bounds(header.find("control[@type='textbox']"))[1]
    # The public wall keeps its extra strip of 66 pt actions.
    wall = stage.find("control/control[@type='grouplist']")
    assert bounds(wall,(x,top))[3] <= bounds(control(view,9040))[1]


def test_notifications_respect_the_visible_safe_area_and_fit_the_text():
    toast = ET.parse(SKIN/'DialogNotification.xml')
    origin = tuple(int(toast.findtext('coordinates/'+name)) for name in ('left','top'))
    group = toast.find("controls/control[@type='group']")
    face = next(c for c in group.findall('control') if (c.findtext('texture') or '').endswith('/modal-glass.png'))
    frame = bounds(face, origin)
    within(frame)
    lines = [bounds(c, origin) for c in group.findall("control[@type='fadelabel']")]
    assert len(lines) == 2
    separate([bounds(control(toast,400), origin), *lines])
    for line in lines:
        within(line)
        assert frame[0] < line[0] and line[2] <= frame[2] - 24


def test_settings_and_focus_palette_contrast_at_tv_text_sizes():
    colors = {node.get('name'): node.text for node in ET.parse(SKIN.parent/'colors/defaults.xml').iter('color')}
    def luminance(token):
        value = colors[token]
        assert value.startswith('FF')
        channels = (int(value[i:i+2],16)/255 for i in (2,4,6))
        linear = (n/12.92 if n <= .04045 else ((n+.055)/1.055)**2.4 for n in channels)
        return sum(w*n for w,n in zip((.2126,.7152,.0722),linear))

    # Use the lighter of our opaque panel tokens. Actual video and
    # partially transparent live materials are checked separately on TV.
    track = max(map(luminance, ('classic_panel', 'classic_control', 'surface_hi')))
    disabled, primary = map(luminance, ('text_disabled', 'text'))
    assert primary > disabled > track
    assert (disabled+.05)/(track+.05) >= 3
    assert (primary+.05)/(track+.05) >= 4.5
    assert (luminance('focus')+.05)/(luminance('on_focus')+.05) >= 4.5


def test_details_and_sidebar_share_one_safe_back_pill_and_clock():
    includes = ET.parse(SKIN/'Includes.xml')
    back = includes.find("include[@name='DetailBackPill']")
    group = back.find('definition/control')
    origin = int(back.findtext("param[@name='x']")), int(group.findtext('top'))
    for child in group.findall('control'):
        within(bounds(child, origin))
    clock = includes.find("include[@name='DetailClock']/definition/control")
    assert bounds(clock.find("control[@type='image']")) == bounds(clock.find("control[@type='label']"))
    within(bounds(clock.find("control[@type='label']")))
    for path in (SKIN/'LoginScreen.xml', SKIN/'DialogVideoInfo.xml', SKIN/'DialogMusicInfo.xml',
                 SKIN/'DialogAddonInfo.xml', SKIN/'script-globalsearch.xml', PICKERS/'extras.xml'):
        tree = ET.parse(path)
        assert tree.find(".//include[@content='DetailBackPill']") is not None, path.name
        if path.name not in ('extras.xml','DialogAddonInfo.xml'):
            assert tree.find(".//include[@content='DetailClock']") is not None
    login = ET.parse(SKIN/'LoginScreen.xml').find(".//include[@content='DetailBackPill']")
    assert login.findtext("param[@name='back']") == 'false'
    assert int(login.findtext("param[@name='x']")) >= LEFT


@pytest.mark.parametrize('name', ['filter_items','filter_type','source_select','source_select_direct','source_pack_select'])
def test_picker_scrollbar_has_its_own_hit_target_without_covering_results(name):
    sheet = ET.parse(PICKERS/(name+'.xml'))
    group = next(c for c in sheet.iter('control') if c.find("control[@type='scrollbar']") is not None)
    origin = bounds(group)[:2]
    track = group.find("control[@type='scrollbar']")
    visual, target = bounds(track,origin), bounds(track,origin,target=True)
    within(target,56)
    assert target[0] <= visual[0] < visual[2] <= target[2]
    rows = control(sheet,int(track.findtext('onleft')))
    assert rows.findtext('onright') == track.get('id')
    separate([bounds(rows,origin),target])
    if name.startswith('filter_'):
        for node in group.findall('control'):
            if node.get('type') in ('label','list'):
                within(bounds(node,origin))


def test_supplement_poster_and_review_tracks_use_consistent_tvos_pitches():
    page = ET.parse(PICKERS/'extras.xml')
    assert page.find('controls/include[.="BobbiPickerClock"]') is not None
    stage = page.find("controls/control[top='526']")
    x,y,*_ = bounds(stage)
    within(bounds(stage))
    for holder in stage.iter('control'):
        if holder.get('type') != 'grouplist':
            continue
        within(bounds(holder,(x,y)))
        for group in holder.findall("control[@type='group']"):
            row = group.find("control[@type='fixedlist']")
            is_poster = row.get('id') in {'2051','2052','2061','2062','2063','2064'}
            height = int(group.findtext('height')) + int(holder.findtext('itemgap'))
            for tag in ('itemlayout', 'focusedlayout'):
                layout = row.find(tag)
                image = next(c for c in layout.iter('control') if '/tile-' in c.findtext('texture','') or
                             c.findtext('texture','').endswith('/row-glass.png'))
                left,top,right,bottom = bounds(image)
                width = right-left
                assert width == (217 if is_poster else 410)
                _grid(int(layout.get('width')),height,width,bottom-top,7 if is_poster else 4,
                      1.05 if is_poster else 1, x+int(row.findtext('left'))+left)
                assert max(bounds(lb)[3] for lb in layout.iter('control') if lb.get('type')=='label') <= int(layout.get('height'))
    # Cast and trailer lists extend past the inset for zoom shadows. Resolve
    # each item's actual first and last visible faces inside those viewports.
    for cid,columns in ((2050,9),(2060,5)):
        row = control(page,cid)
        face = row.find('itemlayout')
        pitch = int(face.get('width'))
        origin = bounds(row,(x,y))[:2]
        parent = face.find("control[@type='group']")
        if parent is None:
            parent = face
        else:
            origin = bounds(parent,origin)[:2]
        card = parent.find("control[@type='image']")
        box = bounds(card,origin)
        _grid(pitch,int(face.get('height')),box[2]-box[0],box[3]-box[1],columns,1.05,box[0])
        for c in [card, *parent.findall("control[@type='label']")]:
            within(bounds(c,origin))
            within(bounds(c,(origin[0]+pitch*(columns-1),origin[1])))
    within(bounds(control(page,2099),(x,y),target=True),56)
    assert 'BobbiReduceMotion' in control(page,2000).findtext('autoscroll')


def test_long_detail_headlines_stay_still_and_leave_room_for_the_poster():
    root = ET.parse(SKIN/'DialogVideoInfo.xml')
    titles = root.findall(".//control[label='$VAR[TitlePrimary]']")
    assert [c.findtext('font') for c in titles] == ['Hero76', 'SettingsTitle50']
    for wide, label in enumerate(titles):
        assert label.findtext('scroll') == 'false'
        assert bounds(label, (80, 140)) == (80, 168, 1560, 262)
        assert label.findtext('visible') == ('String.IsEmpty(ListItem.Art(clearlogo)) + ' +
            '!' * wide + 'String.IsEmpty(ListItem.Property(Bobbi.Title.Wide))')


def test_sidebar_keeps_its_own_capture_through_the_exit_fade():
    root = ET.parse(SKIN/'Includes.xml')
    bar = root.find("include[@name='LGBarrierSidebar']/control[texture='bobbi/glass/lg-barrier-sidebar.png']")
    assert bar.findtext('visible') == (
        '$EXP[BobbiGlassCapture] + !Control.IsEnabled(9731) + ControlGroup(9700).HasFocus()')
    hold = bar.find("animation[.='Hidden']")
    fade = root.find("include[@name='SideNav']//animation[@type='Conditional']/effect[@type='fade'][@end='0']")
    assert hold.get('time') == fade.get('time') == '150'
    assert hold.get('start') == hold.get('end') == '100'
    assert hold.get('condition').split(' + ') == [
        '$EXP[BobbiGlassCapture]', '!Skin.HasSetting(BobbiReduceMotion)',
        '!Skin.HasSetting(BobbiNavTopBar)', '!ControlGroup(9700).HasFocus()'
    ]


def test_details_keep_named_remote_actions_and_a_single_bright_focus_over_fanart():
    page = ET.parse(PICKERS/'extras.xml')
    detail = ET.parse(SKIN/'DialogVideoInfo.xml')
    image = page.find(".//texture[@background='true']")
    assert 0 < int(image.get('colordiffuse')[:2],16) <= 160
    # Only the detail text column gets a local scrim. Preserve the art and
    # render both barriers after it so navigation surfaces sample that scene.
    layers = list(detail.find('controls'))
    art = detail.find("controls/control[texture='$VAR[FanartImage]']")
    scrim = detail.find("controls/control[texture='bobbi/glass/scrim-left.png']")
    assert art.find('texture').get('colordiffuse') is None
    for barrier in ('LGBarrierHero', 'LGBarrierNav'):
        assert layers.index(art) < layers.index(scrim) < layers.index(detail.find(f"controls/include[.='{barrier}']"))
    # The existing 1280 px gradient has alpha >= 164 through texel 84
    # and falls to at most 1 at 680. Keep its dark end behind all plot text.
    texture = scrim.find('texture')
    right = int(texture.get('border').split(',')[2])
    assert 0 < 1280 - right < 84
    assert int(texture.get('colordiffuse')[:2], 16) >= 230
    shift = int(scrim.findtext('width')) - 1280
    assert shift + 84 >= bounds(control(detail, 4), (80, 140))[2]
    assert shift + 680 < 1640
    ids = [10,11,15,16,17]
    for index,number in enumerate(ids):
        key = control(page,number)
        assert key.findtext('label') == f'$INFO[Window.Property(button{number}.label)]'
        assert int(key.findtext('onleft')) == ids[index-1]
        assert int(key.findtext('onright')) == ids[(index+1)%len(ids)]
        assert key.find('texturefocus').get('colordiffuse') == 'FFFFFFFF'
        assert key.find('texturenofocus').get('colordiffuse') == 'A624262C'
        assert int(key.findtext('width'))-2*int(key.findtext('textoffsetx')) >= (64 if number==10 else 96)
    assert control(detail,981).findtext('label') == '$VAR[DetailPrimaryLabel]'
    ink = ET.parse(SKIN/'Variables.xml').find("variable[@name='DetailPrimaryInk']")
    assert ink[0].get('condition') == 'Control.HasFocus(981)'
    assert [v.text for v in ink] == ['FF1D1D1F', 'FF292A2E']
    primary = control(detail,981)
    on, off = primary.find('texturefocus'), primary.find('texturenofocus')
    assert on.text == off.text == 'bobbi/glass/capsule-66.png'
    assert (on.get('colordiffuse'), off.get('colordiffuse')) == ('FFFFFFFF', 'FFA9ACB2')
    caption = control(detail,9819).find("control[@type='grouplist']")
    assert caption.find('control/texture').get('colordiffuse') == '$VAR[DetailPrimaryInk]'
    assert [node.text for node in caption.findall('control/textcolor')] == ['$VAR[DetailPrimaryInk]'] * 2
    for cid in (2054,2055,2056,2057,2058):
        row = control(page,cid)
        assert row.find("itemlayout/control/texture").get('colordiffuse') == 'AF24262C'


def test_confirm_dialog_body_has_four_lines_before_the_button_row():
    root = ET.parse(SKIN/'DialogConfirm.xml')
    panel = root.find("controls/control[@type='group']")
    w, h = int(panel.findtext('width')), int(panel.findtext('height'))
    origin = (1920-w)//2, (1080-h)//2
    nodes = [control(root, i) for i in (1, 9, 20, 9000)]
    rects = [bounds(c, origin) for c in nodes]
    separate(rects)
    for r in rects:
        within(r)
    text = nodes[1]
    assert int(text.findtext('width')) >= 27 * 29 and int(text.findtext('height')) >= 4 * 56
    buttons = nodes[-1]
    widths = [int(c.findtext("param[@name='width']")) for c in buttons.findall('include')]
    assert sum(widths) + 2 * int(buttons.findtext('itemgap')) <= int(buttons.findtext('width'))
    within(rects[-1], 66)


def test_detail_primary_icon_and_localized_title_share_the_center_of_the_real_button():
    page = ET.parse(SKIN/'DialogVideoInfo.xml')
    row = control(page, 9819).find("control[@type='grouplist']")
    assert row.findtext('align') == 'center'
    assert bounds(row) == bounds(control(page, 981))
    space = int(row.findtext('width')) - int(row.findtext('itemgap')) - int(row.findtext('control/width'))
    labels = row.findall("control[@type='label']")
    assert len(labels) == 2 and labels[1].findtext('visible') == '!' + labels[0].findtext('visible')
    for label in labels:
        assert label.findtext('width') == 'auto' and int(label.find('width').get('max')) <= space - 24
        assert label.findtext('label') == '$INFO[Control.GetLabel(981)]'
