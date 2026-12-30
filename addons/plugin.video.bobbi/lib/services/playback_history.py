"""Verified personal-file starts and user-confirmed track selections."""
from copy import deepcopy
from hashlib import sha256
import json
import re
from time import monotonic, time

from bobbi_core.playback_start_facts import identity, observation, project
from bobbi_platform.standard_subtitle_ui import request_id

_PROPERTIES = ('audiostreams', 'currentaudiostream', 'subtitles', 'currentsubtitle',
               'subtitleenabled', 'currentvideostream')


def capture_start(owner, row, *, rpc=None, clock=time, timer=monotonic):
    """The owner invokes this once after onAVStarted, before queuing history.

    Player.GetProperties does not identify the file. Recheck the actual
    player, request and selection on both sides of that single local read.
    """
    from bobbi_core.catalog_query import opaque
    from bobbi_core.file_ref import validate
    from bobbi_core.server_ref import PROVIDERS
    if rpc is None:
        from bobbi_platform.kodi import rpc
    expected_av, row.facts_av = row.facts_av, None
    if expected_av is None:
        return False
    data = row.data
    data.pop('_file_start_observation', None)
    try:
        context = deepcopy(data['_file_history'])
        if (type(context) is not dict or set(context) != {'file_ref', 'generation', 'session_id'}
                or type(context['generation']) is not int or context['generation'] < 1
                or type(context['session_id']) is not str or not re.fullmatch('[0-9a-f]{32}', context['session_id'])
                or type(expected_av) is not int or expected_av < 1):
            return False
        ref = validate(context['file_ref'])
        if ref['provider'] in PROVIDERS:
            return False
        scope = identity(data, ref)
        request, path = scope['request_id'], data['url']
        account = deepcopy(data['_account'])
        generation, revision = row.generation, owner.stream_revision
        player = owner.player
        deadline = timer() + .3

        def current():
            return (not owner.closed and not owner.host.stopping.is_set() and owner.host.check_profile()
                    and owner.session.current is row and type(row.generation) is int
                    and row.generation == generation and generation > 0
                    and row.state in ('submitted', 'playing') and row.data is data
                    and owner.session.current_request(request) and row.account == account == data['_account']
                    and row.request_id == request and data['_file_history'] == context
                    and type(data['_file_history']['generation']) is int
                    and validate(data['_file_history']['file_ref']) == ref
                    and data['url'] == path and identity(data, ref) == scope
                    and player.isPlayingVideo() and request_id(player) == request and player.getPlayingFile() == path
                    and type(owner.av_generation) is int and owner.av_generation == expected_av
                    and type(owner.stream_revision) is int and owner.stream_revision == revision
                    and timer() < deadline)

        if not current():
            return False
        active = [p['playerid'] for p in rpc('Player.GetActivePlayers', {}) if p.get('type') == 'video']
        if len(active) != 1 or type(active[0]) is not int or active[0] < 0 or not current():
            return False
        properties = rpc('Player.GetProperties', dict(playerid=active[0], properties=list(_PROPERTIES)))
        facts = project(properties)
        if not facts:
            return False
        value = observation(dict(schema=2, observation_key=opaque(ref), recorded_at=clock(), expected=scope,
                                 generation=context['generation'], session_id=context['session_id'], facts=facts), ref)
        if not current() or not owner.host.check_profile() or owner.session.current is not row:
            return False
        data['_file_start_observation'] = value
        if ref['provider'] == '115' and ref['fingerprint']:
            from lib.services.native_streams import PROPERTIES
            for kind, (listing, selected) in PROPERTIES.items():
                if kind == 'subtitle' and (data.get('subtitles_path') or data.get('_manual_subtitles')):
                    continue
                row.tracks.opening[kind] = dict(player=active[0], keys=_keys(kind, properties[listing]),
                    current=(properties[selected] or {}).get('index'),
                    visible=properties['subtitleenabled'] if kind == 'subtitle' else None)
        return True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False


def _keys(kind, rows):
    """Only unique track descriptions can survive renumbering on the same file."""
    from lib.services.native_streams import TRACK_FIELDS, external_marker, subtitle_label
    marker = external_marker() if kind == 'subtitle' else ''
    indices = {}
    for track in rows:
        if (not (track.get('language') or track.get('name'))
                or any(type(track.get(k, '')) is not str or len(track.get(k, '')) > 256
                       for k in ('language', 'name', 'codec'))
                or any(type(track.get(k, False)) is not bool for k in TRACK_FIELDS if k.startswith('is'))
                or type(track.get('channels', 0)) is not int
                or track.get('isexternal')
                or marker and subtitle_label(track.get('name'), '', marker)[2]):
            continue
        fields = [track.get(k) for k in TRACK_FIELDS if k != 'index']
        key = sha256(json.dumps([kind, fields], separators=(',', ':')).encode()).hexdigest()
        indices[key] = track['index'] if key not in indices else None
    return {index: key for key, index in indices.items() if index is not None}


def restore_choices(owner, row, read, rpc, current):
    """Only the initial unattached table can identify built-in subtitle tracks."""
    from lib.services.native_streams import selected_stream, startup_default, track_command
    for kind, opening in row.tracks.opening.items():
        wanted = row.data['_file_track_choices'].get(kind)
        if not wanted or getattr(row.tracks, 'manual_' + kind) or not current():
            continue
        active, visible = opening['current'], opening['visible']
        target = 'off' if wanted == 'off' else next((i for i, key in opening['keys'].items() if key == wanted), None)
        if target is None or (target == 'off' and not visible) or (target == active and visible is not False):
            continue
        try:
            seen = read(kind)
            if (startup_default(selected_stream(seen), seen['rows']) and seen['player'] == opening['player']
                    and _keys(kind, seen['rows']) == opening['keys']
                    and type(seen['current']) is type(active) and seen['current'] == active and seen['visible'] is visible
                    and owner.host.file_history.track_choices(row.data).get(kind) == wanted
                    and not getattr(row.tracks, 'manual_' + kind) and current()):
                rpc(*track_command(kind, seen['player'], target))
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            pass  # A lost response never permits replay.


def watch_choice(row, tracks, target):
    """The OSD consumes this visit before dispatch, even if the reply is lost."""
    kind = tracks.kind
    if kind not in row.tracks.opening:
        return
    if target == 'on':
        target = tracks.seen['current']
    if target == 'off':
        key = 'off'
    elif type(target) is int:
        key = row.tracks.opening[kind]['keys'].get(target)
        if not key or _keys(kind, tracks.seen['rows']).get(target) != key:
            return
    else:
        return
    row.tracks.pending[kind] = (tracks.video, key, None, False)


def confirm_choices(owner, row):
    """Kodi 21.3 caches even rejected setter indices for one second. Take two
    independent observations after dispatch, without a worker or a blocking wait.
    """
    from bobbi_platform.kodi import rpc
    from lib.services.native_streams import snapshot
    pending, now = row.tracks.pending, owner.session.clock()
    for kind, (video, key, due, second) in tuple(pending.items()):
        if due is None:
            pending[kind] = video, key, now + 1.05, False
            continue
        if now < due:
            continue
        del pending[kind]
        try:
            revision = owner.stream_revision
            video.require(owner, video.generation)
            seen = snapshot(rpc, kind, 'standard', path_matches=lambda path: path == video.path)
            video.require(owner, video.generation)
            if (seen['player'] != video.player_id or owner.stream_revision != revision
                    or row.pending_stop or not owner._bound_url(row)):
                continue
            active = seen['current']
            observed = 'off' if seen['visible'] is False else (
                _keys(kind, seen['rows']).get(active) if type(active) is int else None)
            if observed == key and kind not in pending:
                if second:
                    row.data.setdefault('_file_track_choices', dict(epoch=row.account['epoch']))[kind] = key
                else:
                    pending[kind] = video, key, owner.session.clock() + 1.05, True
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            pass
