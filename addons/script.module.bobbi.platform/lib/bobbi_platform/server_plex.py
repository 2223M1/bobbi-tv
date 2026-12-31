"""PMS library, player and notification adapter. A Part ID identifies the file."""
from hashlib import sha256
import re
from uuid import uuid4

from bobbi_core.server_ref import file_id, parts
from bobbi_core.server_description import observed
from . import plex_metadata as metadata
from .pan_accounts import PanError
from .pan_tokens import local_listing, number, text, page_number, scan_page_proof
from .plex_metadata import ident as _id, rows as _rows
from .server_http import PLEX_ACCOUNT, Session, address
from .server_online import ServerEvent

_LIBRARY = 'com.plexapp.plugins.library'


def public_identity(location, deadline, cancelled):
    """An unauthenticated probe before assigning a PMS token to a candidate."""
    from bobbi_core.library_contract import LibraryError
    session = Session('plex', location, None, device_id=uuid4().hex)
    session.deadline, session.cancelled = deadline, cancelled
    try:
        return _id(_container(session.request('/identity')).get('machineIdentifier'))
    except PanError:
        raise LibraryError('SERVER_DISCOVERY_CHANGED') from None


def _container(value):
    if type(value) is not dict or type(value.get('MediaContainer')) is not dict:
        raise PanError('PAN_REPLY_INVALID')
    return value['MediaContainer']


def notification(message, user_id):
    """Only a fully processed PMS item is eligible for directory verification."""
    envelope = message.get('NotificationContainer') if type(message) is dict else None
    if type(envelope) is not dict:
        return None
    kind = envelope.get('type')
    field = {'timeline': 'TimelineEntry', 'playing': 'PlaySessionStateNotification',
             'library': 'LibraryTimelineEntry'}.get(kind) if type(kind) is str else None
    if not field:
        return None
    try:
        items, processed, removed = [], set(), False
        for row in _rows(envelope, field, 64):
            user = row.get('userID', row.get('userId'))
            if user is not None and str(user) != user_id:
                continue
            if kind == 'playing' and row.get('state') not in ('stopped', 'paused'):
                continue
            state = row.get('state')
            if kind == 'timeline' and (type(state) is not int or state not in (1, 5, 9)):
                continue
            removed = removed or state == 9
            ident = _id(row.get('ratingKey', row.get('itemID')))
            if ident not in items:
                items.append(ident)
            if kind == 'timeline' and state == 5 and row.get('type') in (None, 1, 4, 'movie', 'episode'):
                processed.add(ident)
        if items:
            # A deletion never authorizes an index fetch. A mixed frame can
            # still invalidate the view and leave fresh reads to the user.
            if kind == 'playing' or removed:
                return ServerEvent('UserDataChanged' if kind == 'playing' else 'LibraryRemoved', tuple(items[:32]))
            positive = tuple(items[:16])
            return ServerEvent('LibraryChanged', tuple(items[:32]), positive,
                               tuple(item for item in positive if item in processed))
    except PanError:
        return None


def _selected_part(item, pid):
    # Exhaust parts() so a duplicate ID in a later edition cannot be hidden.
    selected = [(m, p) for m, p, _, _ in metadata.parts(item) if _id(p['id']) == pid]
    if len(selected) != 1 or item.get('type') not in ('movie', 'episode'):
        raise PanError('PAN_FILE_CHANGED')
    return selected[0]


def _session_stamp(saved, item, media, part):
    # Server IDs can be reused. Bind timeline reports to the opened asset,
    # including the PMS key revision, without retaining paths in the host.
    value = (saved['server_id'], saved['user_id'], saved.get('device_id'), _id(item['ratingKey']),
             number(item.get('duration') or 0), _id(media['id']), metadata.part_key(part), number(part.get('size'), 1),
             number(media.get('duration') or 0), number(part.get('duration') or 0),
             tuple((metadata.part_key(p), number(p.get('duration') or 0)) for p in media['Part']))
    return sha256(repr(value).encode('ascii')).hexdigest()[:16]


class Client:
    provider = 'plex'

    def __init__(self, value, session=None):
        self.saved = value
        self.session = session or Session('plex', value['location'], value['token'], device_id=value.get('device_id'))

    def __repr__(self):
        return '<Plex library: credentials hidden>'

    def verify(self, cloud=None):
        cloud = cloud or Session('plex', PLEX_ACCOUNT, self.saved['user_token'], device_id=self.saved.get('device_id'))
        # Registration has one total budget even though identity uses the
        # fixed Plex account origin and the separately configured PMS origin.
        cloud.deadline = getattr(self.session, 'deadline', None)
        cloud.operation = getattr(self.session, 'operation', None)
        user = cloud.request('/api/v2/user')
        uid = _id(user.get('id')) if type(user) is dict else _id(None)
        resources = cloud.request('/api/v2/resources', query={'includeHttps': 1, 'includeRelay': 1})
        sid = _id(_container(self.session.request('/identity')).get('machineIdentifier'))
        if (type(resources) is not list or len(resources) > 256 or not any(
                type(row) is dict and row.get('clientIdentifier') == sid
                and row.get('accessToken') == self.saved['token']
                and 'server' in str(row.get('provides', '')).split(',') for row in resources)):
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        _rows(_container(self.session.request('/library/sections')), 'Directory')
        return sid, uid

    def _identity(self, *, user_scoped_read=False):
        if _container(self.session.request('/identity')).get('machineIdentifier') != self.saved['server_id']:
            raise PanError('PAN_ACCOUNT_ID_INVALID')

    def _local(self, row):
        return (row.get('source') in (None, '', 'server://' + self.saved['server_id'] + '/' + _LIBRARY)
                and row.get('providerIdentifier', _LIBRARY) == _LIBRARY)

    def _metadata(self, entry, *, detail=False):
        query = dict(includeMarkers=1, includeChapters=1, includeGuids=1) if detail else None
        value = _container(self.session.request('/library/metadata/' + _id(entry), query=query))
        rows = _rows(value, 'Metadata', 1)
        if (len(rows) != 1 or _id(rows[0].get('ratingKey')) != entry or not self._local(rows[0])
                or value.get('identifier', _LIBRARY) != _LIBRARY):
            raise PanError('PAN_FILE_CHANGED')
        self._bind_section(rows[0], value.get('librarySectionID'))
        return rows[0]

    @staticmethod
    def _bind_section(row, section):
        if section is not None and _id(row.setdefault('librarySectionID', section)) != _id(section):
            raise PanError('PAN_FILE_CHANGED')

    def _item(self, entry):
        result = metadata.card(self._metadata(entry, detail=True), detail=True)
        if not result:
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        return result

    @staticmethod
    def _parents(item):
        kind = item.get('type')
        if kind not in ('movie', 'episode'):
            return
        yield 'root'
        yield 'item:' + _id(item['ratingKey'])
        if item.get('librarySectionID') is None:
            return
        section = _id(item['librarySectionID'])
        if kind == 'movie':
            yield 'section:' + section + ':movie'
        else:
            yield 'section:' + section + ':show'
            if item.get('grandparentRatingKey'):
                yield 'show:' + section + ':' + _id(item['grandparentRatingKey'])
            if item.get('parentRatingKey'):
                yield 'season:' + section + ':' + _id(item['parentRatingKey'])

    def _files(self, entry, descriptions=None, progress=None, *, parents=None, item=None):
        if item is None:
            item = self._metadata(entry)
            parent = getattr(getattr(self.session, 'operation', None), 'direct_parent', None)
            if parent and item.get('librarySectionID') is not None and parent not in self._parents(item):
                raise PanError('PAN_PAGE_EXPIRED')
        if descriptions is not None:
            if any(not _rows(media, 'Part') for media in _rows(item, 'Media')):
                raise PanError('PAN_REPLY_INVALID')
        if parents is not None:
            parents.update(self._parents(item))
        if progress is not None:
            from .server_progress import item_progress
            progress.update(item_progress('plex', entry, item))
        if descriptions is not None:
            description = observed('plex', entry, item_type=item.get('type'),
                title=item.get('title'), overview=item.get('summary'), year=item.get('year'),
                series_title=item.get('grandparentTitle'), season=item.get('parentIndex'),
                episode=item.get('index'), ids=metadata.external_ids(item), series_tmdb=metadata.series_tmdb(item))
        result = []
        for media, part, index, count in metadata.parts(item):
            fid = file_id(entry, _id(media['id']), _id(part['id']), index, count)
            row = dict(file_id=fid, server_id=self.saved['server_id'], name=metadata.basename(part, index, count),
                       size=number(part.get('size'), 1), directory=False)
            result.append((row, self._part_url(part)))
            if descriptions is not None:
                descriptions[fid] = description
        return result

    def _page_files(self, parent, section, rows):
        files = {}
        for row in rows:
            if not self._local(row):
                raise PanError('PAN_PAGE_EXPIRED')
            self._bind_section(row, section)
            if row.get('type') not in ('movie', 'episode') or parent not in self._parents(row):
                continue
            try:
                key = _id(row['ratingKey'])
                descriptions = {}
                versions = self._files(key, descriptions, item=row)
                if len(versions) == 1:
                    selected, _ = versions[0]
                    files[key] = selected, descriptions[selected['file_id']]
            except (TypeError, ValueError):
                continue  # A thin listing still has a full ratingKey route.
        return files

    def _hub(self, view, offset, size):
        # These PMS hubs use count/limit instead of Container paging. Keep a
        # bounded, stable result window. Do not follow server-supplied links.
        if view.startswith('view:search:'):
            route = '/hubs/search'
            query = dict(query=text(view[12:], 120), limit=20)
        elif view.startswith('view:similar:'):
            route = '/library/metadata/' + _id(view[13:]) + '/similar'
            query = dict(count=60)
        else:
            route = '/hubs/continueWatching'
            query = dict(count=60, includeGuids=1)
        value = _container(self.session.request(route, query=query))
        if value.get('identifier', _LIBRARY) != _LIBRARY:
            raise PanError('PAN_REPLY_INVALID')
        items = {}
        hubs = _rows(value, 'Hub', 64) if 'Hub' in value else [value]
        # Newer servers combine On Deck with Continue Watching. Only a
        # not-yet-started episode qualifies when no dedicated hub exists.
        combined = view == 'view:nextup' and not any(h.get('hubIdentifier') == 'home.ondeck' for h in hubs)
        for hub in hubs:
            name = hub.get('hubIdentifier')
            if name and route == '/hubs/continueWatching':
                if name != ('home.ondeck' if view == 'view:nextup' and not combined else 'home.continue'):
                    continue
            if hub.get('identifier', _LIBRARY) != _LIBRARY or not self._local(hub):
                continue
            for key in ('Metadata', 'Directory'):
                for row in _rows(hub, key):
                    if (type(row.get('type')) is not str or row.get('type') not in metadata.KINDS
                            or not row.get('ratingKey') or not self._local(row)):
                        continue
                    if view == 'view:nextup' and (row.get('type') != 'episode' or
                                                 combined and (row.get('viewOffset') or row.get('viewCount'))):
                        continue
                    ident = _id(row['ratingKey'])
                    if 'key' in row and row['key'] not in ('/library/metadata/' + ident,
                                                         '/library/metadata/' + ident + '/children'):
                        continue
                    items.setdefault(ident, row)
        return list(items.values())[offset:offset + size], len(items)

    def recent_ids(self, parent, page, size):
        """Request local video identifiers only within the registered PMS root."""
        page_number(page, size)
        self._identity()
        offset = (page - 1) * size
        query = {'X-Plex-Container-Start': offset, 'X-Plex-Container-Size': size, 'sort': 'addedAt:desc'}
        section = None
        if parent == 'root':
            path = '/library/recentlyAdded'
        else:
            kind, section, key = parent.split(':')
            section = _id(section)
            if kind == 'section' and key in ('movie', 'show'):
                path = '/library/sections/' + section + '/all'
                query['type'] = 1 if key == 'movie' else 4
            elif kind in ('show', 'season'):
                path = '/library/metadata/' + _id(key) + ('/allLeaves' if kind == 'show' else '/children')
            else:
                raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        rows, total = self._page(path, query, section, offset, size)
        return tuple(_id(row['ratingKey']) for row in rows
                     if self._local(row) and row.get('type') in ('movie', 'episode')), total

    def _page(self, path, query, section, offset, size):
        container = _container(self.session.request(path, query=query))
        rows = _rows(container, 'Metadata', size)
        total = number(container.get('totalSize', container.get('size', len(rows))))
        if (container.get('identifier', _LIBRARY) != _LIBRARY
                or section and str(container.get('librarySectionID', section)) != section
                or number(container.get('offset', 0)) != offset
                or offset > total or len(rows) != min(size, total - offset)):
            raise PanError('PAN_REPLY_INVALID')
        return rows, total

    def page_rows(self, parent, page, size, *, display=False, episode_order=False):
        """One bounded page of authenticated video rows, without detail fan-out."""
        page_number(page, size)
        offset = (page - 1) * size
        if parent == 'root':
            rows = _rows(_container(self.session.request('/library/sections')), 'Directory')
            items = [dict(Id=_id('section_' + _id(r.get('key'))), Name=text(r.get('title'), 512),
                          Type='CollectionFolder', IsFolder=True) for r in rows if r.get('type') in ('movie', 'show')]
            return items[offset:offset + size], len(items)
        if parent in ('view:resume', 'view:nextup') or parent.startswith(('view:search:', 'view:similar:')):
            rows, total = self._hub(parent, offset, size)
        else:
            query = {'X-Plex-Container-Start': offset, 'X-Plex-Container-Size': size, 'includeGuids': 1}
            section = None
            if parent.startswith('folder:section_'):
                section = _id(parent[15:])
                path = '/library/sections/' + section + '/all'
            elif parent.startswith('folder:'):
                path = '/library/metadata/' + _id(parent[7:]) + '/children'
            elif parent == 'view:recent':
                path = '/library/recentlyAdded'
            elif parent == 'view:collections':
                path = '/library/all'
                query.update(type=18)
            else:
                raise PanError('PAN_DIRECTORY_UNAVAILABLE')
            rows, total = self._page(path, query, section, offset, size)
        cards = [card for row in rows if self._local(row) and (card := metadata.card(row))]
        if len({card['Id'] for card in cards}) != len(cards):
            raise PanError('PAN_REPLY_INVALID')
        return cards, total

    def season_episode_page(self, season_id, page, size):
        return self.page_rows('folder:' + _id(season_id), page, size, display=True, episode_order=True)

    def _part_url(self, part):
        url = address(self.session.base, metadata.part_key(part))
        if self.saved.get('token') and self.saved['token'] in url:
            raise PanError('PAN_MEDIA_UNSUPPORTED')
        return url

    def prepare_playback(self, item_id, media_id):
        """Grant only the exact original Part. The host checks the first Range."""
        entry, pid = _id(item_id), _id(media_id)
        self._identity()
        item = self._metadata(entry)
        media, part = _selected_part(item, pid)
        session_id = _session_stamp(self.saved, item, media, part) + uuid4().hex[:16]
        return dict(url=self._part_url(part), size=number(part.get('size'), 1), play_session_id=session_id)

    def _write(self, path, **kwargs):
        # Only the admitting host owns this guard. A captured credential
        # alone cannot authorize a manual edit or a playback update.
        guard = getattr(self, 'before_write', None)
        if not callable(guard):
            raise PanError('PAN_ACCOUNT_CHANGED')
        guard()
        self.session.request(path, empty_response=True, **kwargs)

    def report_playback(self, event, body):
        """PMS tracks one timeline per ratingKey, not per edition.

        A fresh comparison precedes every write. The host owns the playback
        request and its account lease; a conflict stops that reporter.
        """
        if event not in ('start', 'progress', 'stop') or type(body) is not dict:
            raise PanError('PAN_ROUTE_REJECTED')
        entry, pid = _id(body.get('ItemId')), _id(body.get('MediaSourceId'))
        baseline, session_id = body.get('Baseline'), body.get('PlaySessionId')
        if (type(baseline) is not dict or type(baseline.get('Played')) is not bool
                or type(baseline.get('PlaybackPositionTicks')) is not int or baseline['PlaybackPositionTicks'] < 0
                or type(session_id) is not str or not re.fullmatch('[0-9a-f]{32}', session_id)
                or not self.saved.get('device_id') or body.get('Failed')):
            raise PanError('PAN_FILE_CHANGED')
        self._identity()
        item = self._metadata(entry)
        media, part = _selected_part(item, pid)
        current = metadata.user_data(item)
        unit = metadata.TICKS_PER_MS
        if (not current or not session_id.startswith(_session_stamp(self.saved, item, media, part))
                or baseline['Played'] != current['Played']
                or baseline['PlaybackPositionTicks'] // unit != current['PlaybackPositionTicks'] // unit):
            raise PanError('PAN_FILE_CHANGED')
        duration = number(part.get('duration') or media.get('duration') or item.get('duration'), 1)
        position = number(body.get('PositionTicks')) // unit
        if position > duration or duration > 864000000:
            raise PanError('PAN_FILE_CHANGED')
        final = True
        if len(media['Part']) > 1:
            lengths = [number(p.get('duration'), 1) for p in media['Part']]
            index = media['Part'].index(part)
            duration = sum(lengths)
            if duration > 864000000:
                raise PanError('PAN_FILE_CHANGED')
            position += sum(lengths[:index])
            final = index + 1 == len(lengths)
        state = 'stopped' if event == 'stop' else 'paused' if body.get('IsPaused') else 'playing'
        self._write('/:/timeline', method='POST', play_session_id=session_id, query=dict(
            ratingKey=entry, key='/library/metadata/' + entry, state=state, time=position, duration=duration))
        return position * unit, final

    def set_played(self, item_id, played):
        if type(played) is not bool:
            raise PanError('PAN_ROUTE_REJECTED')
        entry = _id(item_id)
        self._identity()
        self._write('/:/scrobble' if played else '/:/unscrobble', method='PUT',
                    query=dict(identifier=_LIBRARY, key=entry))
        return dict(ok=True, item_id=entry, played=played)

    def list_files(self, parent='root', page=1, size=10):
        page_number(page, size)
        self._identity()
        operation = getattr(self.session, 'operation', None)
        is_scan = getattr(operation, 'kind', None) == 'scan'
        if parent == 'root':
            rows = _rows(_container(self.session.request('/library/sections')), 'Directory')
            sections = [dict(file_id='section:' + _id(row.get('key')) + ':' + row['type'],
                name=text(row.get('title')), directory=True, size=0)
                for row in rows if row.get('type') in ('movie', 'show')]
            return local_listing(self.session, parent, sections, page, size)
        if re.fullmatch(r'item:[A-Za-z0-9_-]{1,128}', parent):
            descriptions = {} if is_scan else None
            requested = getattr(operation, 'server_roots', ()) if descriptions is not None else ()
            parents = set() if requested else None
            files = self._files(parent[5:], descriptions, parents=parents)
            result = local_listing(self.session, parent, [row for row, _ in files], page, size)
            if requested:
                result['catalog_parents'] = tuple(sorted(parents.intersection(requested)))
            if descriptions is not None:
                result['catalog_descriptions'] = {row['file_id']: descriptions[row['file_id']] for row in result['items']}
                if not files:
                    result['excluded_versions'] = {'unverified': 1}
            return result
        section_match = re.fullmatch(r'section:([A-Za-z0-9_-]{1,128}):(movie|show)', parent)
        show_match = re.fullmatch(r'show:([A-Za-z0-9_-]{1,128}):([A-Za-z0-9_-]{1,128})', parent)
        season_match = re.fullmatch(r'season:([A-Za-z0-9_-]{1,128}):([A-Za-z0-9_-]{1,128})', parent)
        if section_match is not None:
            section, kind = section_match.groups()
            plex_type = 1 if kind == 'movie' else 2
            child_prefix = 'item:' if kind == 'movie' else f'show:{section}:'
            extra_query = {}
        elif show_match is not None:
            section, show_rk = show_match.groups()
            plex_type = 3
            child_prefix = f'season:{section}:'
            extra_query = {'parent': show_rk}
        elif season_match is not None:
            section, season_rk = season_match.groups()
            plex_type = 4
            child_prefix = 'item:'
            extra_query = {'parent': season_rk}
        else:
            raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        offset = (page - 1) * size
        scan_files = is_scan and child_prefix == 'item:' and callable(getattr(operation, 'frontier_verifier', None))
        if scan_files:
            extra_query['includeGuids'] = 1
        value = _container(self.session.request('/library/sections/' + section + '/all', query={
            'type': plex_type, 'X-Plex-Container-Start': offset, 'X-Plex-Container-Size': size, **extra_query}))
        rows = _rows(value, 'Metadata', size)
        total = number(value.get('totalSize'))
        if (str(value.get('librarySectionID')) != section or number(value.get('offset', 0)) != offset
                or offset > total or len(rows) != min(size, total - offset)):
            raise PanError('PAN_REPLY_INVALID')
        leaf = {'leaf_container': True} if is_scan and child_prefix == 'item:' else {}
        items = [dict(file_id=child_prefix + _id(row.get('ratingKey')), name=text(row.get('title')),
                      directory=True, size=0, **leaf) for row in rows]
        has_more = offset + len(rows) < total
        scan_page_proof(self.session, parent, items, page=page, size=size, total=total, has_more=has_more)
        result = dict(items=items, has_more=has_more)
        if scan_files:
            if value.get('identifier', _LIBRARY) != _LIBRARY:
                raise PanError('PAN_PAGE_EXPIRED')
            result['catalog_files'] = self._page_files(parent, section, rows)
        return result

    def resolve_original(self, selected):
        self._identity()
        entry, _, _, _, _ = parts(selected['file_id'])
        for row, url in self._files(entry):
            if row == selected:
                return dict(url=url, size=row['size'], original=True, headers=self.session.headers())
        raise PanError('PAN_FILE_CHANGED')

    def read_progress(self, selected):
        """Item progress only; exact Part lookup never upgrades its scope."""
        self._identity()
        progress = {}
        entry, _, _, _, _ = parts(selected['file_id'])
        if not any(row == selected for row, _ in self._files(entry, progress=progress)):
            raise PanError('PAN_FILE_CHANGED')
        return progress
