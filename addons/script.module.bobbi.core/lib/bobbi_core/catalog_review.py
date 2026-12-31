"""Bounded descriptive metadata only. No playback or same-release authority."""
import re
from copy import deepcopy
import json
from uuid import uuid4

from .filename_semantics import parse_filename

MAX_SELECTION = 1024  # The existing receipt ledger retains this many items.
STATES = ('unmatched', 'ambiguous', 'proposed', 'auto_matched', 'confirmed', 'ignored')


def description_origin(record):
    """A manual segment or supplement alone does not turn a match into an edit."""
    return 'filename' if record['reason'] == 'MANUAL_ANNOTATIONS' else record['provenance']


def text(value, maximum=240):
    if (type(value) is not str or not value.strip() or len(value) > maximum
            or re.search(r'[\x00-\x1f\x7f]', value) or '://' in value):
        raise ValueError('CATALOG_METADATA_INVALID')
    return value.strip()


def mapping(value):
    if type(value) is not dict or set(value) != {'kind', 'title', 'tmdb_id', 'season', 'episode', 'version'}:
        raise ValueError('CATALOG_MAPPING_INVALID')
    result = dict(value, title=text(value['title']))
    if value['kind'] not in ('custom', 'movie', 'tv'):
        raise ValueError('CATALOG_MAPPING_INVALID')
    if value['version'] is not None:
        result['version'] = text(value['version'], 80)
    if value['kind'] == 'custom':
        if any(value[k] is not None for k in ('tmdb_id', 'season', 'episode')):
            raise ValueError('CATALOG_MAPPING_INVALID')
    else:
        if type(value['tmdb_id']) is not int or not 0 < value['tmdb_id'] < 2**31:
            raise ValueError('CATALOG_MAPPING_INVALID')
        if value['kind'] == 'movie':
            if value['season'] is not None or value['episode'] is not None:
                raise ValueError('CATALOG_MAPPING_INVALID')
        elif (type(value['season']) is not int or not 0 <= value['season'] <= 1000
                or type(value['episode']) is not int or not 1 <= value['episode'] <= 100000):
            raise ValueError('CATALOG_MAPPING_INVALID')
    return result


def suggestion(name):
    """Keep conservative filename evidence, never turn an unknown into S01E01."""
    parsed = parse_filename(name)
    pairs = sorted(parsed.episode_pairs())
    years = sorted(set(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', name)))
    evidence = dict(origin='filename', season=None, episode=None,
                    year=int(years[0]) if len(years) == 1 else None)
    if len(pairs) == 1:
        evidence['season'], evidence['episode'] = pairs[0]
        return 'proposed', 'FILENAME_ONLY', [evidence]
    if len(pairs) > 1 or len(years) > 1 or parsed.markers:
        return 'ambiguous', 'IDENTITY_UNPROVEN', [evidence]
    return 'unmatched', 'NO_CATALOG_IDENTITY', [evidence]


def command(value):
    if (type(value) is not dict or set(value) != {'file_id', 'expected_revision', 'action', 'mapping'}
            or type(value['file_id']) is not str or not re.fullmatch('[0-9a-f]{64}', value['file_id'])
            or type(value['expected_revision']) is not int or value['expected_revision'] < 0
            or value['action'] not in ('confirm', 'confirm_match', 'unbind', 'ignore', 'undo',
                                       'supplement', 'detach_supplement', 'segments', 'restore_description')):
        raise ValueError('CATALOG_REVIEW_INVALID')
    result = dict(value)
    if value['action'] == 'confirm':
        result['mapping'] = mapping(value['mapping'])
    elif value['action'] == 'confirm_match':
        evidence = value['mapping']
        if (type(evidence) is not dict or set(evidence) != {'candidate_key'}
                or type(evidence['candidate_key']) is not str
                or not re.fullmatch('[0-9a-f]{64}', evidence['candidate_key'])):
            raise ValueError('CATALOG_REVIEW_INVALID')
        result['mapping'] = dict(evidence)
    elif value['action'] == 'supplement':
        from .catalog_supplements import descriptor
        result['mapping'] = descriptor(value['mapping'])
    elif value['action'] == 'segments':
        from .catalog_segments import descriptor
        result['mapping'] = descriptor(value['mapping'])
    elif value['action'] == 'restore_description':
        from .catalog_transfer import restore_descriptor
        result['mapping'] = restore_descriptor(value['mapping'])
    elif value['mapping'] is not None:
        raise ValueError('CATALOG_REVIEW_INVALID')
    return result


def plan(entries):
    """Copy one review round into stable-ID bounded wire batches, without metadata IO."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SELECTION:
        raise ValueError('CATALOG_BATCH_LIMIT')
    chunks, current, request_id = [], None, uuid4().hex
    for entry in entries:
        item = dict(name=entry['name'], command=command(entry['command']))
        if current is None:
            current = dict(request_id=request_id, entries=[])
        trial = current['entries'] + [item]
        envelope = dict(action='catalog_apply', params=dict(request_id=current['request_id'],
                        commands=[row['command'] for row in trial]))
        size = len(json.dumps(envelope, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
        if len(trial) > 5 or size > 8192:
            if not current['entries']:
                raise ValueError('CATALOG_BATCH_LIMIT')
            chunks.append(current)
            current = dict(request_id=request_id, entries=[])
            envelope['params'] = dict(request_id=current['request_id'], commands=[item['command']])
            if len(json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > 8192:
                raise ValueError('CATALOG_BATCH_LIMIT')
        current['entries'].append(deepcopy(item))
    if current:
        chunks.append(current)
    return deepcopy(chunks)


def reply(rows):
    """Keep a full selection's response under Kodi's wire limit, including on replay."""
    if len(rows) <= 200:
        return dict(items=rows)
    return dict(count=len(rows), saved=sum(row['status']=='applied' for row in rows))
