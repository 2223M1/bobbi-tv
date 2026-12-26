"""Controls only for an explicit action on the attended test box."""
import re
import time
from pathlib import Path

if 'stock_video' not in globals():
    from ce_stock_player import StockRejected, stock_video, stock_same


def control_source():
    return Path(__file__).read_text(encoding='utf-8') + '\n'


STOCK_ACTIONS = ('stop', 'pause', 'resume', 'stepforward', 'stepback', 'showsubtitles', 'nextsubtitle',
                 'audionextlanguage', 'subtitledelayplus', 'subtitledelayminus', 'audiodelayplus',
                 'audiodelayminus', 'osd', 'seek-percent', 'audio-index', 'subtitle-index', 'subtitle-off')


def stock_action(rpc, action, *, file_sha256, request=None, percent=None, index=None, wait=time.sleep):
    """Explicit operator input only. A lost reply is indeterminate and is never replayed."""
    if (action not in STOCK_ACTIONS or not isinstance(file_sha256, str)
            or not re.fullmatch('[0-9a-f]{64}', file_sha256)
            or (request is not None and not re.fullmatch('[0-9a-f]{32}', str(request)))
            or (action in ('audio-index', 'subtitle-index')) != (index is not None)
            or (index is not None and (type(index) is not int or not 0 <= index < 256))
            or (action == 'seek-percent') != (percent is not None)
            or (percent is not None and (type(percent) not in (float, int) or not 0 <= percent < 100))):
        raise ValueError('ACTION_SCOPE')
    admitted = time.monotonic()
    keys = ['time', 'totaltime', 'speed', 'percentage', 'currentaudiostream', 'currentsubtitle', 'subtitleenabled']
    if index is not None:
        keys.append('audiostreams' if action == 'audio-index' else 'subtitles')
    before = stock_video(rpc, keys, request=request, file_sha256=file_sha256)
    if before is None:
        raise ValueError('NO_ACTIVE_VIDEO')
    params = {'playerid': before['playerid']}
    if action == 'stop':
        method = 'Player.Stop'
    elif action in ('pause', 'resume'):
        method = 'Player.PlayPause'
        params['play'] = action == 'resume'
    elif action == 'seek-percent':
        method = 'Player.Seek'
        params['value'] = {'percentage': percent}
    elif action == 'subtitle-off':
        method = 'Player.SetSubtitle'
        params['subtitle'] = 'off'
    elif index is not None:
        if sum(type(s.get('index')) is int and s['index'] == index
               for s in before['properties'].pop(keys[-1])) != 1:
            raise ValueError('TRACK_NOT_AVAILABLE')
        keys.pop()
        if action == 'audio-index':
            method = 'Player.SetAudioStream'
            params.update(stream=index)
        else:
            method = 'Player.SetSubtitle'
            params.update(subtitle=index, enable=True)
    else:
        method, params = 'Input.ExecuteAction', {'action': action}
    if not stock_same(before, stock_video(rpc, request=request, file_sha256=file_sha256)):
        raise ValueError('PLAYBACK_CHANGED')
    if time.monotonic() - admitted > 5:
        raise TimeoutError('OBSERVATION_EXPIRED')
    result = dict(mode='attended_stock_kodi', atomic_instance_bound=False, retry_allowed=False,
                  action=action, before=before, state='unconfirmed', acknowledged=False)
    try:
        reply = rpc(method, params)
        if reply != 'OK' and not isinstance(reply, dict):
            if reply is False:
                result['state'] = 'action_rejected'
            return result
        result['acknowledged'] = True
        # Idle is observable, the reason for termination is not. In particular
        # never infer STOP or natural EOF merely because the player disappeared.
        for _ in range(12 if action == 'stop' else 1):
            if time.monotonic() - admitted > 12:
                break
            wait(.25)
            after = stock_video(rpc, keys)
            if after is None:
                result['state'] = 'idle_observed' if action == 'stop' else 'ended_during_action'
                return result
            if not stock_same(before, after):
                result['state'] = 'different_item_observed'
                return result
            result['after'] = after
            if action != 'stop':
                props = after['properties']
                matched = {
                    'audio-index': props.get('currentaudiostream', {}).get('index') == index,
                    'subtitle-index': (props.get('currentsubtitle', {}).get('index') == index
                                       and props.get('subtitleenabled') is True),
                    'subtitle-off': props.get('subtitleenabled') is False,
                    'pause': props.get('speed') == 0,
                    'resume': props.get('speed') == 1,
                    'seek-percent': (percent is not None and type(props.get('percentage')) in (int, float)
                                     and abs(props['percentage'] - percent) <= 2),
                }.get(action)
                result['state'] = 'observed_after_action' if matched is not False else 'action_acknowledged_pending'
                return result
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        if isinstance(error, StockRejected) and not result['acknowledged']:
            result['state'] = 'action_rejected'
        result['error_type'] = type(error).__name__
    return result
