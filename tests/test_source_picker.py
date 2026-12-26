"""Keyboard traversal, stable source identities, native fallback and TV layout."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from xml.etree import ElementTree as ET

import pytest
from bobbi_platform import source_picker as ui, source_sections as model

ROOT = Path(__file__).resolve().parents[1] / 'addons'


class List:
    def reset(self):
        self.rows = []
        self.pos = 0

    def addItem(self, item):
        self.rows.append(item)

    def addItems(self, rows):
        self.rows.extend(rows)

    def selectItem(self, i):
        self.pos = i

    def getSelectedPosition(self):
        return self.pos


class Window:
    def __init__(self, file, *args):
        assert file == 'source-picker.xml'
        self.controls = {9800:List(), 9810:List()}
        self.props = {}
        self.closed = False

    def setFocusId(self, cid):
        self.focus = cid
        self.onFocus(cid)

    def getFocusId(self):
        return self.focus

    def getControl(self, key):
        return self.controls[key]

    def setProperty(self, key, value):
        self.props[key] = value

    def close(self):
        self.closed = True


@pytest.fixture
def skin(monkeypatch):
    def make(label, label2, *, offscreen):
        assert offscreen
        return NS(label=label, label2=label2, setArt=lambda art:None)
    monkeypatch.setitem(sys.modules,'xbmcgui',NS(WindowXMLDialog=Window,ListItem=make))
    monkeypatch.setitem(sys.modules,'xbmc',NS(getSkinDir=lambda:'skin.bobbi.cinema'))
    monkeypatch.setitem(sys.modules,'xbmcaddon',NS(Addon=lambda *_:NS(getAddonInfo=lambda _:'.')))


def test_page_memory_and_stale_click(monkeypatch, skin):
    def drive(w):
        w.onInit()
        assert w.focus == 9810 and w.actions.pos == 4
        assert w.navigation.rows[0].label2 and w.actions.rows[0].label2
        w.onAction(NS(getId=lambda:92))
        assert w.focus == 9800 and not w.closed
        w.navigation.selectItem(1)
        w.onAction(NS(getId=lambda:4))
        w.onClick(9800)
        assert w.shown == 1 and w.actions.pos == 0
        w.actions.selectItem(3)
        w.navigation.selectItem(0)
        w.onClick(9810)
        assert not w.closed and w.result is None and w.actions.pos == 4
        w.onClick(9810)
        assert w.closed
    monkeypatch.setattr(Window,'doModal',drive,raising=False)
    assert ui.select('Add',model.setup([],False),('quick','phone_catalog')) == ('quick','phone_catalog')


def test_removed_item_and_cancel(monkeypatch,skin):
    def drive(w):
        w.onInit()
        assert w.shown == 0 and w.actions.pos == 0
        w.onAction(NS(getId=lambda:92))
        w.onAction(NS(getId=lambda:92))
        assert w.closed
    monkeypatch.setattr(Window,'doModal',drive,raising=False)
    assert ui.select('Add',model.setup([],False),('local','missing')) is None


def test_group_actions_and_art_exist():
    missing = model.setup([],False)
    assert not {'local','cd2'} & {r.key for g in missing for r in g.rows}
    groups = model.setup(['available'],True)
    assert len({g.key for g in groups}) == len(groups)
    assert [r.key for r in groups[0].rows] == ['paste','discover','browse_zeroconf','file','phone_catalog']
    icons = ROOT / 'skin.bobbi.cinema/media'
    for g in groups:
        assert len({r.key for r in g.rows}) == len(g.rows) <= 5
        for obj in (g,*g.rows):
            assert (icons/ui._icon(obj.icon)).is_file(), obj.icon


def test_saved_sources_use_identity_no_login_data_and_no_old_offsets(monkeypatch):
    emby = NS(kind='media_server', id='a', name='Same', metadata={'provider':'emby','user_id':'secret'})
    other = NS(kind='media_server',id='b', name='Same', metadata={'provider':'jellyfin'})
    groups, order = model.library([emby,other], {'a':(True,'path')}, {'a','b'}, NS(name='Shared'))
    assert [r.key for r in order] == ['add','open','source:a','source:b','online','tasks']
    assert 'secret' not in repr(groups) and 'path' not in repr(groups)
    assert groups[1].rows[0].detail.startswith('Emby · ')
    assert groups[1].rows[1].detail.startswith('Jellyfin · ')
    assert groups[0].rows[0].key == 'open'
    assert model.library([],{},None,None)[0][0].rows[0].key == 'add'
    monkeypatch.setattr(ui,'available',lambda:False)
    d = NS(select=lambda *args:2)
    assert model.choose_library(d,[other,emby],{},{'a'},None,None)[1] == 'source:b'


def test_picker_geometry_and_reduced_motion():
    xml = ROOT / 'script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml'
    page = ET.parse(xml)
    left = page.find(".//control[@id='9800']")
    right = page.find(".//control[@id='9810']")
    assert right.findtext('onleft') == '9800' and left.findtext('onright') == '9810'
    sidebar, = (node for node in page.iter('texture') if node.text == 'bobbi/glass/sidebar-classic.png')
    assert sidebar.get('colordiffuse') is None
    assert sidebar.get('diffuse') == 'bobbi/glass/lg-modal-panel.png'
    frames = page.findall('controls/control')
    barrier = next(node for node in frames if node.findtext('texture') == 'bobbi/glass/lg-barrier-modal.png')
    assert frames[frames.index(barrier) + 1].find('texture') == sidebar
    assert 'Window().Property(Bobbi.Glass.DrawMode)' in barrier.findtext('visible')
    assert any(n.text == '$VAR[BobbiTimeAMPM]' for n in page.iter('label'))
    assert left.findtext('width') == '320'
    assert left.find('itemlayout').get('height') == '78'
    assert int(right.findtext('height')) == 5 * int(right.find('itemlayout').get('height'))
    for animation in page.iter('animation'):
        if animation.get('pulse') == 'true':
            assert animation in list(barrier) and animation.get('condition') == 'String.IsEqual(Window().Property(Bobbi.Glass.DrawMode),probe)'
        else:
            assert '!Skin.HasSetting(BobbiReduceMotion)' in animation.get('condition', '')
    for row in page.iter('control'):
        if row.findtext('scroll') == 'true':
            assert '!Skin.HasSetting(BobbiReduceMotion)' in row.findtext('visible')


def test_one_language_read_for_the_source_menu_and_fresh_language_after_reopen(monkeypatch):
    lookups = []
    def english():
        lookups.append('language')
        return len(lookups) == 2
    monkeypatch.setattr(model, 'is_english', english)
    assert model.setup([True], True)[0].title == '快速添加'
    assert model.setup([], False)[0].title == 'Quick Add'
    assert model.setup([], False)[0].title == '快速添加'
    assert lookups == ['language'] * 3


def test_source_ui_import_does_not_pull_in_disk_catalog_or_database_modules(tmp_path):
    import subprocess
    script = """
import sys
sys.path.insert(0, sys.argv[1])
initial = set(sys.modules)
from bobbi_platform import source_sections, cd2_mounts
assert not {'pathlib', 'sqlite3', 'http.server', 'requests', 'bobbi_platform.libraries'} & (sys.modules.keys() - initial)
assert source_sections.setup([], False)[0].rows[0].key == 'paste'
"""
    subprocess.run([sys.executable, '-I', '-B', '-c', script,
                    str(ROOT / 'script.module.bobbi.platform/lib')], cwd=tmp_path, check=True, timeout=10)
