"""Six native buttons, one verified track table. Changing page never reopens Kodi."""
from uuid import uuid4

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_platform.i18n import is_english
from lib.services.native_streams import snapshot

PAGE = 6
WINDOWS = {'subtitle': 1144, 'audio': 1145}
_LANG = {
    'chi': ('中文', 'Chinese'), 'zho': ('中文', 'Chinese'), 'zh': ('中文', 'Chinese'),
    'eng': ('英语', 'English'), 'en': ('英语', 'English'),
    'jpn': ('日语', 'Japanese'), 'ja': ('日语', 'Japanese'),
    'kor': ('韩语', 'Korean'), 'ko': ('韩语', 'Korean'),
    'fra': ('法语', 'French'), 'fre': ('法语', 'French'),
    'deu': ('德语', 'German'), 'ger': ('德语', 'German'), 'spa': ('西班牙语', 'Spanish'),
    'yue': ('粤语', 'Cantonese'), 'cmn': ('普通话', 'Mandarin'),
}


def _text(value):
    if not isinstance(value, str) or '://' in value:
        return ''
    return ' '.join(value[:100].split()).replace('[', '［').replace(']', '］')


def _row(row, current, en):
    language = _text(row.get('language')) or 'UND'
    names = _LANG.get(language.casefold().split('-')[0], (language, language))
    channels = row.get('channels')
    parts = [names[en], _text(row.get('name')), _text(row.get('codec')).upper(),
             f'{channels} ch' if type(channels) is int and 0 < channels <= 64 else '']
    if row.get('isforced') is True:
        parts.append(('强制', 'Forced')[en])
    if row.get('isimpaired') is True:
        parts.append('SDH')
    caption = ' · '.join(dict.fromkeys(x for x in parts if x))
    prefix = ('当前 · ', 'Current · ')[en] if current == row['index'] else ''
    return row['index'], f"{prefix}{row['index'] + 1}   {caption}", ' '.join((*names, language, caption)).casefold()


class Tracks:
    def __init__(self, rpc, window, kind, panel, video):
        self.rpc, self.window, self.kind, self.panel = rpc, window, kind, panel
        self.number = WINDOWS[kind]
        self.seen = snapshot(rpc, kind, 'standard', observed=(video.player_id, video.file_key))
        current = None if self.seen['visible'] is False else self.seen['current']
        self.en = is_english()
        self.rows = [_row(row, current, self.en) for row in self.seen['rows']]
        self.filtered = self.rows
        self.page = next((i // PAGE for i, row in enumerate(self.rows) if row[0] == current), 0)
        self.view = ''

    def publish(self, require_current):
        start = self.page * PAGE
        self.visible = self.filtered[start:start + PAGE]
        pages = (len(self.filtered) + PAGE - 1) // PAGE
        if not self.rows:
            status = ('没有可选轨道', 'No tracks available')[self.en]
        elif not self.visible:
            status = ('未找到匹配的轨道', 'No matching tracks')[self.en]
        elif pages > 1:
            status = f'{self.page + 1} / {pages}   ·   ' + ('左右翻页', 'Left or right to turn pages')[self.en]
        else:
            status = ('确定选择   ·   返回关闭', 'Select a track   ·   Back to close')[self.en]
        require_current()
        self.window.clearProperty(Keys.STREAM_VIEW)
        for slot in range(PAGE):
            caption = self.visible[slot][1] if slot < len(self.visible) else ''
            self.window.setProperty(Keys.STREAM_ROWS + str(slot), caption)
        self.window.setProperty(Keys.STREAM_STATUS, status)
        self.window.setProperty(Keys.STREAM_PAGED, 'true' if pages > 1 else '')
        self.window.setProperty(Keys.STREAM_FILTERED, 'true' if self.filtered is not self.rows else '')
        require_current()
        self.view = uuid4().hex
        self.window.setProperty(Keys.STREAM_PANEL_READ, self.panel)
        self.window.setProperty(Keys.STREAM_VIEW, self.view)

    def filter(self, query, require_current):
        words = query.strip().casefold().split()
        self.filtered = [row for row in self.rows if all(w in row[2] for w in words)] if words else self.rows
        self.page = 0
        self.publish(require_current)

    def turn(self, delta, require_current):
        pages = (len(self.filtered) + PAGE - 1) // PAGE
        if pages > 1:
            self.page = (self.page + delta) % pages
            self.publish(require_current)

    def choose(self, action, require_current):
        # Compare the exact file, full ordered table, selected row and Off
        # state. A phone pick made while this popover was open wins.
        if action == 'toggle' and self.kind == 'subtitle' and self.rows:
            method = 'Player.SetSubtitle'
            params = {'subtitle': 'off' if self.seen['visible'] else 'on'}
        elif len(action) == 1 and action in '012345' and int(action) < len(self.visible):
            index = self.visible[int(action)][0]
            if self.kind == 'audio':
                method, params = 'Player.SetAudioStream', {'stream': index}
            else:
                method, params = 'Player.SetSubtitle', {'subtitle': index, 'enable': True}
        else:
            raise ValueError('OSD_BAD_TRACK')
        current = snapshot(self.rpc, self.kind, 'standard')
        if self.seen['proof'] != current['proof']:
            raise ValueError('OSD_TRACKS_CHANGED')
        require_current()
        self.rpc(method, dict(params, playerid=current['player']))
