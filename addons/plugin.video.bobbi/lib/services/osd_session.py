"""Stock Kodi observations. A skin nonce can refer to this file, never choose another."""
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from bobbi_core.ui_properties import OsdProperties as Keys
import json

from bobbi_platform.standard_subtitle_ui import request_id
from bobbi_platform.standard_session import matches_path
from lib.services.native_streams import LocalProjection, current_video, snapshot


class MenuVisit:
    """One resident lease, one pending visit and a decision bound to its seek."""
    def __init__(self, owner, window):
        self.owner, self.window = owner, window
        self.lease = uuid4().hex
        self.scope = self.decision_scope = ''
        self.next_seek = None
        self.closed = self.tail_hint_seen = False

    def reserve(self):
        self.next_scope = uuid4().hex
        self.next_playback = self.owner.session.generation, self.owner.av_generation
        self.window.setProperty(Keys.NEXT_SCOPE, self.next_scope)

    def sync(self):
        # Player and Monitor arrive independently. Reserve input for the
        # observed selection before the user opens the menu, even if the
        # Monitor announcement has not run yet. Track changes keep the seed.
        if self.next_playback != (self.owner.session.generation, self.owner.av_generation) and self.current():
            self.reserve()

    def seed(self):
        self.reserve()
        self.rotate_panel()

    def rotate_panel(self):
        self.next_panel = uuid4().hex
        self.window.setProperty(Keys.NEXT_STREAM_PANEL, self.next_panel)


    def current(self):
        return not self.closed and self.window.getProperty(Keys.STOCK) == self.lease

    def bind(self, video, claimed, reserved):
        token, playback = reserved
        if playback != (video.selection, video.av_generation):
            # A new video cannot receive taps queued for its predecessor.
            token = uuid4().hex
        self.scope = token
        self.decision_scope, self.next_seek = '', None
        self.tail_hint_seen = False
        self.window.setProperty(Keys.TAP_SCOPE, token)
        if claimed != token:
            self.window.setProperty(Keys.TRANSPORT_SCOPE, token)

    def allows(self, token):
        return bool(token and self.current() and self.scope == token == self.window.getProperty(Keys.TAP_SCOPE))

    def take_decision(self, seek):
        token, self.decision_scope = self.decision_scope, ''
        if not token or not self.current():
            return False
        active = self.window.getProperty(Keys.DECISION_SCOPE) == token
        self.window.clearProperty(Keys.DECISION_SCOPE)
        return active and self.next_seek is not None and self.next_seek + 1 == seek

    def publish_decision(self, seek):
        self.decision_scope, self.next_seek = uuid4().hex, seek
        self.window.setProperty(Keys.DECISION_SCOPE, self.decision_scope)


@dataclass(frozen=True)
class Video:
    generation: int
    av_generation: int
    player_id: int
    file_key: tuple
    path: str
    request: str
    selection: int
    projection: LocalProjection = None

    @classmethod
    def observe(cls, owner, rpc, generation):
        player = owner.player
        player_id, key = current_video(rpc)
        request, row = request_id(player), owner.session.current
        projection = None
        if request and row and row.data and not matches_path(row.data, key[-1]):
            projection = LocalProjection.capture(row, key[-1])
            if projection is None:
                raise ValueError('OSD_CHANGED')
        video = cls(generation, owner.av_generation, player_id, key, player.getPlayingFile(),
                    request, owner.session.generation, projection)
        video.require(owner, generation)
        return video

    def require(self, owner, generation):
        host, session, player = owner.host, owner.session, owner.player
        if (owner.closed or host.stopping.is_set() or not host.check_profile()
                or generation != self.generation or owner.av_generation != self.av_generation
                or session.generation != self.selection):
            raise ValueError('OSD_RETIRED')
        if not self.path or not player.isPlayingVideo():
            raise ValueError('OSD_CHANGED')
        row = session.current
        if self.request:
            if (not session.current_request(self.request) or row.state not in ('submitted', 'playing')
                    or row.generation != self.selection
                    or not matches_path(row.data, self.path)):
                raise ValueError('OSD_CHANGED')
            if self.projection is not None:
                same_path = (matches_path(row.data, self.path) and player.getPlayingFile() == self.path
                             if self.projection.proof and self.projection.proof[0] == 'library_plugin'
                             else self.path == self.projection.path)
                if not same_path or not self.projection.current(owner, row):
                    raise ValueError('OSD_CHANGED')
        elif row and row.state in ('selected', 'submitted', 'playing'):
            # A missing ListItem tag during takeover isn't a foreign player.
            raise ValueError('OSD_TRANSITION')
        if self.projection is None and (request_id(player) != self.request or player.getPlayingFile() != self.path):
            raise ValueError('OSD_CHANGED')
        if not host.check_profile() or session.current is not row:
            raise ValueError('OSD_CHANGED')
        return row.data if self.request else {}


def cast_portraits(owner, limit):
    """Only use actor thumbnails Kodi already has for this playing item.

    Never pass a remote URL or an image service capability to a texture worker.
    A cache eviction after this lookup simply leaves the native credits intact.
    """
    from bobbi_core.artwork import ART

    service = getattr(owner.host, 'images', None)
    if not service or not service.started or service.closed:
        return []
    local = f'http://127.0.0.1:{service.server.server_port}/art/{service.server.token}/'
    public = 'https://image.tmdb.org'
    result, seen = [], set()
    for actor in owner.player.getVideoInfoTag().getActors()[:16]:
        thumbnail = actor.getThumbnail()
        if not isinstance(thumbnail, str) or not 1 <= len(thumbnail) <= 512:
            continue
        if thumbnail.startswith('image://') and thumbnail.endswith('/'):
            from urllib.parse import unquote
            thumbnail = unquote(thumbnail[8:-1])
        if thumbnail.startswith(local):
            path = '/t/p/' + thumbnail[len(local):]
        elif thumbnail.startswith(public):
            path = thumbnail[len(public):]
        else:
            continue
        if not ART.fullmatch(path) or path in seen:
            continue
        seen.add(path)
        cached = service.cache.cached_file(path)
        if cached is not None and cached.is_absolute():
            result.append(str(cached))
            if len(result) == limit:
                break
    return result if owner.host.images is service and not service.closed else []


@dataclass
class PausedChapter:
    """Bounded check for an Amlogic decoder flush after a long pause.

    A flush can display the *next* keyframe. Only a large, stable overshoot
    after our one acknowledged seek qualifies for a single correction.
    """
    video: Video
    scope: str
    serial: int
    target: int
    started: float
    sample: int = -1
    sampled_at: float = 0

    def due(self, now):
        return now >= (self.started + .18 if self.sample < 0 else self.sampled_at + .08)

    def current(self, owner, kodi, now):
        return (now - self.started <= .72
                and kodi.getCondVisibility('Player.Paused')
                and kodi.getCondVisibility('Player.SeekEnabled')
                and not kodi.getCondVisibility(
                    'Player.Seeking | Player.Caching | Integer.IsGreater(Playlist.Length(video),1)')
                and owner.last_seek == (self.serial, self.target))


def observation(owner, rpc, *, subtitles=False, metadata=False):
    """Read-only stock observation. Neither the playing URL nor account crosses IPC."""
    revision = owner.stream_revision
    video = Video.observe(owner, rpc, revision)
    catalog_ids = {} if subtitles and metadata else None
    track_key = (snapshot(rpc, 'subtitle', 'standard', observed=(video.player_id, video.file_key),
                          catalog_ids=catalog_ids)['proof']
                 if subtitles else '')
    data = video.require(owner, owner.stream_revision)
    fields = [owner.stream_epoch, revision, video.selection, video.request, video.path, video.file_key, track_key]
    if video.projection is not None:
        fields.append(video.projection)
    if not video.request and subtitles:
        fields.append(owner.host.accounts.snapshot())
    result = dict(proof=sha256(json.dumps(fields).encode()).hexdigest())
    if metadata and subtitles and data:
        from lib.services.subtitle_fallback import playback_context
        context = playback_context(data, None)
        info = data.get('video_info') or {}
        if data.get('_owned_source') and isinstance(data.get('_osd'), dict):
            for key in ('imdb', 'tmdb'):
                if not context.get(key):
                    context[key] = data['_osd'].get(key)
        show = data.get('showtitle') or info.get('tvshowtitle')
        if isinstance(show, str) and show and '://' not in show:
            result['showtitle'] = show[:256]
        for key in ('title', 'release', 'imdb'):
            value = context.get(key)
            if isinstance(value, str) and '://' not in value and '=' not in value:
                result[key] = value[:256]
        for key in ('year', 'season', 'episode', 'tmdb'):
            value = context.get(key)
            if value is None:
                value = info.get(key)
            if type(value) is int:
                result[key] = value
        if context['mode'] == 'series' and 'showtitle' not in result and not data.get('_owned_source'):
            result['showtitle'] = result.get('title', '')
    if catalog_ids is not None:
        from lib.services.subtitle_fallback import manual_catalog
        series = video.file_key[0] == 'episode' or bool(result.get('showtitle'))
        hint = manual_catalog(catalog_ids, result.get('tmdb'), series, getattr(owner.host, 'plugin_root', None))
        if hint:
            video.require(owner, owner.stream_revision)
            result['subtitle_catalog'] = hint
    return result


def submit_version(owner, data, require_current):
    """Single-shot switch on the owner thread. No global Stop, late Seek or retry."""
    from bobbi_platform.kodi import standard_handoff
    from bobbi_platform.playback import selected_identity

    request = data['request_id']
    session, host = owner.session, owner.host
    identity = selected_identity(data['url'])

    def admit():
        # Handoff invokes this after ListItem construction, immediately before
        # Player.play(). Back, profile loss or a superseding selection wins.
        require_current()
        if host.owner_work_pending():
            return False
        owner.clear_subtitle_state()
        session.select(request, data['_account'])
        if not session.register(request, data)['accepted']:
            return False
        owner.prepared_request = owner.prepared_session = None
        return session.current_request(request) and host.check_profile()

    handoff = standard_handoff(identity, -1, ready=admit)
    try:
        if not handoff.submit(identity, data)['opened']:
            raise ValueError('OSD_CHANGE_CANCELLED')
    except Exception:
        if handoff.state == 'submission_unknown':
            # The player may be opening this exact stream. Leave its owner
            # in place to observe AV start, never retry or revoke the stream.
            host.report('OSD_VERSION_SUBMISSION_UNKNOWN')
        else:
            if session.current and session.current.request_id == request:
                session.retire('CANCELLED')
            if host.source_streams is not None:
                host.source_streams.revoke(request)
        raise
