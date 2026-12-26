"""Read-only Kodi stream facts for the exact personal file that started.

Counts describe the player's current catalogue, not every stream in a container.
No filename, provider badge or output mode is used to fill in missing values.
"""
from copy import deepcopy
from hashlib import sha256
import math
import re

FIELDS = frozenset(('audio_count', 'subtitle_count', 'audio', 'subtitle', 'subtitle_visible'))
OBSERVATION_FIELDS = frozenset(('schema', 'observation_key', 'recorded_at', 'expected',
                               'generation', 'session_id', 'facts'))


def _text(value, maximum):
    if value is None:
        return None
    if (type(value) is not str or not 0 < len(value) <= maximum
            or re.search(r'[\x00-\x1f\x7f]', value) or '://' in value
            or re.search(r'\\|^\s*/|(?:token|password|api[_-]?key|authorization)\s*[:=]', value, re.I)):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return value


def checked(value):
    if type(value) is not dict or set(value) not in (FIELDS, FIELDS | {'video'}):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    for key, limit in (('audio_count', 64), ('subtitle_count', 256)):
        if type(value[key]) is not int or not 0 <= value[key] <= limit:
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
    if type(value['subtitle_visible']) is not bool:
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    audio, subtitle = value['audio'], value['subtitle']
    if audio is not None:
        if type(audio) is not dict or set(audio) != {'codec', 'channels', 'language'} or not value['audio_count']:
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
        if audio['codec'] is not None and (type(audio['codec']) is not str or not
                re.fullmatch(r'[A-Za-z0-9_.()+-]{1,32}', audio['codec'])):
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
        if audio['channels'] is not None and (type(audio['channels']) is not int or not 1 <= audio['channels'] <= 64):
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
        _text(audio['language'], 32)
    if subtitle is not None:
        if (type(subtitle) is not dict or set(subtitle) != {'language', 'name', 'forced', 'impaired'}
                or not value['subtitle_count']):
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
        _text(subtitle['language'], 32)
        _text(subtitle['name'], 128)
        if any(subtitle[key] is not None and type(subtitle[key]) is not bool for key in ('forced', 'impaired')):
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
    if 'video' in value:
        video(value['video'])
    return deepcopy(value)


def video(value):
    """Strict optional saved shape; zero/missing raw dimensions stay unknown."""
    if type(value) is not dict or set(value) != {'codec', 'width', 'height'}:
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    if value['codec'] is not None and (type(value['codec']) is not str or not
            re.fullmatch(r'[A-Za-z0-9_.()+-]{1,32}', value['codec'])):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    if any(value[key] is not None and (type(value[key]) is not int or not 1 <= value[key] <= 65535)
           for key in ('width', 'height')):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return dict(value)


def _selected(properties, catalogue, active, limit, fields):
    rows, selected = properties[catalogue], properties[active]
    if type(rows) is not list or len(rows) > limit or selected is not None and type(selected) is not dict:
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    seen = {}
    for row in rows:
        index = row.get('index') if type(row) is dict else None
        if type(index) is not int or not 0 <= index < limit or index in seen:
            raise ValueError('PLAYBACK_START_FACTS_INVALID')
        seen[index] = row
    if not selected:
        return len(rows), None
    index = selected.get('index')
    if type(index) is not int or index not in seen:
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    row = seen[index]
    # Kodi reports both the selected track and the whole list in one RPC.
    # Conflicting fields can be a switch during that read.
    if any(key in row and key in selected and
           (type(row[key]) is not type(selected[key]) or row[key] != selected[key]) for key in fields):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return len(rows), {key: selected.get(key, row.get(key)) for key in fields}


def project(properties):
    """Whitelist one Player.GetProperties result. Video is independently optional."""
    try:
        audio_count, audio = _selected(properties, 'audiostreams', 'currentaudiostream', 64,
                                       ('codec', 'channels', 'language'))
        sub_count, sub = _selected(properties, 'subtitles', 'currentsubtitle', 256,
                                   ('language', 'name', 'isforced', 'isimpaired'))
        if audio:
            for key in ('codec', 'language'):
                if audio[key] == '':
                    audio[key] = None
            if type(audio['channels']) is int and audio['channels'] == 0:
                audio['channels'] = None
        if sub:
            sub = dict(language=None if sub['language'] == '' else sub['language'],
                       name=None if sub['name'] == '' else sub['name'],
                       forced=sub['isforced'], impaired=sub['isimpaired'])
        result = checked(dict(audio_count=audio_count, subtitle_count=sub_count, audio=audio,
                              subtitle=sub, subtitle_visible=properties['subtitleenabled']))
    except (ValueError, KeyError, TypeError):
        return None
    raw = properties.get('currentvideostream')
    if type(raw) is dict and type(raw.get('index')) is int and 0 <= raw['index'] < 256:
        values = {key: raw.get(key) for key in ('codec', 'width', 'height')}
        if values['codec'] == '':
            values['codec'] = None
        for key in ('width', 'height'):
            if type(values[key]) is int and values[key] == 0:
                values[key] = None
        try:
            result['video'] = video(values)
        except ValueError:
            pass
    return result


def timestamp(value):
    if type(value) not in (int, float) or not 0 <= value < 4102444800 or not math.isfinite(value):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return value


def identity(data, ref):
    """Bind the request to the selected cloud file, without saving a URL."""
    from .file_ref import locator
    account, request, url = data.get('_account'), data.get('request_id'), data.get('url')
    local = re.fullmatch(r'http://127\.0\.0\.1:([0-9]{1,5})/stream/[0-9a-f]{32}/video\.[a-z0-9]+', url) \
        if type(url) is str else None
    if (data.get('_pan_file') is not True or data.get('selection_policy') != 'exact'
            or type(account) is not dict or account.get('authenticated') is not True
            or account.get('provider') != ref['provider'] or account.get('account_id') != ref['account_id']
            or type(account.get('epoch')) is not int or account['epoch'] < 0
            or data.get('_pan_locator') != locator(ref)
            or type(data.get('size')) is not int or data['size'] != ref['size']
            or type(request) is not str or not re.fullmatch('[0-9a-f]{32}', request)
            or not local or not 0 < int(local[1]) <= 65535):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return dict(request_id=request, path_key=sha256(url.encode('ascii')).hexdigest())


def _archived_scope(value):
    """Validate the stored v1 shape only. It never authorizes new observations."""
    counters = {'epoch', 'selection_epoch', 'expected_sequence', 'user_intent', 'subtitle_intent', 'audio_intent'}
    if (type(value) is not dict or set(value) != counters | {'boot_id', 'request_id', 'file_sha256', 'native_instance'}
            or any(type(value[k]) is not int or not 0 <= value[k] < 2**53 for k in counters)
            or any(type(value[k]) is not str or not re.fullmatch('[0-9a-f]{32}', value[k])
                   for k in ('boot_id', 'request_id'))
            or type(value['file_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}', value['file_sha256'])
            or type(value['native_instance']) is not str or not re.fullmatch(
                r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value['native_instance'], re.I)):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')


def observation(value, file_ref, *, archived=False):
    from .catalog_query import opaque
    from .file_ref import validate
    from .server_ref import PROVIDERS
    ref = validate(file_ref)
    if (type(value) is not dict or set(value) != OBSERVATION_FIELDS
            or type(value['schema']) is not int or value['schema'] not in (1, 2)
            or value['observation_key'] != opaque(ref) or ref['provider'] in PROVIDERS
            or type(value['generation']) is not int or value['generation'] < 1
            or type(value['session_id']) is not str or not re.fullmatch('[0-9a-f]{32}', value['session_id'])):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    scope = value['expected']
    if archived and value['schema'] == 1:
        _archived_scope(scope)
    elif (value['schema'] != 2 or type(scope) is not dict or set(scope) != {'request_id', 'path_key'}
          or type(scope['request_id']) is not str or not re.fullmatch('[0-9a-f]{32}', scope['request_id'])
          or type(scope['path_key']) is not str or not re.fullmatch('[0-9a-f]{64}', scope['path_key'])):
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return dict(value, recorded_at=timestamp(value['recorded_at']), expected=dict(scope), facts=checked(value['facts']))


def public(value):
    if type(value) is not dict or set(value) != {'recorded_at', 'facts'}:
        raise ValueError('PLAYBACK_START_FACTS_INVALID')
    return dict(recorded_at=timestamp(value['recorded_at']), facts=checked(value['facts']))
