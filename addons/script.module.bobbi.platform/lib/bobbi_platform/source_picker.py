"""Bobbi's two-pane chooser. Other skins use the existing native Kodi dialogs."""
from dataclasses import dataclass

from .i18n import tr


@dataclass(frozen=True)
class Row:
    key: str
    title: str
    detail: str
    icon: str


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    caption: str
    icon: str
    rows: tuple


def available():
    try:
        import xbmc
        import xbmcgui
        return (xbmc.getSkinDir() == 'skin.bobbi.cinema'
                and hasattr(xbmcgui, 'WindowXMLDialog') and hasattr(xbmcgui, 'ListItem'))
    except (AttributeError, ImportError, RuntimeError):
        return False


def _index(items, key):
    return next((i for i, item in enumerate(items) if item.key == key), 0)


def _text(value):
    return str(value).replace('[', '［').replace(']', '］').replace('\n', ' ')


def _icon(name):
    return 'bobbi/glass/icons/' + name + '.png'


def select(title, sections, focus=None):
    """Return stable section and action keys. No provider I/O during focus changes."""
    import xbmcaddon
    import xbmcgui

    left, right, back = 9800, 9810, 9820
    sections = [s for s in sections if s.rows]
    if not sections:
        return None

    class Picker(xbmcgui.WindowXMLDialog):
        result = None
        shown = None
        failed = False

        def onInit(self):
            try:
                self.positions = {}
                self.setProperty('title', _text(title))
                self.setProperty('back', tr(None, '返回', 'Back'))
                self.setProperty('brand', tr(None, '波比 TV', 'Bobbi TV'))
                self.navigation = self.getControl(left)
                self.actions = self.getControl(right)
                self.navigation.reset()
                for s in sections:
                    item = xbmcgui.ListItem(label=_text(s.title), label2=_text(s.caption))
                    item.setArt({'icon': _icon(s.icon)})
                    self.navigation.addItem(item)
                page, action = focus or (sections[0].key, None)
                self.navigation.selectItem(_index(sections, page))
                self.positions[page] = action
                self.refresh_section()
                self.setFocusId(right)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                self.failed = True
                self.close()

        def refresh_section(self):
            nav = self.navigation.getSelectedPosition()
            if not 0 <= nav < len(sections) or self.shown == nav:
                return
            if self.shown is not None:
                former = sections[self.shown]
                pos = self.actions.getSelectedPosition()
                if 0 <= pos < len(former.rows):
                    self.positions[former.key] = former.rows[pos].key
            section = sections[nav]
            self.shown = nav
            items = []
            for row in section.rows:
                item = xbmcgui.ListItem(label=_text(row.title), label2=_text(row.detail))
                item.setArt({'icon': _icon(row.icon)})
                items.append(item)
            self.actions.reset()
            self.actions.addItems(items)
            self.actions.selectItem(_index(section.rows, self.positions.get(section.key)))

        def onFocus(self, control_id):
            if control_id == right and self.shown is not None:
                self.refresh_section()

        def onAction(self, action):
            if self.shown is None:
                return
            if action.getId() in (9, 10, 92, 216):
                if self.getFocusId() == right:
                    self.setFocusId(left)
                else:
                    self.close()
            elif self.getFocusId() == left:
                self.refresh_section()

        def onClick(self, control_id):
            if control_id == back:
                self.close()
            elif control_id == left:
                self.refresh_section()
                self.setFocusId(right)
            elif control_id == right and self.shown is not None:
                if self.navigation.getSelectedPosition() != self.shown:
                    self.refresh_section()
                    return  # Never dispatch stale content during a rapid page change.
                section = sections[self.shown]
                index = self.actions.getSelectedPosition()
                if 0 <= index < len(section.rows):
                    self.result = section.key, section.rows[index].key
                    self.close()

    window = Picker('source-picker.xml', xbmcaddon.Addon('script.module.bobbi.platform').getAddonInfo('path'),
                    'Default', '1080i')
    try:
        window.doModal()
        if window.failed:
            raise RuntimeError('SOURCE_PICKER_FAILED')
        return window.result
    finally:
        del window
