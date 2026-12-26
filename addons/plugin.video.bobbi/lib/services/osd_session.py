"""Stock Kodi observations. A skin nonce can refer to this file, never choose another."""
from dataclasses import dataclass
from hashlib import sha256
import json

from bobbi_platform.standard_subtitle_ui import request_id
from lib.services.native_streams import current_video, snapshot


@dataclass(frozen=True)
class Video:
    generation: int
    av_generation: int
    player_id: int
    file_key: tuple
    path: str
    request: str
    selection: int

    @classmethod
    def observe(cls, owner, rpc, generation):
        player = owner.player
        player_id, key = current_video(rpc)
        video = cls(generation, owner.av_generation, player_id, key, player.getPlayingFile(),
                    request_id(player), owner.session.generation)
        video.require(owner, generation)
        return video

    def require(self, owner, generation):
        host, session, player = owner.host, owner.session, owner.player
        if (owner.closed or host.stopping.is_set() or not host.check_profile()
                or generation != self.generation or owner.av_generation != self.av_generation
                or session.generation != self.selection):
            raise ValueError('OSD_RETIRED')
        row = session.current
        if self.request:
            if (not session.current_request(self.request) or row['state'] != 'playing'
                    or row['generation'] != self.selection
                    or row['data']['url'].partition('|')[0] != self.path.partition('|')[0]):
                raise ValueError('OSD_CHANGED')
        elif row and row['state'] in ('selected', 'submitted', 'playing'):
            # A missing ListItem tag during takeover isn't a foreign player.
            raise ValueError('OSD_TRANSITION')
        if (not self.path or not player.isPlayingVideo() or request_id(player) != self.request
                or player.getPlayingFile() != self.path or not host.check_profile()):
            raise ValueError('OSD_CHANGED')
        return row['data'] if self.request else {}


def observation(owner, rpc, *, subtitles=False, metadata=False):
    """Read-only stock observation. Neither the playing URL nor account crosses IPC."""
    revision = owner.stream_revision
    video = Video.observe(owner, rpc, revision)
    track_key = (snapshot(rpc, 'subtitle', 'standard', observed=(video.player_id, video.file_key))['proof']
                 if subtitles else '')
    data = video.require(owner, owner.stream_revision)
    fields = [owner.stream_epoch, revision, video.selection, video.request, video.path, video.file_key, track_key]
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
            if session.current and session.current['request_id'] == request:
                session.retire('CANCELLED')
            if host.source_streams is not None:
                host.source_streams.revoke(request)
        raise
