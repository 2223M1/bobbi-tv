"""Read-only workload admission: idle, or this exact playing source's next.

No Kodi imports or controls. Samples are collected on the preparation IO lane;
they never confer resource readiness or identify a torrent from its label.
"""
import base64
import hashlib
import json
import re
import socket
import time

from bobbi_core.ledger import encode
from bobbi_core.next_release import episode_id, window_target
from bobbi_core.source_intent import checked_body

STARTED = 'Window(10000).Property(bobbi_cinema_started)'
SELECTED = 'Window(10000).Property(bobbi_cinema_selection)'
OWNER = 'Window(10000).Property(bobbi_active_player_session)'
MESSAGES = (
    ('Player.GetActivePlayers', None),
    ('XBMC.GetInfoLabels', {'labels': [STARTED, SELECTED, OWNER]}),
    ('Player.GetItem', {'playerid': 1, 'properties': ['file']}),
    ('XBMC.GetInfoBooleans', {'booleans': ['Player.Caching', 'Player.Paused']}),
    ('Player.GetActivePlayers', None),
)


def _source_hash(value):
    """Compare equivalent BTIH encodings without changing provider identity."""
    if not isinstance(value, str):
        return None
    if re.fullmatch('[0-9a-fA-F]{40}', value):
        return value.lower()
    if re.fullmatch('[A-Za-z2-7]{32}', value):
        return base64.b32decode(value.upper()).hex()
    return None


def _matches_window(job):
    payload = job['payload']
    anchor = payload['anchor']
    target = window_target(anchor['media'], payload['selection'], payload.get('target_offset', 1))
    return bool(anchor['purpose'] == 'current' and target and episode_id(target) == job['media_id'])


def owner_allows(job, read, scope):
    """Ask the bound playback owner once, without sending a path or URL."""
    try:
        if not _matches_window(job):
            return False
        anchor = job['payload']['anchor']
        media, selected, source = checked_body(anchor)
        result = read(dict(operation='discovery_guard', account=dict(scope), request_id=anchor['request_id'],
            media_id=episode_id(media), version_key=job['version_key'], source_info_hash=source,
            selected_sha256=hashlib.sha256(encode(selected).encode()).hexdigest()))
        return isinstance(result, dict) and result.get('allowed') is True
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return False


def matches_current(row, guard):
    """Called only by the resident owner, after it observes the actual item."""
    from bobbi_core.preparation_client import playback_intent
    if (row['account'] != guard.get('account') or row['account'].get('authenticated') is not True
            or row.get('local_bt') or not guard.get('request_id')):
        return False
    intent = playback_intent(row['data'])
    if not intent:
        return False
    if 'resource_id' in intent:
        return (row.get('advance_request_id') == guard['request_id']
                and all(intent[k] == guard.get(k) for k in ('media_id', 'version_key', 'source_info_hash')))
    return (intent['request_id'] == guard['request_id'] == row['request_id']
            and episode_id(intent['media']) == guard.get('media_id')
            and intent['selected']['source_info_hash'] == guard.get('source_info_hash')
            and hashlib.sha256(encode(intent['selected']).encode()).hexdigest() == guard.get('selected_sha256'))


def admitted(job, replies):
    try:
        before, after = replies[1], replies[5]
        if before != after or not isinstance(before, list): return False
        if before == []: return True
        if len(before) != 1 or not isinstance(before[0], dict): return False
        player = before[0]
        if (set(player) - {'playerid', 'type', 'playertype'}
                or type(player.get('playerid')) is not int or player['playerid'] != 1
                or player.get('type') != 'video'
                or player.get('playertype', 'internal') != 'internal'): return False
        labels, file, flags = replies[2], replies[3]['item']['file'], replies[4]
        if flags.get('Player.Caching') is not False or flags.get('Player.Paused') is not False: return False
        proof = json.loads(labels[STARTED])
        request = proof['request_id']
        if (not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request)
                or labels[SELECTED] != request or labels[OWNER] != request): return False
        if (not isinstance(file, str) or not file
                or hashlib.sha256(file.split('|', 1)[0].encode()).hexdigest() != proof['url_sha256']): return False
        anchor = job['payload']['anchor']
        media, episode = anchor['media'], proof['tv_data']
        source_hash = _source_hash(proof['source_info_hash'])
        if (str(proof['ids']['tmdb_id']) != str(media['tmdb_id'])
                or type(episode['season']) is not int or type(episode['episode']) is not int
                or (episode['season'], episode['episode']) != (media['season'], media['episode'])
                or source_hash is None
                or source_hash != anchor['selected']['source_info_hash']): return False
        return _matches_window(job)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def may_discover(job, *, playing=None, rpc=None):
    """At most 1 s total; prefer in-process state over raw loopback TCP 9090."""
    deadline = time.monotonic() + 1.0
    if callable(playing):
        try:
            if playing() is False:
                return True
        except Exception:
            return False
        if not callable(rpc):
            return False
    if callable(rpc):
        try:
            replies = {}
            for index, (method, params) in enumerate(MESSAGES, 1):
                if time.monotonic() >= deadline:
                    return False
                replies[index] = rpc(method, params)
            return time.monotonic() <= deadline and admitted(job, replies)
        except Exception:
            return False
    try:
        with socket.create_connection(('127.0.0.1', 9090), timeout=0.3) as connection:
            for index, (method, params) in enumerate(MESSAGES, 1):
                left = deadline - time.monotonic()
                if left <= 0: return False
                connection.settimeout(min(0.3, left))
                message = dict(jsonrpc='2.0', id=index, method=method)
                if params is not None: message['params'] = params
                connection.sendall(json.dumps(message).encode() + b'\n')
            raw, replies, count = '', {}, 0
            decoder = json.JSONDecoder()
            import codecs
            utf8 = codecs.getincrementaldecoder('utf-8')()
            while time.monotonic() < deadline and len(replies) < len(MESSAGES):
                connection.settimeout(max(0.001, deadline - time.monotonic()))
                chunk = connection.recv(4096)
                if not chunk: return False
                count += len(chunk)
                if count > 16384: return False
                raw += utf8.decode(chunk)
                while raw.strip():
                    raw = raw.lstrip()
                    try: message, end = decoder.raw_decode(raw)
                    except ValueError: break
                    raw = raw[end:]
                    if not isinstance(message, dict): return False
                    identity = message.get('id')
                    if type(identity) is int and 1 <= identity <= len(MESSAGES):
                        if identity in replies: return False
                        replies[identity] = message.get('result')
            return len(replies) == len(MESSAGES) and time.monotonic() <= deadline and admitted(job, replies)
    except (OSError, UnicodeError, ValueError):
        return False
