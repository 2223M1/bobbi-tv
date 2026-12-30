"""Six native buttons, one verified track table. Changing page never reopens Kodi."""
from dataclasses import dataclass
import re
from uuid import uuid4

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_platform.i18n import is_english
from lib.services.native_streams import PROPERTIES, external_marker, mounted_ass_scripts, snapshot

PAGE = 6
# Each button keeps the full spoken caption. Its visual columns and checkmark
# share the same slot and are invalidated with the caption on every visit.
ROW_KEYS = tuple(tuple(Keys.STREAM_ROWS + str(i) + field for field in ('', '.Language', '.Detail', '.Current'))
                 for i in range(PAGE))
WINDOWS = {'subtitle': 1144, 'audio': 1145}
_LANG = {
    code: (zh, en)
    for codes, zh, en in (
        ('ar ara', '阿拉伯语', 'Arabic'), ('bg bul', '保加利亚语', 'Bulgarian'),
        ('ca cat', '加泰罗尼亚语', 'Catalan'), ('cmn', '普通话', 'Mandarin'),
        ('cs ces cze', '捷克语', 'Czech'), ('da dan', '丹麦语', 'Danish'),
        ('de deu ger', '德语', 'German'), ('el ell gre', '希腊语', 'Greek'),
        ('en eng', '英语', 'English'), ('es spa', '西班牙语', 'Spanish'),
        ('et est', '爱沙尼亚语', 'Estonian'), ('fa fas per', '波斯语', 'Persian'),
        ('fi fin', '芬兰语', 'Finnish'), ('fr fra fre', '法语', 'French'),
        ('he heb', '希伯来语', 'Hebrew'), ('hi hin', '印地语', 'Hindi'),
        ('hr hrv', '克罗地亚语', 'Croatian'), ('hu hun', '匈牙利语', 'Hungarian'),
        ('id ind', '印尼语', 'Indonesian'), ('is isl ice', '冰岛语', 'Icelandic'),
        ('it ita', '意大利语', 'Italian'), ('ja jpn', '日语', 'Japanese'),
        ('ko kor', '韩语', 'Korean'), ('ku kur', '库尔德语', 'Kurdish'),
        ('lt lit', '立陶宛语', 'Lithuanian'), ('lv lav', '拉脱维亚语', 'Latvian'),
        ('mk mkd mac', '马其顿语', 'Macedonian'), ('ml mal', '马拉雅拉姆语', 'Malayalam'),
        ('mn mon', '蒙古语', 'Mongolian'), ('ms msa may', '马来语', 'Malay'),
        ('nl nld dut', '荷兰语', 'Dutch'), ('no nor nb nob nn nno', '挪威语', 'Norwegian'),
        ('pl pol', '波兰语', 'Polish'), ('pt por', '葡萄牙语', 'Portuguese'),
        ('ro ron rum', '罗马尼亚语', 'Romanian'), ('ru rus', '俄语', 'Russian'),
        ('sk slk slo', '斯洛伐克语', 'Slovak'), ('sl slv', '斯洛文尼亚语', 'Slovenian'),
        ('sr srp', '塞尔维亚语', 'Serbian'), ('sv swe', '瑞典语', 'Swedish'),
        ('th tha', '泰语', 'Thai'), ('tr tur', '土耳其语', 'Turkish'),
        ('uk ukr', '乌克兰语', 'Ukrainian'), ('vi vie', '越南语', 'Vietnamese'),
        ('yue', '粤语', 'Cantonese'), ('zh chi zho chs cht', '中文', 'Chinese'),
    )
    for code in codes.split()
}
_PRIVATE = re.compile(r'://|\\|(?:^|[\s:(])/[^ /]|/[^ /]+/|%2f|%5c|[a-f0-9]{32,}', re.I)
_CACHE_FILE = re.compile(r'([a-f0-9]{32})(?:\.zh)?\.(ass|ssa|srt|vtt)', re.I)
_CACHE_LABEL = re.compile(r'([a-f0-9]{32})(?:\.zh)?', re.I)
_SUBTITLE_EXTENSION = re.compile(r'\.(ass|ssa|srt|vtt|sub|idx|sup|ttml)$', re.I)


def _text(value):
    if not isinstance(value, str) or _PRIVATE.search(value):
        return ''
    return ' '.join(value[:100].split()).replace('[', '［').replace(']', '］')


def _attachment_formats(session, request):
    # Stock GetProperties reports a name and flags but no subtitle codec.
    # Only associate a cache stem with formats from this exact playback.
    if not session or not request or session.get('request_id') != request:
        return {}
    paths = (session.get('data') or {}).get('subtitles_path')
    paths = list(paths) if isinstance(paths, (list, tuple)) else []
    if isinstance(session.get('subtitle'), dict):
        paths.append(session['subtitle'].get('file'))
    formats = {}
    for path in paths:
        if isinstance(path, str):
            match = _CACHE_FILE.fullmatch(path.replace('\\', '/').rsplit('/', 1)[-1])
            if match:
                stem, codec = match[1].lower(), match[2].upper()
                formats[stem] = codec if formats.get(stem, codec) == codec else ''
    return formats


def _subtitle_label(name, codec, marker, formats):
    title = name.strip() if isinstance(name, str) else ''
    external = False
    for suffix in (marker, '(External)'):
        if suffix and title.casefold().endswith(suffix.casefold()):
            title = title[:-len(suffix)].strip()
            external = True
            break
    extension = _SUBTITLE_EXTENSION.search(title)
    if extension:
        return '', codec or extension[1].upper(), True
    cached = _CACHE_LABEL.fullmatch(title)
    if cached:
        return '', codec or (formats or {}).get(cached[1].lower(), ''), True
    return _text(title), codec, external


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


def _row(row, current, en, *, audio=False, marker='', formats=None, script=None):
    language = _text(row.get('language')) or 'UND'
    names = _LANG.get(language.casefold().replace('_', '-').split('-')[0], (language, language))
    codec = _text(row.get('codec')).upper()
    if audio:
        name = _text(row.get('name'))
        details = _audio_label(name, codec, row.get('channels'))
    elif script:
        language = script
        names = (('简体中文', 'Simplified Chinese') if script == 'sc' else ('繁体中文', 'Traditional Chinese'))
        name, codec = '', 'ASS'
        details = (('外挂字幕', 'External')[en], codec)
    else:
        name, codec, external = _subtitle_label(row.get('name'), codec, marker, formats)
        flag = ((row.get('isforced') is True and name.casefold() in ('forced', '强制', '強制'))
                or (row.get('isimpaired') is True and name.casefold() in ('sdh', 'hearing impaired')))
        details = (('外挂字幕', 'External')[en] if external else '', '' if flag else name, codec)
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
    def __init__(self, rpc, window, kind, panel, video, *, session=None):
        self.rpc, self.window, self.kind, self.panel = rpc, window, kind, panel
        self.number = WINDOWS[kind]
        self.video = video
        self.observed = video.player_id, video.file_key
        self.en = is_english()
        self.marker = external_marker() if kind == 'subtitle' else ''
        self.session = (session if kind == 'subtitle' and video.request and session
                        and session.get('request_id') == video.request
                        and (session.get('data') or {}).get('url') == video.file_key[-1] else None)
        self.formats = _attachment_formats(session, video.request) if kind == 'subtitle' else {}
        self.words = ()
        self.page = 0
        self.view = ''
        self._published = {}
        self._replace(snapshot(rpc, kind, 'standard', observed=self.observed))

    def _replace(self, seen):
        self.seen = seen
        current = None if seen['visible'] is False else seen['current']
        self.scripts = mounted_ass_scripts(self.session, seen['rows'], self.marker)
        self.rows = [_row(row, current, self.en, audio=self.kind == 'audio', marker=self.marker,
                          formats=self.formats, script=self.scripts.get(row['index'])) for row in seen['rows']]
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
        if (seen['proof'] != self.seen['proof']
                or self.scripts != mounted_ass_scripts(self.session, seen['rows'], self.marker)):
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
        visible = self.filtered[start:start + PAGE]
        pages = (len(self.filtered) + PAGE - 1) // PAGE
        if not self.rows:
            status = ('没有可选轨道', 'No tracks available')[self.en]
        elif not visible:
            status = ('未找到匹配的轨道', 'No matching tracks')[self.en]
        elif pages > 1:
            status = f'{self.page + 1} / {pages}   ·   ' + ('左右翻页', 'Left or right to turn pages')[self.en]
        else:
            status = ('确定选择   ·   返回关闭', 'Select a track   ·   Back to close')[self.en]
        fields = {}
        for slot, keys in enumerate(ROW_KEYS):
            if slot < len(visible):
                row = visible[slot]
                values = (row.caption, row.language, row.detail, 'true' if row.current else '')
            else:
                values = ('',) * len(keys)
            fields.update(zip(keys, values))
        fields[Keys.STREAM_STATUS] = status
        fields[Keys.STREAM_PAGED] = 'true' if pages > 1 else ''
        fields[Keys.STREAM_FILTERED] = 'true' if self.words else ''

        require_current()
        # Retire the owner token before painting. Clearing Home's StreamView
        # here would hide rows 2-6 and route Down to the Online button.
        # In-flight OK presses still carry the old, already retired token.
        self.view = ''
        for key, value in fields.items():
            if self._published.get(key) != value:
                self.window.setProperty(key, value)
        require_current()
        if not self._published:
            self.window.setProperty(Keys.STREAM_PANEL_READ, self.panel)
        self._published, self.visible = fields, visible
        self.view = uuid4().hex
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
        if action != 'toggle' and self.scripts != mounted_ass_scripts(self.session, current['rows'], self.marker):
            return False
        require_current()
        if self.rpc(method, dict(params, playerid=current['player'])) != 'OK':
            raise RuntimeError('OSD_TRACK_UNCONFIRMED')
        return True
