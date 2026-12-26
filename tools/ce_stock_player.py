"""Stock Kodi 21 trial helpers. Also sent verbatim with attended diagnostic scripts."""
import hashlib
import json
import math
import re
import socket
import time
from pathlib import Path


def stock_source():
    return Path(__file__).read_text(encoding='utf-8') + '\n'


class StockRejected(RuntimeError):
    """A correlated JSON-RPC error is different from losing the connection."""


def stock_rpc(method, params=None, timeout=3):
    """One request on Kodi's local TCP interface. Never enable services or replay an action."""
    deadline = time.monotonic() + timeout
    message = dict(jsonrpc='2.0', id=709, method=method, params=params or {})
    with socket.create_connection(('127.0.0.1', 9090), timeout=timeout) as stream:
        stream.sendall(json.dumps(message, allow_nan=False).encode() + b'\n')
        decoder = json.JSONDecoder()
        raw, received = b'', 0
        while received < 1024 * 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('KODI_RPC_TIMEOUT')
            stream.settimeout(remaining)
            chunk = stream.recv(min(65536, 1024 * 1024 - received))
            if not chunk:
                raise OSError('KODI_RPC_EOF')
            received += len(chunk)
            raw += chunk
            while raw.strip():
                try:
                    text = raw.lstrip().decode()
                    value, end = decoder.raw_decode(text)
                except (UnicodeError, json.JSONDecodeError):
                    break
                raw = text[end:].encode()
                if not isinstance(value, dict):
                    raise ValueError('KODI_RPC_INVALID')
                if value.get('id') != message['id']:
                    continue  # asynchronous notifications are not replies
                if 'error' in value:
                    raise StockRejected('KODI_RPC_REJECTED')
                if 'result' not in value:
                    raise ValueError('KODI_RPC_INVALID')
                return value['result']
    raise ValueError('KODI_RPC_LIMIT')


def stock_item(rpc, playerid):
    data = rpc('Player.GetItem', dict(playerid=playerid, properties=['file', 'uniqueid']))
    item = data.get('item') or {}
    path = item.get('file')
    if not isinstance(path, str) or not path.split('|', 1)[0] or len(path) > 65536:
        raise ValueError('KODI_FILE_UNAVAILABLE')
    ids = item.get('uniqueid') or {}
    request = ids.get('bobbi_request') if isinstance(ids, dict) else None
    if request is not None and (not isinstance(request, str) or not re.fullmatch('[0-9a-f]{32}', request)):
        raise ValueError('KODI_REQUEST_INVALID')
    # Drop transport headers before hashing. Never return URLs, names or credentials.
    return dict(playerid=playerid, request_id=request,
                file_sha256=hashlib.sha256(path.partition('|')[0].encode()).hexdigest())


def stock_track(value):
    """Avoid recording free text (stream names can include user paths)."""
    if not isinstance(value, dict):
        return {}
    result = {k: v for k, v in value.items() if k in (
        'index', 'width', 'height', 'channels', 'bitrate', 'samplerate', 'bitspersample')
        and type(v) is int and v >= 0}
    result.update({k: v for k, v in value.items() if k in (
        'isdefault', 'isimpaired', 'isoriginal', 'isforced', 'isstereo') and type(v) is bool})
    for key in ('codec', 'language', 'hdrtype'):
        if isinstance(value.get(key), str) and re.fullmatch(r'[a-zA-Z0-9._ +-]{0,32}', value[key]):
            result[key] = value[key]
    return result


def stock_video(rpc, properties=(), *, request=None, file_sha256=None):
    """Return a double-read observation, never an atomic instance or EOF receipt."""
    players = rpc('Player.GetActivePlayers')
    if players == []:
        return None
    if (not isinstance(players, list) or len(players) != 1 or not isinstance(players[0], dict)
            or players[0].get('type') != 'video' or type(players[0].get('playerid')) is not int
            or players[0].get('playertype', 'internal') != 'internal'
            or players[0]['playerid'] not in (0, 1, 2)):
        raise ValueError('EXPECTED_ONE_VIDEO')
    pid = players[0]['playerid']
    before = stock_item(rpc, pid)
    if ((request is not None and request != before['request_id'])
            or (file_sha256 is not None and file_sha256 != before['file_sha256'])):
        raise ValueError('PLAYBACK_CHANGED')
    fields = {}
    if properties:
        source = rpc('Player.GetProperties', dict(playerid=pid, properties=list(properties)))
        for key in properties:
            value = source.get(key)
            if key in ('currentvideostream', 'currentaudiostream', 'currentsubtitle'):
                fields[key] = stock_track(value)
            elif key in ('audiostreams', 'subtitles'):
                fields[key] = [stock_track(row) for row in value[:256]] if isinstance(value, list) else []
            elif key in ('time', 'totaltime') and isinstance(value, dict):
                fields[key] = {k: value[k] for k in ('hours', 'minutes', 'seconds', 'milliseconds')
                               if type(value.get(k)) is int}
            elif key in ('subtitleenabled', 'canseek') and type(value) is bool:
                fields[key] = value
            elif type(value) in (int, float) and math.isfinite(value):
                fields[key] = value
    if rpc('Player.GetActivePlayers') != players or stock_item(rpc, pid) != before:
        raise ValueError('PLAYBACK_CHANGED')
    return dict(before, properties=fields, evidence='stock_item_double_read')


def stock_same(first, second):
    return bool(first and second and all(first.get(k) == second.get(k)
                for k in ('playerid', 'request_id', 'file_sha256')))


def stock_trace(rpc, seconds, request=None, *, wait=time.sleep):
    """Observe changes; never derive a causal handoff from two sequential videos."""
    if type(seconds) is not int or not 1 <= seconds <= 60:
        raise ValueError('TRACE_DURATION')
    start, samples = time.monotonic(), []
    for _ in range(2 * seconds):
        if time.monotonic() - start >= seconds:
            break
        try:
            fields = ('time', 'totaltime', 'speed', 'percentage', 'currentaudiostream',
                      'currentsubtitle', 'subtitleenabled', 'canseek')
            if not samples:
                fields += ('audiostreams', 'subtitles')
            current = stock_video(rpc, fields)
            if not samples and request and (not current or current.get('request_id') != request):
                raise ValueError('PARENT_NOT_OBSERVED')
            row = dict(video=current, state='active' if current else 'idle')
        except (OSError, RuntimeError, ValueError) as error:
            row = dict(state='unavailable', error_type=type(error).__name__)
        elapsed = time.monotonic() - start
        samples.append(dict(row, seconds=round(elapsed, 3)))
        if elapsed >= seconds or (request and len(samples) == 1 and row['state'] == 'unavailable'):
            break
        wait(min(.5, seconds - elapsed))
    return dict(mode='stock_read_only', samples=samples, mutation_performed=False,
                causal_handoff_verified=False, atomic_instance_bound=False)
