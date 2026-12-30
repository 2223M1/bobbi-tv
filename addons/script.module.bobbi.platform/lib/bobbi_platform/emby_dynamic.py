"""Emby, Jellyfin and Plex as one online Kodi directory. No scanner, history writer or player owner."""
import time
from urllib.parse import urlencode

from bobbi_core.catalog_display import wide_title
from bobbi_core.library_contract import LibraryError
from bobbi_core.playback_request import SelectionChanged
from bobbi_core.server_ref import identifier
from .emby_directory_fence import (
    EmbyDirectoryFence,
    EmbyHomeRailFence,
    FOCUS_TICKET_PROPERTY,
    HOME_RAIL_TOTAL_BUDGET_SECONDS,
    HOME_REGISTRY_TIMEOUT_SECONDS,
    HOME_SOURCE_MAX_BUDGET_SECONDS,
    MAX_PAGE,
    PAGE,
    VISIBLE_PAGE_HANDOFF,
    VisiblePage,
    collect_home_sources,
    directory_cancelled,
    home_source_budget,
    profile_tag as _profile_tag,
    resolve_emby_source,
    same_source as _same_source,
)
from .server_progress import TICKS_PER_SECOND, ticks_to_seconds
from .i18n import is_english
from .pan_accounts import PanError, SERVER_PROVIDERS
from .server_online import connection, initial_progress, online_client, protocol
from .pan_tokens import page_number
from .paths import ProfileBinding

BASE = 'plugin://plugin.video.bobbi.library/?'
FOLDERS = {'Folder', 'CollectionFolder', 'BoxSet', 'Series', 'Season', 'UserView', 'Genre'}
LEAVES = {'Movie': 'movie', 'Episode': 'episode', 'Video': 'video', 'MusicVideo': 'musicvideo',
          'Trailer': 'video'}
_FOCUS = FOCUS_TICKET_PROPERTY
_VisiblePage = VisiblePage
_home_source_budget = home_source_budget
_home_sources = collect_home_sources
take_visible_page = VISIBLE_PAGE_HANDOFF.take


def __getattr__(name):
    if name == '_visible_page':
        return VISIBLE_PAGE_HANDOFF.peek()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def _t(zh_text: str, en_text: str) -> str:
    return en_text if is_english() else zh_text


def link(**params):
    return BASE + urlencode(params)


def clean(value, limit, fallback=''):
    if not isinstance(value, str):
        return fallback
    # Server strings are display text, never Kodi markup or built-in commands.
    return ''.join(c if ord(c) >= 32 else ' ' for c in value[:limit]).strip().replace('[', '［').replace(']', '］') or fallback


def version_labels(versions, *, resolutions=None):
    """Distinguish only otherwise identical labels, using this item response."""
    names, facts = [], []
    for media in versions:
        name = clean(media.get('Name'), 160) or clean(media.get('Container'), 50) or _t('原片', 'Original')
        names.append(name)
        tracks = media.get('MediaStreams')
        tracks = [t for t in tracks[:256] if isinstance(t, dict)] if isinstance(tracks, list) else []
        video = next((t for t in tracks if t.get('Type') == 'Video'), {})
        width, height = video.get('Width'), video.get('Height')
        resolution = (f'{width}×{height}' if all(type(v) is int and 0 < v <= 32768 for v in (width, height)) else '')
        if resolutions is not None:
            resolutions.append(resolution or name)
        ticks = media.get('RunTimeTicks')
        duration = _fmt_clock(ticks / TICKS_PER_SECOND) if type(ticks) is int and 0 < ticks < TICKS_PER_SECOND * 864000 else ''
        langs = ', '.join(dict.fromkeys(clean(t.get('Language'), 16) for t in tracks
                            if t.get('Type') == 'Audio' and clean(t.get('Language'), 16)))
        facts.append((resolution, duration, langs, clean(video.get('Codec'), 16).upper(),
                      clean(media.get('Container'), 16).upper()))
    labels = list(names)
    for i, name in enumerate(names):
        peers = [j for j, n in enumerate(names) if j != i and n.casefold() == name.casefold()]
        parts = []
        for col, v in enumerate(facts[i]):
            if not peers:
                break
            if v and any(facts[j][col] != v for j in peers):
                if v.casefold() != name.casefold():
                    parts.append(v)
                peers = [j for j in peers if facts[j][col] == v]
        labels[i] = ' · '.join([name] + parts)
    return ['%d · %s' % (i + 1, label) for i, label in enumerate(labels)]


def menu_account(store, source):
    """An alias is display only. Scope the existing write to the card's source."""
    import re
    from bobbi_core.library_labels import visible_name
    if not callable(getattr(store, 'sources', None)):
        return ''
    server = source.metadata.get('server_id')
    saved = (s for s, _ in store.server_directory()) if hasattr(store, 'server_directory') else store.sources()
    accounts = sorted((s for s in saved if server and s.kind == 'media_server'
        and s.metadata.get('provider') == source.metadata['provider'] and s.metadata.get('server_id') == server
        and s.metadata.get('user_id') and s.password), key=lambda s:s.id)
    if len({s.metadata['user_id'] for s in accounts}) < 2:
        return ''
    def alias(s):
        name = visible_name(s.name)
        sensitive = [s.id, server, s.metadata.get('user_id')]
        if (not name or any(str(v).casefold() in name.casefold() for v in sensitive if v and len(str(v)) >= 6)
                or name in sensitive or re.search(r'(?:[\w-]+\.)+[a-zA-Z]{2,}|\d+\.\d+\.\d+\.\d+|[a-fA-F0-9]{16,}|:', name)):
            return ''
        return name[:60]
    name = alias(source)
    if name and sum(alias(s).casefold() == name.casefold() for s in accounts) == 1:
        return name
    n = next((i for i, s in enumerate(accounts, 1) if s.id == source.id), None)
    return _t(f'账号 {n}', f'Account {n}') if n else ''


def _fmt_clock(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f'{hours:d}:{minutes:02d}:{secs:02d}'
    return f'{minutes:02d}:{secs:02d}'


def _user_state(row: dict) -> tuple[float, bool, bool, int]:
    data = row.get('UserData')
    if not isinstance(data, dict):
        return 0.0, False, False, 0
    played = bool(data.get('Played') is True)
    favorite = bool(data.get('IsFavorite') is True)
    ticks = data.get('PlaybackPositionTicks')
    raw_ticks = ticks if type(ticks) is int and 0 < ticks < 2**63 else 0
    duration = row.get('RunTimeTicks')
    within_file = not (type(duration) is int and duration > 0 and raw_ticks >= duration)
    resume_sec = ticks_to_seconds(raw_ticks) if (raw_ticks and not played and within_file) else 0.0
    return resume_sec, played, favorite, raw_ticks


def _resume_cut(entry, media):
    from hashlib import sha256
    return sha256((entry + ':' + media).encode('ascii')).hexdigest()


def projection(row):
    ident = identifier(row.get('Id'))
    title = clean(row.get('Name'), 512)
    if not title:
        raise PanError('PAN_REPLY_INVALID')
    kind = row.get('Type')
    folder = row.get('IsFolder') is True or kind in FOLDERS
    if not folder and kind not in LEAVES:
        return None
    info = dict(title=title, mediatype=LEAVES.get(kind, {'Series': 'tvshow', 'Season': 'season'}.get(kind, 'video')))
    for field, key, maximum in [('ProductionYear', 'year', 9999), ('IndexNumber', 'episode', 99999),
                                ('ParentIndexNumber', 'season', 9999)]:
        value = row.get(field)
        if key in ('season', 'episode') and kind != 'Episode':
            continue
        if type(value) is int and 0 <= value <= maximum:
            info[key] = value
    plot = clean(row.get('Overview'), 4096)
    if plot:
        info['plot'] = plot
    if kind == 'Episode' and clean(row.get('SeriesName'), 512):
        info['tvshowtitle'] = clean(row['SeriesName'], 512)
    ticks = row.get('RunTimeTicks')
    if type(ticks) is int and 0 < ticks < 2**63:
        info['duration'] = ticks // TICKS_PER_SECOND
    genres = row.get('Genres')
    if isinstance(genres, list):
        names = [clean(g, 80) for g in genres[:16] if isinstance(g, str)]
        if names:
            info['genre'] = names
    data = row.get('UserData')
    if isinstance(data, dict) and type(data.get('Played')) is bool:
        info['playcount'] = int(data['Played'])  # Display only; do not write a Kodi library row.
    tags = row.get('ImageTags')
    return ident, title, folder, info, tags.get('Primary') if type(tags) is dict else None


def _card_playback(record, projected, source, revision, profile_tag, *, resume_on_open=False):
    """Read-only actions for this Emby item. Routes recheck profile, source and version on use."""
    ident, _, folder, info, _ = projected
    seconds, played, favorite, _ = _user_state(record)
    versions = record.get('MediaSources')
    single = False
    if isinstance(versions, list) and len(versions) == 1 and isinstance(versions[0], dict):
        try:
            single = bool(identifier(versions[0].get('Id')))
        except ValueError:
            pass
    can_resume = not folder and seconds > 0 and single
    fields = dict(source=source.id, revision=revision, profile=profile_tag)
    prefix = 'genre:' if record.get('Type') == 'Genre' else 'folder:'
    target = (link(action='emby_page', parent=prefix + ident, **fields) if folder else
              link(action='emby_play', id=ident, **fields,
                   **({'resume_mode': 'resume'} if resume_on_open and can_resume else {})))
    provider = getattr(source, 'metadata', {}).get('provider', 'emby')
    props = {'Bobbi.Emby.Authority': provider + '_server', 'Bobbi.Emby.SourceId': source.id,
             'Bobbi.Emby.SourceName': source.name}
    if wide_title(info.get('tvshowtitle') or info['title']):
        props['Bobbi.Title.Wide'] = 'true'
    if favorite:
        props['Bobbi.Emby.Favorite'] = 'true'
    label = ''
    if not folder and seconds > 0:
        label = (_t('继续 ', 'Resume ') if can_resume else _t('服务器条目进度 · ', 'Server item progress · ')) + _fmt_clock(seconds)
        if can_resume:
            duration = info.get('duration', 0)
            # Kodi turns ResumeTime into a native bookmark and asks where to
            # start before the plugin can verify the current user's edition.
            # Keep display progress separate; the resolved file alone gets StartOffset.
            props['Bobbi.Emby.ResumeSeconds'] = str(int(seconds))
            props['PercentPlayed'] = str(max(1, min(99, round(100*seconds/duration))) if duration else 1)
    elif not folder and played:
        label = _t('已看', 'Watched')
    return target, label, props, can_resume, played, favorite


def _content_type(media_types: list[str]) -> str:
    unique = set(media_types)
    if len(unique) == 1:
        only = next(iter(unique))
        return {
            'movie': 'movies',
            'tvshow': 'tvshows',
            'season': 'seasons',
            'episode': 'episodes',
        }.get(only, 'videos')
    return 'videos'


def _directory_cancelled(plugin, handle, stopped, clock=None, *, window=None):
    """Kodi listing cancellation adapter over the shared directory fence probe."""
    cancel_read = (
        (lambda: window.getProperty('Bobbi.CancelRead') == 'true')
        if window is not None
        else None
    )
    return directory_cancelled(
        lambda: plugin.addDirectoryItems(handle, [], 0),
        stopped,
        clock=(lambda: time.monotonic()) if clock is None else clock,
        cancel_read=cancel_read,
    )


def _query(parent, term, *, token):
    if parent == 'search':
        if (not 1 <= len(term) <= 120 or not term.isprintable() or token and token in term
                or '://' in term or any(field in term.lower() for field in ('api_key=', 'token=', 'password='))):
            raise PanError('PAN_ROUTE_REJECTED')
        return 'view:search:' + term
    if term:
        raise PanError('PAN_ROUTE_REJECTED')
    if parent == 'root':
        return parent
    if parent in ('recent', 'resume', 'nextup', 'favorites', 'collections', 'genres'):
        return 'view:' + parent
    kind, _, value = parent.partition(':')
    if kind in ('folder', 'genre', 'similar'):
        return ('' if kind == 'folder' else 'view:') + kind + ':' + identifier(value)
    raise PanError('PAN_ROUTE_REJECTED')


def libraries(store, source, *, current=lambda: True):
    """Read validated library IDs for the home editor, only on explicit demand."""
    before = store.source_snapshot(source.id)
    if before[0] != source or not current():
        raise PanError('PAN_ACCOUNT_CHANGED')
    client = online_client(connection(source))
    client.session.cancelled = lambda: not current()
    libraries = []
    with client.session.budget(8):
        client._identity(user_scoped_read=True)
        for page in range(1, 14):  # /Views is bounded to 256 rows by the wire adapter.
            if not current() or store.source_snapshot(source.id) != before:
                raise PanError('PAN_ACCOUNT_CHANGED')
            rows, total = client.page_rows('root', page, PAGE, display=True)
            libraries.extend((identifier(row['Id']), clean(row.get('Name'), 128))
                             for row in rows if row.get('IsFolder') and clean(row.get('Name'), 128))
            if page * PAGE >= total:
                break
    if not current() or store.source_snapshot(source.id) != before:
        raise PanError('PAN_ACCOUNT_CHANGED')
    return tuple(libraries)


class _KodiListingAdapter:
    """Production Kodi adapter satisfying the EmbyDirectoryFence listing port."""

    def __init__(self, xbmc, xbmcplugin, handle: int, *, window=None, stopped=None):
        self._xbmc = xbmc
        self._plugin = xbmcplugin
        self.handle = handle
        self.window = window
        self.has_handle = handle >= 0
        self._stopped = stopped if stopped is not None else (
            xbmc.Monitor().abortRequested if hasattr(xbmc, 'Monitor') else (lambda: False)
        )

    def is_aborted(self) -> bool:
        return bool(self._stopped())

    def cancel_read_active(self) -> bool:
        return self.window is not None and self.window.getProperty('Bobbi.CancelRead') == 'true'

    def dismissed(self) -> bool:
        try:
            return self.is_aborted() or self.cancel_read_active()
        except RuntimeError:
            return True

    def make_cancel_probe(self, stopped, clock):
        if not self.has_handle:
            return stopped
        return _directory_cancelled(self._plugin, self.handle, stopped, window=self.window)

    def focus_ticket(self) -> str:
        return self._xbmc.getInfoLabel(f'ListItem.Property({_FOCUS})')

    @staticmethod
    def set_item_property(card, key: str, value: str):
        card.setProperty(key, value)

    def set_category(self, category: str):
        self._plugin.setPluginCategory(self.handle, category)

    def set_content(self, content: str):
        self._plugin.setContent(self.handle, content)

    def submit_items(self, rows):
        return self._plugin.addDirectoryItems(self.handle, rows, len(rows))

    def end_directory(self, *, succeeded: bool, cache_to_disc: bool = False):
        self._plugin.endOfDirectory(self.handle, succeeded=succeeded, cacheToDisc=cache_to_disc)

    def browsing_recent(self):
        from .home_rails_meta import HOME_RAIL_CONTROL_IDS
        control = HOME_RAIL_CONTROL_IDS['emby_recent']
        try:
            label = self._xbmc.getInfoLabel
            return (label('System.CurrentControlID') == str(control)
                    and self._xbmc.getCondVisibility('Window.IsActive(home)') is True
                    and bool(label(f'Container({control}).ListItem.Property(Bobbi.Emby.SourceId)')))
        except (AttributeError, RuntimeError):
            return False

    def can_refresh_recent(self):
        from .home_rails_meta import HOME_RAIL_CONTROL_IDS
        control = HOME_RAIL_CONTROL_IDS['emby_recent']
        try:
            return (self._xbmc.getSkinDir() == 'skin.bobbi.cinema'
                    and self._xbmc.getCondVisibility(
                        'Window.IsActive(home) + !System.HasVisibleModalDialog + !Player.HasMedia + '
                        f'!Control.HasFocus({control}) + !Container({control}).IsUpdating + '
                        '!Skin.HasSetting(BobbiHideRail_emby_recent)') is True)
        except (AttributeError, RuntimeError):
            return False


def execute(handle, params, store, item, *, binding=None, previous=None, handoff=VISIBLE_PAGE_HANDOFF):
    import xbmc
    import xbmcgui
    import xbmcplugin
    from . import runtime
    binding = binding or ProfileBinding()
    dialog = xbmcgui.Dialog()
    request = dict(params)
    action = params['action']
    play = action == 'emby_play'
    mark = action == 'emby_mark'
    notice_only = action in ('emby_limit_notice', 'emby_jump')
    browsing = not (play or mark or notice_only)
    stopped = xbmc.Monitor().abortRequested
    window = xbmcgui.Window(10000) if browsing and handle >= 0 else None
    listing = _KodiListingAdapter(xbmc, xbmcplugin, handle, window=window, stopped=stopped)
    aborted = (
        _directory_cancelled(xbmcplugin, handle, stopped, window=window)
        if window is not None
        else stopped
    )

    def cancelled_at_boundary():
        return aborted(boundary=True) if window is not None else stopped()

    from .optimization import observe
    started, outcome = time.monotonic(), None
    submitted = False
    succeeded = False
    root = None
    fence = None
    label = _t('媒体服务器', 'Media Server')

    try:
        if (browsing and aborted()) or not binding.is_current():
            return
        root = binding.root()
        profile_tag = _profile_tag(root)
        source, rev, params = resolve_emby_source(store, action, params, profile_tag)

        saved = connection(source)
        provider = saved['provider']
        label = dict(SERVER_PROVIDERS)[provider]
        from .owned_playback import emby_source_scope
        emby_scope = emby_source_scope(
            provider=provider,
            source_id=source.id,
            generation=rev,
            server_id=saved['server_id'],
            user_id=saved['user_id'],
        )

        def read_invalidation(source_id, generation):
            snapshot = runtime.bind_call(root / 'runtime.json')(
                'emby_invalidation_status',
                {'source_id': source_id, 'generation': generation},
                1.0,
            )
            return snapshot.get('revision') if isinstance(snapshot, dict) else None

        def confirm_invalidation(source_id, generation, expected_revision):
            runtime.bind_call(root / 'runtime.json')(
                'emby_invalidation_status',
                {
                    'source_id': source_id,
                    'generation': generation,
                    'confirm': True,
                    'expected_revision': expected_revision,
                },
                1.0,
            )

        fence = EmbyDirectoryFence(
            listing=listing,
            binding=binding,
            store=store,
            source=source,
            revision=rev,
            browsing=browsing,
            aborted=aborted,
            clock=lambda: time.monotonic(),
            runtime_token_reader=lambda: runtime._registration(root / 'runtime.json')['token'],
            invalidation_reader=read_invalidation,
            invalidation_confirmer=confirm_invalidation,
            handoff=handoff,
        )
        is_current_source = fence.is_source_current
        current = fence.require_current

        def route(act, **fields):
            return link(action=act, source=source.id, revision=rev, profile=profile_tag, **fields)

        current()

        if action == 'emby_limit_notice':
            if set(params) - {'action', 'source', 'revision'}:
                raise PanError('PAN_ROUTE_REJECTED')
            submitted = True
            dialog.ok(
                label,
                _t(
                    '当前单次平铺列表已达上限（前 10,000 页 / 200,000 项）。\n请使用「搜索」输入更精确的关键词，或从媒体库按「剧集 → 季」分级进入浏览完整内容。',
                    'Reached the single flat-list browse cap (first 10,000 pages / 200,000 items).\nUse "Search" with a narrower keyword, or browse via Library -> Series -> Season to reach all items.',
                ),
            )
            outcome = 'ok'
            return

        if action == 'emby_jump':
            if set(params) - {'action', 'source', 'revision', 'parent', 'term', 'max_page'}:
                raise PanError('PAN_ROUTE_REJECTED')
            j_parent = params.get('parent', 'root')
            j_term = params.get('term', '')
            _query(j_parent, j_term, token=source.password)
            try:
                max_allowed = min(MAX_PAGE, max(1, int(params.get('max_page', str(MAX_PAGE)))))
            except ValueError as exc:
                raise PanError('PAN_ROUTE_REJECTED') from exc
            submitted = True
            prompt_lbl = _t(f'输入要跳转的页码 (1 - {max_allowed})', f'Enter Page Number (1 - {max_allowed})')
            raw_page = (
                dialog.numeric(0, prompt_lbl)
                if hasattr(dialog, 'numeric')
                else dialog.input(prompt_lbl)
            )
            raw_str = str(raw_page or '').strip()
            if not raw_str:
                return
            if not raw_str.isdigit() or not (1 <= int(raw_str) <= max_allowed):
                dialog.ok(label, _t(f'请输入 1 到 {max_allowed} 之间的有效页码。', f'Please enter a valid page between 1 and {max_allowed}.'))
                return
            current()
            j_fields = dict(parent=j_parent, page=int(raw_str))
            if j_term:
                j_fields['term'] = j_term
            xbmc.executebuiltin(f'Container.Update("{route("emby_page", **j_fields)}")')
            outcome = 'ok'
            return

        if mark:
            if set(params) != {'action', 'source', 'revision', 'id', 'op'}:
                raise PanError('PAN_ROUTE_REJECTED')
            entry = identifier(params['id'])
            op = params['op']
            if op not in ('played', 'unplayed', 'favorite', 'unfavorite'):
                raise PanError('PAN_ROUTE_REJECTED')
            call = runtime.bind_call(root / 'runtime.json')
            call('emby_user_state', {
                'source_scope': emby_scope,
                'item_id': entry,
                'operation': op,
            }, 12)
            current()
            submitted = True
            xbmc.executebuiltin('Container.Refresh')
            outcome = 'ok'
            return

        client = online_client(saved)
        rows = []
        if play:
            if set(params) - {'action', 'source', 'revision', 'id', 'resume_mode', 'resume_cut'} or 'id' not in params:
                raise PanError('PAN_ROUTE_REJECTED')
            resume_mode = params.get('resume_mode')
            if resume_mode is not None and resume_mode not in ('resume', 'start_over'):
                raise PanError('PAN_ROUTE_REJECTED')
            entry = identifier(params['id'])

            from .owned_playback import reserve_playback
            with reserve_playback(
                f'{provider}://{source.id}/{entry}',
                emby_scope,
                binding=binding,
                allow_starting=True,
            ) as reservation:
                with client.session.budget(12):
                    current()
                    client._identity()
                    current()
                    reservation.require_current()
                    detail = client._item(entry)
                versions = detail.get('MediaSources')
                if not isinstance(versions, list) or not 1 <= len(versions) <= 256:
                    raise PanError('PAN_MEDIA_UNSUPPORTED')
                ids = []
                for media in versions:
                    if type(media) is not dict:
                        raise PanError('PAN_REPLY_INVALID')
                    mid = identifier(media.get('Id'))
                    if mid in ids:
                        raise PanError('PAN_REPLY_INVALID')
                    ids.append(mid)
                # The Home snapshot is not authority. Compare its single cut
                # against the newly authenticated detail before using UserData.
                if 'resume_cut' in params and (resume_mode != 'resume' or len(ids) != 1
                                                or params['resume_cut'] != _resume_cut(entry, ids[0])):
                    raise PanError('PAN_FILE_CHANGED')
                origin = dict(provider=provider, server_id=saved['server_id'], user_id=saved['user_id'],
                              source_id=source.id, source_generation=rev, item_id=entry)
                resolutions = []
                labels = version_labels(versions, resolutions=resolutions)
                current()
                reservation.require_current()
                index = 0
                if len(ids) > 1:
                    from .emby_version_resume import last_unfinished
                    from .kodi import preferred_version
                    initial = preferred_version(resolutions, resumable=last_unfinished(store, origin, ids))
                    index = dialog.select(_t(f'选择 {label} 文件版本', f'Select {label} Media Version'),
                                          labels, **({'preselect': initial} if initial else {}))
                if not 0 <= index < len(ids):
                    return
                current()
                reservation.require_current()

                resume_sec, _, _, _ = _user_state(detail)
                start_over = True
                chosen_resume = 0.0
                if resume_sec > 0 and len(ids) == 1:
                    if resume_mode == 'resume':
                        chosen_resume = resume_sec
                        start_over = False
                    elif resume_mode == 'start_over':
                        chosen_resume = 0.0
                        start_over = True
                    else:
                        pick_resume = dialog.select(
                            _t('选择播放起点', 'Choose Playback Start'),
                            [
                                _t(f'继续观看 ({_fmt_clock(resume_sec)})', f'Resume from {_fmt_clock(resume_sec)}'),
                                _t('从头播放', 'Play from Start'),
                            ],
                        )
                        if pick_resume not in (0, 1):
                            return
                        if pick_resume == 0:
                            chosen_resume = resume_sec
                            start_over = False

                current()
                reservation.require_current()
                from .server_online import playback_projection
                hints = playback_projection(client, detail, ids[index])
                from .source_streams import (open_emby_file_gateway_playback,
                                             open_emby_http_gateway_playback)
                gateway = (open_emby_file_gateway_playback
                           if versions[index].get('Protocol') == 'File'
                           else open_emby_http_gateway_playback)
                result = gateway(
                    reservation, dialog, root,
                    source_id=source.id, generation=rev,
                    server_id=saved['server_id'], user_id=saved['user_id'],
                    item_id=entry, media_source_id=ids[index],
                    require_current=lambda: bool(current() or True), open_session=True,
                )
                if result is None:
                    return
                # Every Range must pass the Host's response validator before
                # media bytes reach Kodi. Real servers may ignore If-Match.
                options = ''
                if versions[index].get('Protocol') == 'Http' and result.get('identity_mode') == 'weak_session':
                    start_over, chosen_resume = True, 0.0

                source_meta = {
                    **origin,
                    'media_source_id': ids[index],
                    'play_session_id': str(result.get('play_session_id') or ''),
                    **initial_progress(detail),
                    'identity_mode': str(result.get('identity_mode') or ''),
                    'content_fingerprint': str(result.get('content_fingerprint') or ''),
                }
                if len(ids) > 1 and resume_mode != 'start_over':
                    # Emby UserData belongs to the parent Item, not a cut.
                    # Resolve the actual file before looking up local progress.
                    from .emby_version_resume import load as version_resume
                    try:
                        cut_resume = version_resume(root, source_meta,
                            duration_ticks=versions[index].get('RunTimeTicks', 0))
                    except LibraryError:
                        cut_resume = 0.0
                    current()
                    reservation.require_current()
                    if cut_resume > 0:
                        pick_resume = dialog.select(
                            _t('所选版本：', 'Selected version: ') + labels[index],
                            [_t(f'继续观看 ({_fmt_clock(cut_resume)})', f'Resume from {_fmt_clock(cut_resume)}'),
                             _t('从头播放', 'Play from Start')])
                        if pick_resume not in (0, 1):
                            return
                        if pick_resume == 0:
                            chosen_resume, start_over = cut_resume, False

                proj = projection(detail)
                title = proj[1] if proj else clean(detail.get('Name'), 512, label)
                info = proj[3] if proj else {'title': title, 'mediatype': 'video'}
                art_dict = {}
                if proj and proj[4]:
                    from .emby_artwork import poster_factory
                    art_url = poster_factory(root, source.id, rev, store)(entry, proj[4])
                    if art_url:
                        art_dict = {'poster': art_url, 'thumb': art_url}

                next_spec = None
                if (
                    detail.get('Type') == 'Episode'
                    and isinstance(detail.get('SeasonId'), str)
                    and detail.get('SeasonId')
                    and type(detail.get('ParentIndexNumber')) is int
                    and type(detail.get('IndexNumber')) is int
                ):
                    try:
                        season_id = identifier(detail['SeasonId'])
                        next_spec = {
                            'resolver': 'emby_same_season',
                            'profile_root': str(root),
                            'season_id': season_id,
                            'season': detail['ParentIndexNumber'],
                            'episode': detail['IndexNumber'],
                        }
                        if isinstance(detail.get('SeriesId'), str) and detail.get('SeriesId'):
                            next_spec['series_id'] = identifier(detail['SeriesId'])
                    except ValueError:
                        next_spec = None

                reservation.submit(
                    handle,
                    result['url'] + options,
                    title=title,
                    source_meta=source_meta,
                    info=info,
                    art=art_dict,
                    mime=result['mime'],
                    resume_offset=chosen_resume,
                    start_over=start_over,
                    next_candidate=next_spec,
                    osd=hints,
                    ready=is_current_source,
                )
                submitted = True
                outcome = 'handoff'  # Kodi accepted the URL; AV_START proves actual playback.
                return

        if set(params) - {'action', 'source', 'revision', 'parent', 'page', 'term'}:
            raise PanError('PAN_ROUTE_REJECTED')
        if aborted():
            return
        parent = params.get('parent', 'root')
        page = int(params.get('page', '1'))
        page_number(page, PAGE)
        term = params.get('term', '')
        if action == 'emby_search':
            term = dialog.input(_t(f'搜索 {label} 电影、剧集或单集', f'Search {label} Movies, Series, or Episodes')).strip()
            if not term:
                return
            parent = 'search'
        query = _query(parent, term, token=source.password)
        if aborted():
            return

        if not fence.prepare_browse_scope(previous, parent, params.get('revision', rev)):
            return
        # The transport polls this script's monitor during DNS, connect and reads.
        # Keep registry/profile checks at the request and publication boundaries.
        client.session.cancelled = aborted
        with client.session.budget(15):
            client._identity(user_scoped_read=True)
            if not fence.evaluate_restore_after_identity(previous, request):
                return
            if fence.restoring:
                cards, total = previous.cards, previous.total
            else:
                page_rows, total = client.page_rows(query, page, PAGE, display=True)
        if not fence.restoring:
            from .emby_artwork import publish_page
            if not aborted() and fence.is_source_current():
                publish_page(root, store, source, rev, page_rows)
            cards = []
            for record in page_rows:
                if aborted():
                    return
                data = projection(record)
                if data is not None:
                    # Only a bounded primary tag can be used by poster_factory.
                    tag = data[-1]
                    if not isinstance(tag, str) or len(tag) > 128:
                        data = (*data[:-1], None)
                    playback = _card_playback(record, data, source, rev, profile_tag)
                    cards.append((data, playback, record.get('Type') in ('Series', 'Season')))
        if aborted():
            return
        if parent == 'root' and page == 1:
            rows += [item(_t('最近新增', 'Recently Added'), route('emby_page', parent='recent')),
                     item(_t('服务器的继续观看', 'Continue Watching (Server)'), route('emby_page', parent='resume')),
                     item(_t(f'搜索 {label}', f'Search {label}'), route('emby_search')),
                     item(_t('接着看下一集', 'Next Up'), route('emby_page', parent='nextup')),
                     item(_t('合集', 'Collections'), route('emby_page', parent='collections'))]
            if protocol(provider).favorites:
                rows += [item(_t('收藏', 'Favorites'), route('emby_page', parent='favorites')),
                         item(_t('按类型浏览', 'Genres'), route('emby_page', parent='genres'))]
        from .emby_artwork import poster_factory
        poster = poster_factory(root, source.id, rev, store)
        media_types = []
        account_label = menu_account(store, source)
        for data, playback, markable in cards:
            if aborted():
                return
            ident, title, folder, info, tag = data
            media_types.append(info.get('mediatype', 'video'))
            target, status, props, can_resume, played_flag, fav_flag = playback
            label2_parts = ([_t('已收藏', 'Favorite')] if fav_flag else []) + ([status] if status else [])
            row = item(title, target, folder, label2=' · '.join(label2_parts), properties=props or None)
            row[1].setInfo('video', info)
            art = poster(ident, tag) if tag else ''
            if art:
                row[1].setArt({'poster': art, 'thumb': art})
            if hasattr(row[1], 'addContextMenuItems'):
                ctx = []
                if can_resume:
                    ctx.append((_t('从头播放', 'Play from Start'), f'PlayMedia({route("emby_play", id=ident, resume_mode="start_over")})'))
                if not folder or markable:
                    ctx.append((
                        (_t(f'标记 {account_label} 未看', f'Mark Unwatched for {account_label}') if played_flag else
                         _t(f'标记 {account_label} 已看', f'Mark Watched for {account_label}')) if account_label else
                        (_t('标记为未看', 'Mark as Unwatched') if played_flag else _t('标记为已看', 'Mark as Watched')),
                        f'RunPlugin({route("emby_mark", id=ident, op="unplayed" if played_flag else "played")})',
                    ))
                    if protocol(provider).favorites:
                        ctx.append((
                            (_t(f'从 {account_label} 的收藏中移除', f'Remove from Favorites for {account_label}') if fav_flag else
                             _t(f'加入 {account_label} 的收藏', f'Add to Favorites for {account_label}')) if account_label else
                            (_t(f'取消 {label} 收藏', f'Remove {label} Favorite') if fav_flag else _t(f'加入 {label} 收藏', f'Add to {label} Favorites')),
                            f'RunPlugin({route("emby_mark", id=ident, op="unfavorite" if fav_flag else "favorite")})',
                        ))
                    if info.get('mediatype') in ('movie', 'tvshow', 'episode'):
                        similar = route('emby_page', parent='similar:' + ident)
                        ctx.append((_t('相似推荐', 'More Like This'), f'Container.Update("{similar}")'))
                if ctx:
                    row[1].addContextMenuItems(ctx)
            rows.append(row)
        if page * PAGE < total:
            if page < MAX_PAGE:
                fields = dict(parent=parent, page=page + 1)
                if term:
                    fields['term'] = term
                total_pages = (total + PAGE - 1) // PAGE
                capped_pages = min(MAX_PAGE, total_pages)
                next_kwargs = {'properties': {'Bobbi.NextPage': 'true'}}
                if capped_pages >= 3:
                    next_kwargs['label2'] = _t(f'第 {page} / {capped_pages} 页', f'Page {page} / {capped_pages}')
                next_row = item(_t('下一页', 'Next Page'), route('emby_page', **fields), **next_kwargs)
                if capped_pages >= 3 and hasattr(next_row[1], 'addContextMenuItems'):
                    jump_fields = dict(parent=parent, max_page=capped_pages)
                    if term:
                        jump_fields['term'] = term
                    next_row[1].addContextMenuItems([
                        (
                            _t(f'跳转到指定页 (1-{capped_pages})...', f'Jump to Page (1-{capped_pages})...'),
                            f'RunPlugin({route("emby_jump", **jump_fields)})',
                        )
                    ])
                rows.append(next_row)
            else:
                rows.append(
                    item(
                        _t('已达单列表浏览上限（前 200,000 项）· 请缩小搜索或按剧集季浏览',
                           'Browse Limit Reached (First 200,000 Items) · Narrow Search or Browse by Season'),
                        route('emby_limit_notice'),
                        False,
                        playable=False,
                        properties={'Bobbi.LimitNotice': 'true'},
                    )
                )
        targets = fence.assign_tickets(rows)
        if not fence.publish_browse(
            rows,
            category=source.name + ' · ' + label,
            content='videos' if parent == 'root' else _content_type(media_types),
            targets=targets,
            request=request,
            cards=cards,
            total=total,
            previous=previous,
        ):
            return
        succeeded = True
        outcome = 'ok'
    except SelectionChanged:
        outcome = 'changed'
    except (LibraryError, PanError, ValueError, OSError, RuntimeError) as error:
        if browsing and (listing.dismissed() or aborted() or str(error) == 'PAN_OPERATION_CANCELLED'):
            return
        if str(error) == 'PAN_ACCOUNT_CHANGED':
            message = _t('账号已切换或连接已更改，请重新打开片库。',
                         'The account or connection changed. Reopen the library.')
        elif isinstance(error, PanError):
            # Loading the error UI imports the cloud providers on a cold invoker.
            from .pan_ui import _failure
            message = _failure(error)
        else:
            message = _t('连接、账号或所选内容已变化，请返回片库重试。',
                         'Connection, account, or selected item changed; return to library and retry.')
        if browsing and cancelled_at_boundary():
            return
        outcome = {'PAN_ACCOUNT_CHANGED': 'changed', 'PAN_AUTH_REQUIRED': 'auth',
                   'PAN_SERVER_UNAUTHORIZED': 'auth',
                   'PAN_MEDIA_UNSUPPORTED': 'unsupported', 'PAN_NETWORK_ERROR': 'unavailable'}.get(str(error), 'failed')
        dialog.ok(label, message)
    finally:
        if play:
            if not submitted:
                submitted = True
                xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
        elif browsing and handle >= 0 and not submitted:
            submitted = True
            if fence is not None:
                if fence.finish_browse(succeeded=succeeded, previous=previous, request=request):
                    outcome = None
            else:
                xbmcplugin.endOfDirectory(handle, succeeded=succeeded, cacheToDisc=False)
                if listing.dismissed():
                    outcome = None
        if outcome is not None:
            try:
                observe(root if root is not None else binding.root(),
                        'emby_play' if play else ('emby_mark' if mark else 'emby_browse'), outcome, started)
            except (OSError, ValueError, RuntimeError):
                pass


def _home_card(record, data, source, revision, profile_tag, poster, *, resume, multi_source):
    import xbmcgui
    ident, title, folder, info, tag = data
    target, status, props, can_resume, *_ = _card_playback(
        record, data, source, revision, profile_tag, resume_on_open=resume)
    if resume and can_resume:
        target += '&resume_cut=' + _resume_cut(ident, record['MediaSources'][0]['Id'])
    item = xbmcgui.ListItem(label=title, offscreen=True)
    detail = ' · '.join(part for part in (source.name if multi_source else '', status) if part)
    if detail:
        item.setLabel2(detail)
    for key, value in props.items():
        item.setProperty(key, value)
    if resume:
        item.setProperty('Bobbi.Resume.State', 'ready')
        item.setProperty('Bobbi.Rail.State', 'ready')
        item.setProperty('Bobbi.SourceKind', source.name)
        item.setProperty('Bobbi.CardKey', 'server:' + source.id + ':' + ident)
    if not folder:
        item.setProperty('IsPlayable', 'true')
    item.setInfo('video', info if folder else {'size': -1, **info})
    item.setContentLookup(False)
    art = poster(ident, tag) if tag else ''
    if art:
        artwork = {'poster': art, 'thumb': art}
        if resume:
            artwork['landscape'] = art
    else:
        artwork = {'icon': 'DefaultFolder.png' if folder else 'DefaultVideo.png'}
    item.setArt(artwork)
    return (target, item, folder), info.get('mediatype', 'video')


class ResumePage:
    """Collect one fenced server snapshot without consuming the caller's directory handle.

    A foreground read only peeks. The explicit worker is the sole owner of a
    miss ticket. The registry stays open until the *merged* listing is handed
    off, so a switch while preparing local cards invalidates the entire result.
    """
    has_handle = True

    def __init__(self, binding, window, stopped, *, expected=''):
        self.binding, self.window, self.is_aborted = binding, window, stopped
        self.expected = expected
        self.store = self.cache = None
        self.rows, self.succeeded, self.outcome = (), False, None

    def read(self):
        from bobbi_core.ui_properties import RailProperties
        rev = self.window.getProperty(RailProperties.revision_key('emby_resume'))
        self.outcome = execute_home_rail(-1, dict(section='resume', rail='emby_resume', revision=rev), collector=self)
        return self

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None
        self.rows, self.cache = (), None

    def make_cancel_probe(self, stopped, clock):
        return stopped

    def set_content(self, content):
        pass  # The outer mixed directory owns its Kodi content type.

    def submit_items(self, rows):
        self.rows = rows
        return True

    def end_directory(self, *, succeeded, cache_to_disc):
        self.succeeded = succeeded

    def scope(self):
        from hashlib import sha256
        return sha256(self.cache.scope).hexdigest() if self.cache is not None else ''

    def current(self):
        return (self.succeeded and not self.is_aborted() and self.binding.is_current()
                and (self.cache is None or (self.store is not None
                     and self.cache.current(time.monotonic()) and self.cache.sources_current(self.store))))

    def collect(self, row, data, source, revision, render):
        from bobbi_core.resume_identity import Resume, server_file, server_time, server_work
        from .server_accounts import Accounts
        if data[2] or _user_state(row)[0] <= 0:
            return None
        if self.expected:
            return True, data[3].get('mediatype', 'video')  # No Kodi cards or artwork in the worker.
        file_key = None
        versions = row.get('MediaSources')
        if isinstance(versions, list) and len(versions) == 1 and isinstance(versions[0], dict):
            try:
                part = identifier(versions[0].get('Id'))
                account = Accounts._scope(source, revision)
                file_key = server_file(account['provider'], account['account_id'], source.metadata['server_id'],
                                       data[0], part)
            except (KeyError, ValueError):
                pass  # May still be a valid server entry with manual version selection.
        visible = ''
        if self.cache is not None:
            revision, prop = self.cache.revision, self.cache.prop
            if not revision:
                visible = f'String.IsEmpty(Window(Home).Property({prop}))'
            elif revision.isdecimal() and len(revision) <= 20:
                visible = f'String.IsEqual(Window(Home).Property({prop}),{revision})'

        def selected():
            # Do not construct offscreen Kodi items, thumbnails or artwork
            # signers for the losing cut or the other nineteen preview rows.
            card, _ = render()
            if visible:
                card[1].setProperty('node.visible', visible)
            return card
        return Resume(server_time(row), server_work(row), file_key, selected, True), data[3].get('mediatype', 'video')


def execute_home_rail(handle: int, params: dict, *, registry_factory=None, collector=None):
    """Populate Home Emby rails (`emby_resume` / `emby_recent`) with a single directory exit."""
    import xbmc
    import xbmcgui
    import xbmcplugin
    from .emby_home_cache import HomeCache
    from .libraries import ProfileRegistryGate
    observe = None
    if collector is None or collector.expected:
        from .optimization import observe

    listing = collector if collector is not None else _KodiListingAdapter(xbmc, xbmcplugin, handle)
    posters = {}

    def open_registry(root):
        reg_path = root / 'libraries.sqlite3'
        if not reg_path.is_file() and registry_factory is None:
            return None, False, True
        if registry_factory is not None:
            return registry_factory(), False, False
        if collector is not None:
            collector.store = ProfileRegistryGate(root, collector.binding.is_current).open(
                read_only=True, timeout=0 if not collector.expected else HOME_REGISTRY_TIMEOUT_SECONDS)
            return collector.store, False, False
        return ProfileRegistryGate(root).open(read_only=True, timeout=HOME_REGISTRY_TIMEOUT_SECONDS), True, False

    def fetch_origin(source, revision, query, limit, budget, *, cancelled, current, store):
        client = online_client(connection(source))
        client.session.cancelled = cancelled
        with client.session.budget(budget):
            client._identity(user_scoped_read=True)
            if not current():
                return None  # Abandon the entire widget.
            # Storage errors must reach the partial-result handler.
            if store.source_snapshot(source.id) != (source, revision):
                return []  # Only this source changed.
            records, _ = client.page_rows(query, 1, limit, display=True)
        if getattr(store, 'path', None) and current() and store.source_snapshot(source.id) == (source, revision):
            from .emby_artwork import publish_page
            publish_page(store.path.parent, store, source, revision, records)
        return records

    def fetch_recent(binding, source, revision, limit, budget, cancelled, owned):
        from contextlib import closing
        # A worker never borrows the directory's SQLite connection or handle.
        with closing(ProfileRegistryGate.for_binding(binding).open(read_only=True, timeout=0)) as store:
            def current():
                return not cancelled() and owned(store)

            if not current() or not _same_source(store, source, revision):
                return None
            records = fetch_origin(source, revision, 'view:recent', limit, budget,
                                   cancelled=cancelled, current=current, store=store)
            if records is None or not current() or not _same_source(store, source, revision):
                return None
            # Empty or malformed replies cannot finish a rail before a good neighbour.
            valid = []
            for record in records:
                try:
                    if projection(record) is not None:
                        valid.append(record)
                except (PanError, ValueError, TypeError, KeyError, AttributeError):
                    continue
            return valid if valid or not records else None

    def render_card(root, store, record, source, revision, tag, *, resume, multi_source):
        data = projection(record)
        if data is None:
            return None
        def render():
            key = (source.id, revision)
            if key not in posters:
                from .emby_artwork import poster_factory
                posters[key] = poster_factory(root, source.id, revision, store)
            return _home_card(record, data, source, revision, tag, posters[key],
                              resume=resume, multi_source=multi_source)
        if collector is not None:
            return collector.collect(record, data, source, revision, render)
        return render()

    def make_cache(binding, rail, rev, browse_binding, sources):
        cache = HomeCache(
            binding, collector.window if collector is not None else xbmcgui.Window(10000), rail, rev,
            browse_binding, sources, view=tuple(params.get(key, '') for key in ('section', 'provider', 'source', 'library')),
        )
        if collector is not None:
            collector.cache = cache
            if collector.expected and (collector.scope() != collector.expected or cache.key is None):
                raise ValueError('RESUME_SCOPE_CHANGED')
        return cache

    fence = EmbyHomeRailFence(
        listing=listing,
        binding_factory=ProfileBinding if collector is None else lambda: collector.binding,
        registry_opener=open_registry,
        cache_factory=make_cache,
        origin_fetcher=fetch_origin,
        recent_fetcher=fetch_recent if registry_factory is None and collector is None else None,
        card_renderer=render_card,
        content_type_fn=_content_type,
        clock=lambda: time.monotonic(),
        observer=observe,
    )
    return fence.execute(params, cache_only=collector is not None and not collector.expected)
