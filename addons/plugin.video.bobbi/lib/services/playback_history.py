"""One stock Kodi stream snapshot for a verified personal-file start."""
from copy import deepcopy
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
    expected_av = row.pop('facts_av', None)
    if expected_av is None:
        return False
    data = row['data']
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
        generation, revision = row['generation'], owner.stream_revision
        player = owner.player
        deadline = timer() + .3

        def current():
            return (not owner.closed and not owner.host.stopping.is_set() and owner.host.check_profile()
                    and owner.session.current is row and type(row['generation']) is int
                    and row['generation'] == generation and generation > 0
                    and row['state'] in ('submitted', 'playing') and row['data'] is data
                    and owner.session.current_request(request) and row['account'] == account == data['_account']
                    and row['request_id'] == request and data['_file_history'] == context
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
        return True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False
