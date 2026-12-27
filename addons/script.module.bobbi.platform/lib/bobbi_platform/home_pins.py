"""Choose typed Home sources on demand. The skin owns the closed route table."""
from contextlib import closing
import re
from typing import NamedTuple
from urllib.parse import urlencode


class Pin(NamedTuple):
    kind: str
    query: str
    title: str


def _name(value, fallback):
    # Only display text enters Skin.SetString. Source credentials, locations,
    # Kodi markup and builtin argument delimiters never leave the registry.
    value = str(value or '').strip()
    if re.search(r'[/\\@=$&?\[\]]|(?:token|password|api_key)\b', value, re.I):
        return fallback
    return ' '.join(re.sub(r'[^\w .·–—-]', ' ', value).split())[:42] or fallback


def choose_pin(dialog, binding, current, *, english=False):
    """Catalog shortcuts need no I/O. Only choosing a single library asks a server."""
    def tr(zh, en):
        return en if english else zh

    def pick(heading, choices):
        if not current() or not choices:
            return None
        selected = dialog.select(heading, [label for _, label in choices])
        return choices[selected][0] if current() and 0 <= selected < len(choices) else None

    heading = tr('钉选到主页', 'Pin to Home')
    kinds = [
        ('server', tr('媒体服务器', 'Media server')),
        ('library', tr('本地、USB 与共享文件夹', 'Local, USB & shared folders')),
        ('drives', tr('我的网盘', 'Cloud drives')),
        ('wall', tr('影视海报库 · 最近添加', 'Poster Catalog · Recently Added')),
        ('collection', tr('电影合集 · TMDB 编号', 'Movie collection · TMDB ID')),
    ]
    kind = pick(heading, kinds)
    if not kind:
        return None
    if kind in ('drives', 'wall'):
        return Pin(kind, '', dict(kinds)[kind])
    if kind == 'collection':
        ref = dialog.input(tr('输入 TMDB 合集编号', 'Enter the TMDB collection ID')).strip()
        if not current() or not ref:
            return None
        if not re.fullmatch('[1-9][0-9]{0,8}', ref):
            dialog.ok(heading, tr('请填写有效的数字编号。', 'Enter a valid numeric ID.'))
            return None
        fallback = tr('电影合集 ', 'Collection ') + ref
        name = dialog.input(tr('栏目名称', 'Row title'), defaultt=fallback)
        return Pin(kind, ref, _name(name, fallback)) if current() and name.strip() else None

    from .libraries import ProfileRegistryGate
    from .server_online import protocol
    path = binding.root() / 'libraries.sqlite3'
    try:
        if not path.is_file():
            raise FileNotFoundError
        with closing(ProfileRegistryGate(binding.root(), current).open(read_only=True, timeout=0.2)) as store:
            def eligible(source):
                if kind == 'library':
                    return source.kind in ('vfs', 'catalog')
                return (source.kind == 'media_server' and source.password
                        and source.metadata.get('provider') in ('emby', 'jellyfin', 'plex'))

            sources = [(s, _name(s.name, dict(kinds)[kind])) for s in store.sources() if eligible(s)]
            if not sources:
                raise FileNotFoundError
            source = pick(dict(kinds)[kind], sources)
            if source is None:
                return None
            if not re.fullmatch('[a-f0-9]{32}', source.id):
                raise ValueError('INVALID_SOURCE')
            title = _name(source.name, dict(kinds)[kind])
            if kind == 'library':
                result = Pin(kind, source.id, title)
            else:
                provider = source.metadata['provider']
                sections = [
                    ('recent', tr('最近添加', 'Recently Added')),
                    ('collections', tr('合集', 'Collections')),
                    ('library', tr('选择单个媒体库', 'Choose a library')),
                ]
                if protocol(provider).favorites:
                    sections.extend([('favorites', tr('收藏', 'Favorites')), ('nextup', tr('接着看', 'Next Up'))])
                section = pick(title, sections)
                if section is None:
                    return None
                query = dict(provider=provider, source=source.id, section=section)
                label = dict(sections)[section]
                if section == 'library':
                    from bobbi_core.server_ref import identifier
                    from .emby_dynamic import libraries
                    options = [(identifier(key), _name(name, label))
                               for key, name in libraries(store, source, current=current)]
                    if not options:
                        raise ValueError('NO_LIBRARIES')
                    key = pick(title, options)
                    if not key:
                        return None
                    query['library'] = key
                    label = dict(options)[key]
                result = Pin(kind, urlencode(query), title + ' · ' + label)
            if current() and store.get(source.id) == source and current():
                return result
            raise ValueError('SOURCE_CHANGED')
    except (ValueError, OSError, RuntimeError):
        if current():
            dialog.ok(heading, tr('暂无可用来源，请在资料库添加来源或重新连接。原栏目已保留。',
                                  'Add or reconnect a source in Library. The existing row was kept.'))
    return None


def apply_pin(key, value, set_bool, set_string, reset):
    # The caller guards every write with the original profile. Disable first
    # so an interrupted replacement can never mix an old source with a new ID.
    reset(key)
    for field, text in zip(('Kind', 'Query', 'Title'), value or ('', '', '')):
        if text:
            set_string(key + field, text)
        else:
            reset(key + field)
    if value is not None:
        set_bool(key, True)
