import xbmcgui

from lib.gui.base_window import BaseWindow
from lib.cinema.source_filters import menu_kind
from lib.utils.kodi.utils import translation


def _tr(po_id, zh_fallback):
    val = translation(po_id)
    return val if isinstance(val, str) and val and val != str(po_id) else zh_fallback


class FilterTypeWindow(BaseWindow):
    def __init__(self, xml_file, location):
        super().__init__(xml_file, location, None)
        self.selected_type = None

    def onInit(self):
        self.list_control = self.getControl(2000)
        self.list_control.reset()

        active = getattr(self, 'active_kinds', set())
        groups = getattr(self, 'allow_release_groups', True)
        # Methods with a sub-menu show its current state; single-action rows
        # act as toggles. Keep a selected group reachable even on non-anime.
        marks = {menu_kind(kind) for kind in active}
        focus = None
        preferred = getattr(self, 'preferred_kind', None)
        position = 0
        for kind, po, fallback in (
            ('chinese_subtitles', 91172, '仅看标注中文字幕的片源'),
            ('quality', 91173, '清晰度'), ('provider', 91174, '压制组'),
            ('indexer', 91175, '源库或来源站点'), ('delivery', 91871, '按播放方式筛选'),
            ('language', 91176, '语言'),
            ('reset', 91180, '清除筛选，显示全部'),
        ):
            if kind == 'provider' and not groups and kind not in marks:
                continue
            label = _tr(po, fallback)
            item = xbmcgui.ListItem(label=label, offscreen=True)
            if kind in marks:
                item.setProperty('filter_active', 'true')
                if focus is None:
                    focus = position
            if kind == preferred:
                focus = position
            item.setProperty("type", kind)
            self.list_control.addItem(item)
            position += 1

        if focus is None:
            self.set_default_focus(self.list_control, 2000, control_list_reset=True)
        else:
            self.list_control.selectItem(focus)
            self.setFocus(self.list_control)

    def handle_action(self, action_id, control_id=None):
        if action_id == 7:  # Select
            selected_item = self.list_control.getSelectedItem()
            if selected_item:
                self.selected_type = selected_item.getProperty("type")
            self.close()
        elif action_id in (2, 9, 10, 13, 92):  # Back/Escape
            self.close()
