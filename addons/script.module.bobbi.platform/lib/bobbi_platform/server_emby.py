"""Shared Jellyfin/Emby exact MediaSource original-file adapter.

Jellyfin protocol evidence: controllers at f03253bae0383eaa4a250da59b3b959e424483e5;
Emby dev.emby.media MediaInfoService PlaybackInfo / Videos static stream.
No live stream opening, transcode session, HLS or inferred first-version pick.
"""
from urllib.parse import unquote, urlencode, urlsplit

from bobbi_core.server_ref import identifier, file_id, parts
from bobbi_core.server_description import observed
from .pan_accounts import PanError
from .pan_tokens import local_listing, number, text, page_number, scan_page_proof
from .server_http import ReplyTooLarge, Session, address, at_origin, token
from .server_online import ServerEvent


def notification(message, expected_user, same_user):
    kind, data = message.get('MessageType'), message.get('Data')
    if type(data) is not dict:
        return None
    if (kind == 'UserDataChanged' or data.get('UserId') is not None) and not same_user(data.get('UserId'), expected_user):
        return None

    def ids(values):
        result = {}
        for value in values:
            try:
                result[identifier(str(value) if type(value) is int else value)] = None
            except ValueError:
                continue
        return tuple(result)

    if kind == 'UserDataChanged':
        rows = data.get('UserDataList')
        rows = rows[:32] if type(rows) is list else []
        return ServerEvent(kind, ids(row.get('ItemId') for row in rows if type(row) is dict))
    if kind not in ('LibraryChanged', 'SeriesTimerCreated', 'RefreshProgress'):
        return None

    def values(key):
        rows = data.get(key)
        return ids(rows[:16]) if type(rows) is list else ()

    added, updated, removed = values('ItemsAdded'), values('ItemsUpdated'), values('ItemsRemoved')
    items = tuple(dict.fromkeys(added + updated + removed))
    positive = tuple(item for item in items if item not in removed)[:16]
    incoming = tuple(item for item in positive if item in added) if kind == 'LibraryChanged' else ()
    return ServerEvent(kind, items, positive, incoming)


def authenticate(location, username, password, device_id, *, provider='emby'):
    """Bootstrap only: password is sent once to the explicitly configured origin."""
    text(username, 256)
    if type(password) is not str or len(password) > 4096:
        raise PanError('PAN_CREDENTIALS_INVALID')
    session = Session(provider, location, None, device_id=device_id)
    with session.budget(8):
        result = session.request('/Users/AuthenticateByName', data={'Username': username, 'Pw': password})
    if type(result) is not dict or type(result.get('User')) is not dict:
        raise PanError('PAN_REPLY_INVALID')
    server, user = _id(result.get('ServerId')), _id(result['User'].get('Id'))
    if result['User'].get('ServerId', server) != server:
        raise PanError('PAN_ACCOUNT_ID_INVALID')
    return server, user, token(result.get('AccessToken'))


def _id(value):
    try:
        return identifier(value)
    except ValueError:
        raise PanError('PAN_REPLY_INVALID') from None


def emby_media_origin_allowed(url: str, server_base: str, approved_origins: set[str]) -> bool:
    """Source-bound origin check for Emby cross-origin HTTP media (U09)."""
    u_parts = urlsplit(url)
    b_parts = urlsplit(server_base)
    u_scheme = u_parts.scheme.lower()
    b_scheme = b_parts.scheme.lower()
    u_port = u_parts.port or (443 if u_scheme == 'https' else 80)
    b_port = b_parts.port or (443 if b_scheme == 'https' else 80)
    u_host = (u_parts.hostname or '').lower()
    b_host = (b_parts.hostname or '').lower()
    if (u_scheme, u_host, u_port) == (b_scheme, b_host, b_port):
        return True
    if u_scheme == 'https' and b_host and u_host.endswith('.' + b_host):
        return True
    canonical = f'{u_scheme}://{u_parts.netloc.lower()}'
    return canonical in approved_origins


def static_original_url(base, entry, mid):
    """One canonical Emby/Jellyfin URL for an exact file version; never embeds credentials."""
    return address(base, '/Videos/' + _id(entry) + '/stream') + '?' + urlencode(
        dict(Static='true', MediaSourceId=_id(mid)))


def _rows(value, key):
    rows = value.get(key) if type(value) is dict else None
    if type(rows) is not list or len(rows) > 256 or any(type(row) is not dict for row in rows):
        raise PanError('PAN_REPLY_INVALID')
    return rows


class Client:
    def __init__(self, provider, saved, session=None):
        if provider not in ('emby', 'jellyfin'):
            raise PanError('PAN_PROVIDER_INVALID')
        self.provider = provider
        self.saved = saved
        self.before_write = lambda: None
        self.session = session or Session(provider, saved['location'], saved['token'])

    def __repr__(self):
        return '<Jellyfin/Emby library: credentials hidden>'

    def _server_info(self):
        if self.provider == 'jellyfin':
            try:
                return self.session.request('/System/Info')
            except PanError as exc:
                if str(exc) != 'PAN_SERVER_FORBIDDEN':
                    raise
        return self.session.request('/System/Info/Public')

    def verify(self):
        info = self._server_info()
        # Emby password login may not expose /Me. Jellyfin always verifies the
        # token owner rather than relying on permission to view another user.
        uid = self.saved.get('user_id') if self.provider == 'emby' else None
        user = self.session.request('/Users/' + _id(uid) if uid else '/Users/Me')
        if type(info) is not dict or type(user) is not dict:
            raise PanError('PAN_REPLY_INVALID')
        return _id(info.get('Id')), _id(user.get('Id'))

    def _identity(self, *, user_scoped_read=False):
        operation = getattr(self.session, 'operation', None)
        reusable = (user_scoped_read and
                    getattr(operation, 'kind', None) == 'scan' and getattr(operation, 'expected', None))
        identity = (self.saved['server_id'], self.saved['user_id'])
        binding = (operation.expected.get('source_id'), operation.expected.get('generation'), *identity) if reusable else None
        if binding and getattr(operation, '_emby_verified_user', None) == binding:
            # The following authenticated /Users/<captured user>/... request
            # checks access on EVERY page. Check the server on every page too;
            # only the redundant user metadata GET is leased to this scan.
            info = self._server_info()
            if type(info) is not dict or _id(info.get('Id')) != identity[0]:
                raise PanError('PAN_ACCOUNT_ID_INVALID')
            return
        if self.verify() != identity:
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        if binding:
            operation._emby_verified_user = binding

    def _item(self, entry):
        item = self.session.request('/Users/' + self.saved['user_id'] + '/Items/' + _id(entry))
        if type(item) is not dict or item.get('Id') != entry or item.get('IsFolder') is True:
            raise PanError('PAN_FILE_CHANGED')
        if item.get('PartCount', 1) != 1:
            raise PanError('PAN_MEDIA_UNSUPPORTED')  # AdditionalParts are not alternate versions.
        return item

    def media_segments(self, detail):
        """Optional playback-only GET. Emby normally embeds typed Chapters."""
        entry = _id(detail['Id'])
        if self.provider == 'jellyfin':
            from uuid import UUID
            try:
                UUID(entry)
            except ValueError:
                return None
        elif detail.get('HasMediaSegments') is not True:
            return None
        try:
            with self.session.budget(.6):
                reply = self.session.request('/MediaSegments/' + entry)
        except PanError as error:
            if str(error) in ('PAN_ACCOUNT_CHANGED', 'PAN_OPERATION_CANCELLED', 'PAN_SERVER_UNAUTHORIZED'):
                raise
            return None  # Older servers and disabled segment plugins can still play.
        rows = reply.get('Items') if isinstance(reply, dict) else None
        if type(rows) is list and len(rows) <= 64:
            return [row for row in rows if type(row) is dict and 'ItemId' in row]

    @staticmethod
    def _finite_video(media):
        """An ISO or explicit M2TS can be streamed. A disc directory cannot."""
        if media.get('IsInfiniteStream') or media.get('RequiresOpening') or media.get('LiveStreamId'):
            return False
        kind = str(media.get('VideoType') or 'VideoFile').lower()
        path = str(media.get('Path') or '').replace(chr(92), '/').lower()
        if kind == 'videofile':
            return not path.endswith(('/bdmv', '.bdmv', '/video_ts', '.ifo', '/'))
        if media.get('Protocol') != 'File':
            return False
        if kind in ('iso', 'bluray', 'dvd') and path.endswith('.iso'):
            return True
        return kind in ('bluray', 'bdmv') and path.endswith('.m2ts')

    def _file(self, entry, media):
        mid = _id(media.get('Id'))
        if media.get('Protocol') != 'File' or not self._finite_video(media) or media.get('RequiredHttpHeaders'):
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        path = media.get('Path')
        if type(path) is not str:
            raise PanError('PAN_REPLY_INVALID')
        name = text(path.replace('\\', '/').rsplit('/', 1)[-1])
        # Static MediaSource streams have one file identity; the same actual
        # MediaSource ID occupies version and part positions, never a fake 0.
        return dict(file_id=file_id(entry, mid, mid), server_id=self.saved['server_id'],
                    directory=False, name=name, size=number(media.get('Size'), 1))

    def _versions(self, entry, item):
        """Classify siblings independently; ambiguous IDs cannot yield a ticket."""
        versions = _rows(item, 'MediaSources')
        seen, rows, excluded = set(), [], {}
        for version in versions:
            mid = _id(version.get('Id'))
            if mid in seen:
                raise PanError('PAN_REPLY_INVALID')
            seen.add(mid)
            try:
                rows.append(self._file(entry, version))
            except PanError as error:
                reason = {'PAN_MEDIA_UNSUPPORTED': 'unsupported', 'PAN_REPLY_INVALID': 'unverified'}.get(str(error))
                if not reason:
                    raise
                excluded[reason] = excluded.get(reason, 0) + 1
        return rows, excluded

    def _page_request(self, parent, offset, size, episode_order, recent=False):
        user = self.saved['user_id']
        path = '/Users/' + user
        query = dict(StartIndex=offset, Limit=size, EnableTotalRecordCount='true')
        if recent:
            if parent.startswith('folder:'):
                query['ParentId'] = _id(parent[7:])
            elif parent != 'root':
                raise PanError('PAN_DIRECTORY_UNAVAILABLE')
            parent = 'view:recent'
        if parent == 'root':
            return path + '/Views', None
        if parent.startswith('folder:'):
            query.update(ParentId=_id(parent[7:]), Recursive='false')
            if episode_order:
                query.update(IncludeItemTypes='Episode', SortBy='ParentIndexNumber,IndexNumber,SortName',
                             SortOrder='Ascending')
            return path + '/Items', query
        if not parent.startswith('view:') or (not recent and getattr(
                getattr(self.session, 'operation', None), 'kind', None) == 'scan'):
            raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        view = parent[5:]
        if view == 'nextup':
            return '/Shows/NextUp', dict(query, UserId=user)
        if view == 'genres':
            return '/Genres', dict(query, UserId=user, IncludeItemTypes='Movie,Series')
        if view.startswith('similar:'):
            if offset:
                raise PanError('PAN_PAGE_INVALID')
            # Similar has Limit but no StartIndex. Never offer a repeating page.
            return '/Items/' + _id(view[8:]) + '/Similar', dict(UserId=user, Limit=size)
        if view == 'resume':
            return path + '/Items/Resume', dict(query, MediaTypes='Video')
        query.update(Recursive='true', SortBy='SortName', SortOrder='Ascending')
        if view == 'recent':
            query.update(IncludeItemTypes='Movie,Episode', SortBy='DateCreated,SortName', SortOrder='Descending')
        elif view == 'favorites':
            query.update(IncludeItemTypes='Movie,Series,Episode,BoxSet', Filters='IsFavorite')
        elif view == 'collections':
            query.update(IncludeItemTypes='BoxSet')
        elif view.startswith('genre:'):
            query.update(IncludeItemTypes='Movie,Series', GenreIds=_id(view[6:]))
        elif view.startswith('search:'):
            query.update(SearchTerm=text(view[7:], 120), IncludeItemTypes='Movie,Series,Episode')
        else:
            raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        return path + '/Items', query

    def page_rows(self, parent, page, size, *, display=False, episode_order=False, recent=False, scan_files=False):
        """One bounded page without an index or per-row lookups."""
        page_number(page, size)
        offset = (page - 1) * size
        path, query = self._page_request(parent, offset, size, episode_order, recent)
        with_versions = (display or scan_files) and query is not None and parent != 'view:genres'
        if display and query is not None:
            # Jellyfin validates ItemFields as an enum. UserData and RunTimeTicks
            # are DTO properties, not field names accepted by that binder.
            query.update(Fields='Overview,Genres,ProviderIds', EnableUserData='true',
                         EnableImageTypes='Primary', ImageTypeLimit=1)
        if with_versions:
            fields = ('Overview,ProviderIds,ParentId' if scan_files else query['Fields']) + ',MediaSources'
            if self.provider == 'emby':
                fields += ',AlternateMediaSources'
            if scan_files:
                fields += ',PartCount' if self.provider == 'emby' else ',MediaSourceCount'
            try:
                value = self.session.request(path, query=dict(query, Fields=fields))
            except ReplyTooLarge:
                # Retry without tracks on the same deadline. Re-read on selection.
                value = self.session.request(path, query=query)
                for row in _rows(value, 'Items'):
                    row.pop('MediaSources', None)
        else:
            value = self.session.request(path, query=query)
        rows = _rows(value, 'Items')
        if parent.startswith('view:similar:'):
            total = len(rows)
        else:
            total = number(value.get('TotalRecordCount'))
        if parent == 'root' and not recent:
            if total != len(rows):
                raise PanError('PAN_REPLY_INVALID')
            rows = rows[offset:offset + size]
        if (len(rows) != min(size, max(0, total - offset)) or offset > total
                or len({_id(row.get('Id')) for row in rows}) != len(rows)):
            raise PanError('PAN_REPLY_INVALID')
        if parent == 'view:genres':
            rows = [dict(row, Type='Genre', IsFolder=True) for row in rows]
        return rows, total

    def recent_ids(self, parent, page, size):
        self._identity(user_scoped_read=True)
        rows, total = self.page_rows(parent, page, size, recent=True)
        return tuple(_id(row['Id']) for row in rows if row.get('Type') in ('Movie', 'Episode')
                     and row.get('ServerId', self.saved['server_id']) == self.saved['server_id']), total

    def season_episode_page(self, season_id, page, size):
        """Paginated season episode listing explicitly ordered by ParentIndexNumber,IndexNumber,SortName."""
        return self.page_rows('folder:' + _id(season_id), page, size, display=True, episode_order=True)

    def season_episodes_from(self, series_id, season_id, start_item_id, size=20):
        """Targeted Emby episode slice starting at start_item_id in season episode order."""
        page_number(1, size)
        sid, seas_id, start_id = _id(series_id), _id(season_id), _id(start_item_id)
        query = dict(
            UserId=self.saved['user_id'],
            SeasonId=seas_id,
            StartItemId=start_id,
            Limit=size,
            EnableTotalRecordCount='true',
            Fields='Overview,Genres', EnableUserData='true',
            EnableImageTypes='Primary',
            ImageTypeLimit=1,
        )
        value = self.session.request('/Shows/' + sid + '/Episodes', query=query)
        rows, total = _rows(value, 'Items'), number(value.get('TotalRecordCount'))
        if len(rows) != min(size, total) or len({_id(row.get('Id')) for row in rows}) != len(rows):
            raise PanError('PAN_REPLY_INVALID')
        return rows, total

    def _verified_roots(self, item, requested):
        """The authenticated item identifies a direct parent. Only ask for ancestors when needed."""
        if (item.get('Type') not in ('Movie', 'Episode') or item.get('IsFolder')
                or item.get('ServerId', self.saved['server_id']) != self.saved['server_id']):
            return ()
        parents = {'root', 'item:' + _id(item['Id'])}
        for key in ('ParentId', 'SeasonId', 'SeriesId'):
            if item.get(key):
                parents.add('folder:' + _id(item[key]))
        folders = {key for key in requested if key.startswith('folder:')}
        if folders - parents:
            try:
                rows = self.session.request('/Items/' + _id(item['Id']) + '/Ancestors',
                                            query={'UserId': self.saved['user_id']})
            except PanError as error:
                if str(error) != 'PAN_SERVER_NOT_FOUND':
                    raise
                rows = []  # A missing ancestors route cannot invalidate an explicit ParentId.
            if type(rows) is list and len(rows) <= 32:
                for row in rows:
                    if (type(row) is dict and row.get('IsFolder') is True
                            and row.get('ServerId', self.saved['server_id']) == self.saved['server_id']):
                        parents.add('folder:' + _id(row.get('Id')))
        return tuple(sorted(parents.intersection(requested)))

    def _series_identity(self, item):
        """A Jellyfin episode usually has a SeriesId and only its own ProviderIds."""
        from bobbi_core.resume_identity import server_work
        if not item.get('SeriesId') or item.get('SeriesProviderIds'):
            return server_work(item)
        entry = _id(item['SeriesId'])
        shows = self._scan_shows()
        if entry not in shows:
            try:
                show = self.session.request('/Users/' + self.saved['user_id'] + '/Items/' + entry)
            except PanError as error:
                if str(error) not in ('PAN_SERVER_FORBIDDEN', 'PAN_SERVER_NOT_FOUND'):
                    raise
                show = None
            self._remember_show(entry, show)
        return server_work(dict(item, SeriesProviderIds=shows[entry]))

    def _scan_shows(self):
        operation = self.session.operation
        if not hasattr(operation, '_series_ids'):
            operation._series_ids = {}
        return operation._series_ids

    def _remember_show(self, entry, show):
        # Only the current scan owns these public identifiers. A later scan
        # starts empty even if the same client or file is reused.
        shows = self._scan_shows()
        tmdb = None
        if (type(show) is dict and show.get('Type') == 'Series' and show.get('Id') == entry
                and show.get('ServerId') == self.saved['server_id']):
            ids = show.get('ProviderIds')
            tmdb = ids.get('Tmdb') if type(ids) is dict else None
        if len(shows) >= 64 and entry not in shows:
            shows.pop(next(iter(shows)))
        shows[entry] = {'Tmdb': tmdb} if type(tmdb) in (str, int) and len(str(tmdb)) <= 9 else None

    def _description(self, item):
        ids = item.get('ProviderIds')
        ids = {key.lower(): value for key, value in ids.items() if key in ('Tmdb', 'Imdb', 'Tvdb')} if type(ids) is dict else {}
        series = self._series_identity(item) if item.get('Type') == 'Episode' else None
        return observed(self.provider, item['Id'],
            item_type='movie' if item.get('Type') == 'Movie' else 'episode' if item.get('Type') == 'Episode' else None,
            title=item.get('Name'), overview=item.get('Overview'), year=item.get('ProductionYear'),
            series_title=item.get('SeriesName'), season=item.get('ParentIndexNumber'),
            episode=item.get('IndexNumber'), ids=ids, series_tmdb=series[1] if series else None)

    def _page_files(self, parent, rows):
        """Use a complete single version; ambiguous entries retain the detail path."""
        files = {}
        verified = {parent[7:]}
        for row in rows:
            if row.get('ServerId') not in (None, self.saved['server_id']):
                raise PanError('PAN_PAGE_EXPIRED')
            if (row.get('Type') == 'Series' and row.get('IsFolder') is True and row.get('ServerId')
                    and type(row.get('ProviderIds')) is dict and row['ProviderIds'].get('Tmdb')):
                self._remember_show(row['Id'], row)
            if (row.get('Type') not in ('Movie', 'Episode') or row.get('IsFolder') is not False
                    or not row.get('ServerId') or not row.get('ParentId')
                    or row.get('PartCount', 1) != 1 or row.get('MediaSourceCount', 1) != 1
                    or row.get('AlternateMediaSources') or type(row.get('MediaSources')) is not list
                    or len(row['MediaSources']) != 1 or type(row['MediaSources'][0]) is not dict
                    or row['MediaSources'][0].get('ItemId', row['Id']) != row['Id']):
                continue
            # A virtual collection can represent more than one physical root.
            # Verify each distinct root on this authenticated page only.
            physical = _id(row['ParentId'])
            if physical not in verified:
                if not self._verified_roots(row, (parent,)):
                    continue
                verified.add(physical)
            try:
                key = row['Id']
                selected = self._file(key, row['MediaSources'][0])
            except (TypeError, ValueError):
                continue
            files[key] = selected, self._description(row)
        return files

    def list_files(self, parent='root', page=1, size=10):
        page_number(page, size)
        self._identity(user_scoped_read=True)
        offset = (page - 1) * size
        excluded = {}
        operation = getattr(self.session, 'operation', None)
        is_scan = getattr(operation, 'kind', None) == 'scan'
        is_item = parent.startswith('item:')
        if is_item:
            entry = _id(parent[5:])
            item = self._item(entry)
            rows, excluded = self._versions(entry, item)
            total = len(rows)
            result = local_listing(self.session, parent, rows, page, size, invalid='PAN_REPLY_INVALID')
        else:
            scan_files = is_scan and parent.startswith('folder:') and callable(getattr(operation, 'frontier_verifier', None))
            rows, total = self.page_rows(parent, page, size, scan_files=scan_files)
            items = [
                dict(
                    file_id=('folder:' if row.get('IsFolder') is True else 'item:') + _id(row.get('Id')),
                    name=text(row.get('Name')),
                    directory=True,
                    size=0,
                    **({'leaf_container': True} if is_scan and row.get('IsFolder') is not True else {}),
                )
                for row in rows
            ]
            has_more = offset + len(items) < total
            scan_page_proof(self.session, parent, items, page=page, size=size, total=total, has_more=has_more)
            result = dict(items=items, has_more=has_more)
            if scan_files:
                result['catalog_files'] = self._page_files(parent, rows)
        if is_scan:
            result['declared_total'] = total
        if excluded:
            result['excluded_versions'] = excluded
        if is_item and is_scan:
            if item.get('ServerId', self.saved['server_id']) != self.saved['server_id']:
                raise PanError('PAN_ACCOUNT_ID_INVALID')
            directory = getattr(operation, 'direct_parent', None) or ''
            if (directory.startswith('folder:') and item.get('ParentId') not in (None, directory[7:])
                    and not self._verified_roots(item, (directory,))):
                raise PanError('PAN_PAGE_EXPIRED')
            if not excluded and (not rows or item.get('MediaSourceCount', len(rows)) != len(rows)):
                result['excluded_versions'] = {'unverified': 1}
            description = self._description(item)
            result['catalog_descriptions'] = {row['file_id']: description for row in result['items']}
            requested = getattr(operation, 'server_roots', ())
            if requested:
                result['catalog_parents'] = self._verified_roots(item, requested)
        return result

    def _playback_source(self, entry, mid, *, is_playback=False):
        # The actual PlaybackInfo response for this exact version must permit
        # a finite static file. Default support booleans are not mode selection.
        request = dict(
            UserId=self.saved['user_id'], MediaSourceId=mid, EnableDirectPlay=True,
            EnableDirectStream=False, EnableTranscoding=False, AutoOpenLiveStream=False)
        if self.provider == 'emby':
            request['IsPlayback'] = bool(is_playback)
        value = self.session.request('/Items/' + entry + '/PlaybackInfo', data=request)
        matching = [media for media in _rows(value, 'MediaSources') if media.get('Id') == mid]
        if len(matching) != 1 or matching[0].get('SupportsDirectPlay') is not True:
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        if is_playback:
            psid = value.get('PlaySessionId')
            if psid is not None and (type(psid) is not str or len(psid) > 128 or any(ord(c) < 32 for c in psid)):
                raise PanError('PAN_REPLY_INVALID')
            return matching[0], (psid or '')
        return matching[0]

    def _direct_media(self, item_id, media_id, *, authenticated, is_playback):
        if type(authenticated) is not bool:
            raise PanError('PAN_ROUTE_REJECTED')
        entry, mid = _id(item_id), _id(media_id)
        self._identity()
        matching = [m for m in _rows(self._item(entry), 'MediaSources') if m.get('Id') == mid]
        if len(matching) != 1:
            raise PanError('PAN_FILE_CHANGED')
        chosen = matching[0]
        play_session_id = ''
        if is_playback:
            current, play_session_id = self._playback_source(entry, mid, is_playback=True)
        else:
            current = self._playback_source(entry, mid)
        for media in (chosen, current):
            if (media.get('Protocol') not in ('Http', 'File') or not self._finite_video(media)
                    or media.get('RequiredHttpHeaders')):
                raise PanError('PAN_MEDIA_UNSUPPORTED')
        if chosen.get('Protocol') != current['Protocol'] or chosen.get('Path') != current.get('Path'):
            raise PanError('PAN_FILE_CHANGED')
        if authenticated and (current['Protocol'] != 'File' or
                str(current.get('Path', '')).lower().startswith(('http:', 'https:'))):
            # The server's custom HTTP path is never a target for an account credential.
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        if current['Protocol'] == 'Http':
            url = current.get('Path')
            # Even a short-lived server/CDN signature would appear in a generic Kodi log.
            if type(url) is not str or not at_origin(self.session.base, url) or urlsplit(url).query:
                raise PanError('PAN_EMBY_DIRECT_AUTH_REQUIRED')
            path = unquote(urlsplit(url).path)
            if ('%' in path or any(c in path for c in ('|', '?', '#', '\\', '\r', '\n')) or
                    path.lower().endswith(('.strm', '.m3u', '.m3u8', '.mpd', '.ism'))):
                raise PanError('PAN_MEDIA_UNSUPPORTED')
        else:
            url = static_original_url(self.session.base, entry, mid)
        # Prevent sending a token as a URI to either the probe or Kodi logs.
        if self.saved.get('token') and self.saved['token'] in unquote(url):
            # A File may prompt only for an actual anonymous 401/403, never a malformed URL.
            raise PanError('PAN_MEDIA_UNSUPPORTED' if current['Protocol'] == 'File'
                           else 'PAN_EMBY_DIRECT_AUTH_REQUIRED')
        sizes = {number(value, 1) for value in (chosen.get('Size'), current.get('Size')) if value is not None}
        if len(sizes) > 1:
            raise PanError('PAN_FILE_CHANGED')
        result = dict(url=url, size=next(iter(sizes), None), play_session_id=play_session_id)
        suffix = str(current.get('Path') or '').lower()
        if current['Protocol'] == 'File' and suffix.endswith(('.iso', '.m2ts')):
            result['extension'] = suffix.rsplit('.', 1)[1]
        return result

    def prepare_playback(self, item_id, media_id):
        """The gateway verifies the first Range before publishing its local URL."""
        return self._direct_media(item_id, media_id, authenticated=True, is_playback=True)

    def direct_original(self, item_id, media_id, *, authenticated=False):
        """One selection and probe. No streaming proxy or credentials in the returned URL."""
        media = self._direct_media(item_id, media_id, authenticated=authenticated, is_playback=False)
        size, mime = self.session.probe_media(media['url'], authenticated=authenticated)
        if media['size'] not in (None, size):
            raise PanError('PAN_FILE_CHANGED')
        return dict(url=media['url'], mime=mime)

    def open_playback_session(self, item_id, media_id, *, authenticated=False):
        """Direct callers require their own finite probe, independently of the gateway."""
        media = self._direct_media(item_id, media_id, authenticated=authenticated, is_playback=True)
        size, mime, observation = self.session.probe_media(media['url'], authenticated=authenticated, with_identity=True)
        if media.pop('size') not in (None, size):
            raise PanError('PAN_FILE_CHANGED')
        return dict(media, mime=mime, **observation)

    def set_played(self, item_id, played):
        """Explicit manual/EOF played toggle on server UserData."""
        if type(played) is not bool:
            raise PanError('PAN_ROUTE_REJECTED')
        entry = _id(item_id)
        self._identity()
        self.before_write()
        self.session.request(
            '/Users/' + self.saved['user_id'] + '/PlayedItems/' + entry,
            method='POST' if played else 'DELETE',
            success_statuses=(200, 204),
            empty_response=True,
        )
        return dict(ok=True, item_id=entry, played=played)

    def set_favorite(self, item_id, favorite):
        """Explicit manual favorite toggle on server UserData."""
        if type(favorite) is not bool:
            raise PanError('PAN_ROUTE_REJECTED')
        entry = _id(item_id)
        self._identity()
        self.before_write()
        self.session.request(
            '/Users/' + self.saved['user_id'] + '/FavoriteItems/' + entry,
            method='POST' if favorite else 'DELETE',
            success_statuses=(200, 204),
            empty_response=True,
        )
        return dict(ok=True, item_id=entry, favorite=favorite)

    def resolve_original(self, selected):
        self._identity()
        entry, mid, part, _, count = parts(selected['file_id'])
        if mid != part or count != 1:
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        media = self._playback_source(entry, mid)
        current, _ = self._versions(entry, self._item(entry))
        if current.count(selected) != 1 or self._file(entry, media) != selected:
            raise PanError('PAN_FILE_CHANGED')
        url = static_original_url(self.session.base, entry, mid)
        return dict(url=url, size=selected['size'], original=True, headers=self.session.headers())

    def read_progress(self, selected):
        """UserData belongs to the item, not the chosen MediaSource version."""
        from .server_progress import item_progress
        self._identity()
        entry, _, _, _, _ = parts(selected['file_id'])
        item = self._item(entry)
        matching, _ = self._versions(entry, item)
        if matching.count(selected) != 1:
            raise PanError('PAN_FILE_CHANGED')
        return item_progress(self.provider, entry, item)

    def resolve_gateway_http(self, item_id, media_id, *, is_playback=False):
        """Resolve Emby HTTP / RequiredHttpHeaders finite direct media for SourceStreams gateway (U09).

        Preserves exact server_id / user_id / item_id / media_source_id identity and signed queries,
        strips cross-origin server Referer, and explicitly rejects HLS/DASH/live/BDMV/untrusted headers.
        """
        from bobbi_core import t4
        from bobbi_core.library_contract import LibraryError
        from bobbi_core.source_endpoint import endpoint as media_endpoint
        from .source_media_http import _origin_key

        entry, mid = _id(item_id), _id(media_id)
        self._identity()
        detail = self._item(entry)
        matching = [m for m in _rows(detail, 'MediaSources') if m.get('Id') == mid]
        if len(matching) != 1:
            raise LibraryError('SOURCE_STREAM_CHANGED')
        chosen = matching[0]
        play_session_id = ''
        if is_playback:
            current, play_session_id = self._playback_source(entry, mid, is_playback=True)
        else:
            current = self._playback_source(entry, mid)

        for media in (chosen, current):
            if media.get('IsInfiniteStream') or media.get('RequiresOpening') or media.get('LiveStreamId'):
                raise LibraryError('MEDIA_NOT_FINITE')
            vtype = media.get('VideoType', 'VideoFile')
            if vtype is not None and vtype != 'VideoFile':
                raise LibraryError('MEDIA_TYPE_UNSUPPORTED')
            container = str(media.get('Container') or '').strip().lower()
            if container in ('m3u8', 'hls', 'dash', 'mpd', 'ism'):
                raise LibraryError('MEDIA_NOT_FINITE')
            if container in ('bluray', 'bdmv', 'dvd', 'video_ts', 'strm'):
                raise LibraryError('MEDIA_TYPE_UNSUPPORTED')

        if chosen.get('Protocol') != current.get('Protocol') or chosen.get('Path') != current.get('Path'):
            raise LibraryError('SOURCE_STREAM_CHANGED')
        if current.get('Protocol') != 'Http':
            raise LibraryError('SOURCE_STREAM_INVALID')

        url = current.get('Path')
        if not isinstance(url, str) or not url.strip():
            raise LibraryError('SOURCE_HTTP_URL')
        if self.saved.get('token') and self.saved['token'] in unquote(url):
            raise LibraryError('MEDIA_AUTH')

        raw_path_lower = unquote(urlsplit(url).path).lower()
        if raw_path_lower.endswith(('.m3u', '.m3u8', '.mpd', '.ism', '.pls')):
            raise LibraryError('MEDIA_NOT_FINITE')
        if raw_path_lower.endswith(('.strm', '.bdmv', '.ifo')) or '/bdmv/' in raw_path_lower or '/video_ts/' in raw_path_lower:
            raise LibraryError('MEDIA_TYPE_UNSUPPORTED')

        checked_url = media_endpoint(url, 'SOURCE_HTTP_URL')
        raw_hdrs = current.get('RequiredHttpHeaders')
        if raw_hdrs is None:
            raw_hdrs = chosen.get('RequiredHttpHeaders')
        cleaned_headers = t4.validate_headers(raw_hdrs)
        if 'Referer' in cleaned_headers and _origin_key(cleaned_headers['Referer']) != _origin_key(checked_url):
            cleaned_headers.pop('Referer', None)

        declared_sizes = [number(d, 1) for d in (chosen.get('Size'), current.get('Size')) if d is not None]
        if len(set(declared_sizes)) > 1:
            raise LibraryError('SOURCE_STREAM_CHANGED')
        declared_size = declared_sizes[0] if declared_sizes else None
        title = text(detail.get('Name') or current.get('Name') or mid)
        return dict(
            url=checked_url,
            headers=cleaned_headers,
            title=title,
            declared_size=declared_size,
            play_session_id=play_session_id,
            server_id=self.saved['server_id'],
            user_id=self.saved['user_id'],
            item_id=entry,
            media_source_id=mid,
        )
