"""Six native buttons, one verified track table. Changing page never reopens Kodi."""
from dataclasses import dataclass
import re
from uuid import uuid4

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_platform.i18n import is_english
from lib.services.native_streams import PROPERTIES, snapshot

PAGE = 6
# Each button keeps the full spoken caption. Its visual columns and checkmark
# share the same slot and are invalidated with the caption on every visit.
ROW_KEYS = tuple(tuple(Keys.STREAM_ROWS + str(i) + field for field in ('', '.Language', '.Detail', '.Current'))
                 for i in range(PAGE))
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


# Kodi may add a layout to the supplied title, e.g. "Commentary - FLAC 5.1(side)".
# Only hide a second description when the reported codec and channel count agree.
_LAYOUT = re.compile(r'(?:(.+?) )?(mono|stereo|[1-9]\.[0-9](?:\([a-z]+\))?)', re.I)


def _audio_label(title, codec, count):
    display = 'PCM' if codec.startswith('PCM_') else {'TRUEHD': 'TrueHD'}.get(codec, codec)
    channels = f'{count} ch' if type(count) is int and 0 < count <= 64 else ''
    prefix, _, suffix = title.rpartition(' - ')
    if suffix.casefold() == '0 channels':
        title = prefix
    match = _LAYOUT.fullmatch(suffix)
    if match and channels:
        family, layout = match.groups()
        layout = layout.casefold()
        size = {'stereo': 2, 'mono': 1}.get(layout)
        if size is None:
            size = int(layout[0]) + int(layout[2])
        if size == count and (not family or (display and family.upper().split('-')[0] == display.upper())):
            title = prefix
            display = ' '.join(filter(None, (family or display, layout)))
            channels = ''
    # Drop the prefix only for a complete repeated field. Keep additions like
    # "TrueHD Atmos" or the edition name, even on a track with the same codec.
    label, _, rest = title.partition(' · ')
    if label and label.casefold() in (codec.casefold(), display.split(' ')[0].casefold()):
        title = rest
    return display, channels, title


@dataclass(frozen=True)
class TrackRow:
    index: int
    caption: str
    language: str
    detail: str
    current: bool
    search: str


def _row(row, current, en, *, audio=False):
    language = _text(row.get('language')) or 'UND'
    names = _LANG.get(language.casefold().split('-')[0], (language, language))
    name, codec = _text(row.get('name')), _text(row.get('codec')).upper()
    channels = row.get('channels')
    details = _audio_label(name, codec, channels) if audio else (name, codec)
    parts = [names[en], *details]
    if row.get('isforced') is True:
        parts.append(('强制', 'Forced')[en])
    if row.get('isimpaired') is True:
        parts.append('SDH')
    fields = list(dict.fromkeys(x for x in parts if x))
    index = row['index']
    selected = type(current) is int and current == index
    prefix = ('当前 · ', 'Current · ')[en] if selected else ''
    caption = ' · '.join(fields)
    return TrackRow(index, f'{prefix}{index + 1}   {caption}', f'{index + 1}   {fields[0]}',
                    ' · '.join(fields[1:]), selected, ' '.join((*names, language, name, codec, caption)).casefold())


class Tracks:
    def __init__(self, rpc, window, kind, panel, video):
        self.rpc, self.window, self.kind, self.panel = rpc, window, kind, panel
        self.number = WINDOWS[kind]
        self.video = video
        self.observed = video.player_id, video.file_key
        self.en = is_english()
        self.words = ()
        self.page = 0
        self.view = ''
        self._replace(snapshot(rpc, kind, 'standard', observed=self.observed))

    def _replace(self, seen):
        self.seen = seen
        current = None if seen['visible'] is False else seen['current']
        self.rows = [_row(row, current, self.en, audio=self.kind == 'audio') for row in seen['rows']]
        self._filter()
        last = max(0, (len(self.filtered) - 1) // PAGE)
        self.page = next((i // PAGE for i, row in enumerate(self.filtered) if row.current), min(self.page, last))

    def refresh(self, require_current, *, poll=False):
        if poll:
            # Kodi can change subtitle visibility without announcing AVChange.
            # Check only the active choice until there is evidence of a change.
            key = PROPERTIES[self.kind][1]
            fields = [key] + (['subtitleenabled'] if self.kind == 'subtitle' else [])
            props = self.rpc('Player.GetProperties', dict(playerid=self.observed[0], properties=fields))
            current = (props.get(key) or {}).get('index')
            if (type(current) is type(self.seen['current']) and current == self.seen['current']
                    and (self.kind == 'audio' or props.get('subtitleenabled') is self.seen['visible'])):
                return False
        seen = snapshot(self.rpc, self.kind, 'standard', observed=self.observed)
        if seen['proof'] != self.seen['proof']:
            require_current()
            self._replace(seen)
            self.publish(require_current)
            return True
        return False

    def selected_stream(self):
        current = self.seen['current']
        return next((row for row in self.seen['rows'] if type(current) is int and row['index'] == current), {})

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
        for slot, keys in enumerate(ROW_KEYS):
            if slot < len(self.visible):
                row = self.visible[slot]
                values = (row.caption, row.language, row.detail, 'true' if row.current else '')
            else:
                values = ('',) * len(keys)
            for key, value in zip(keys, values):
                self.window.setProperty(key, value)
        self.window.setProperty(Keys.STREAM_STATUS, status)
        self.window.setProperty(Keys.STREAM_PAGED, 'true' if pages > 1 else '')
        self.window.setProperty(Keys.STREAM_FILTERED, 'true' if self.filtered is not self.rows else '')
        require_current()
        self.view = uuid4().hex
        self.window.setProperty(Keys.STREAM_PANEL_READ, self.panel)
        self.window.setProperty(Keys.STREAM_VIEW, self.view)

    def _filter(self):
        self.filtered = ([row for row in self.rows if all(w in row.search for w in self.words)]
                         if self.words else self.rows)

    def filter(self, query, require_current):
        self.words = query.casefold().split()
        self._filter()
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
            index = self.visible[int(action)].index
            if self.kind == 'audio':
                method, params = 'Player.SetAudioStream', {'stream': index}
            else:
                method, params = 'Player.SetSubtitle', {'subtitle': index, 'enable': True}
        else:
            raise ValueError('OSD_BAD_TRACK')
        current = snapshot(self.rpc, self.kind, 'standard')
        if self.seen['proof'] != current['proof']:
            return False
        require_current()
        if self.rpc(method, dict(params, playerid=current['player'])) != 'OK':
            raise RuntimeError('OSD_TRACK_UNCONFIRMED')
        return True
