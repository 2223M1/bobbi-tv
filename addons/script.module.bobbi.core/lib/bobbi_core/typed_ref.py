"""Registered paths have one identity and three distinct kinds of evidence.

A path identifies a location within one registered root. File observations
detect replacement, never grant playback or prove unchanged content.
"""
import hashlib
import json
import re
from dataclasses import dataclass

KINDS = ('mounted_path', 'local_path', 'network_path')
_COMMON = {'reference_kind', 'schema', 'id', 'source_id', 'namespace', 'relative', 'name', 'parent', 'size'}
_FIELDS = {
    'mounted_path': _COMMON | {'mount_generation', 'signature'},
    'local_path': _COMMON | {'source_generation', 'signature', 'root_signature'},
    'network_path': _COMMON | {'source_generation', 'modified'},
}
_ROOT_FIELDS = {'device', 'inode'}
_STAT_FIELDS = _ROOT_FIELDS | {'mtime_ns', 'ctime_ns'}


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(',', ':')).encode('ascii')).hexdigest()


def hexid(value, length=64):
    return type(value) is str and re.fullmatch('[0-9a-f]{%d}' % length, value) is not None


@dataclass(frozen=True, slots=True)
class LibraryFile:
    """One checked directory entry. The saved key cannot open a file."""
    key: str

    @classmethod
    def for_playback(cls, data):
        account = data.get('_account') or {}
        item = data.get('_owned_source') or {}
        if (not isinstance(account, dict) or account.get('kind') != 'library_source'
                or not isinstance(item, dict) or item.get('provider') not in ('strm', 'vfs')
                or item.get('source_id') != account.get('source_id')
                or item.get('source_generation') != account.get('generation')
                or not hexid(account.get('source_id'), 32) or not hexid(account.get('generation'))
                or not hexid(item.get('content_fingerprint'))):
            return None
        return cls(digest(account['source_id'], account['generation'],
                          item['provider'], item['content_fingerprint']))

    def position(self, saved):
        if not isinstance(saved, dict):
            return 0
        position, duration = saved.get('current_time'), saved.get('total_time')
        if (saved.get('completed') is False and type(position) in (int, float)
                and type(duration) in (int, float) and 0 < position < duration < 864000):
            return position
        return 0


def relative(value, empty=False):
    if (type(value) is not str or len(value) > 4096 or not value and not empty or
            any(ord(c) < 32 or ord(c) == 127 for c in value) or any(c in value for c in ('\\', ':', '|')) or
            value and any(part in ('', '.', '..') for part in value.split('/'))):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    return value


def action_prefix(kind):
    try:
        return {'mounted_path': 'catalog_mount_', 'local_path': 'catalog_local_',
                'network_path': 'catalog_network_'}[kind]
    except (KeyError, TypeError):
        raise ValueError('CATALOG_SCOPE_INVALID') from None


def request_scope(expected):
    value = dict(source_id=expected['source_id'], namespace=expected['namespace'])
    if expected['reference_kind'] == 'network_path':
        value['generation'] = expected['generation']
    return value


def network_metadata(size, modified):
    # Last-Modified is optional on WebDAV. The reference still binds the source,
    # full relative filename and size, never a proof of unchanged content.
    if type(size) is not int or not 0 < size <= 512 * 1024**3:
        raise ValueError('CATALOG_NETWORK_METADATA_REQUIRED')
    if modified in (None, ''):
        return dict(size=size, modified='')
    if type(modified) is not str or not re.fullmatch(
            r'\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?)?', modified):
        raise ValueError('CATALOG_NETWORK_METADATA_REQUIRED')
    try:
        from datetime import datetime
        datetime.fromisoformat(modified.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('CATALOG_NETWORK_METADATA_REQUIRED') from None
    return dict(size=size, modified=modified)


def _stat_fields(value, fields):
    if type(value) is not dict or set(value) != fields or any(type(v) is not int or v < 0 for v in value.values()):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    return dict(value)


def _identity(kind, source_id, namespace, path):
    return dict(id=digest(kind, 1, source_id, namespace, path),
                name=path.rsplit('/', 1)[-1], parent=path.rpartition('/')[0])


def _evidence(ref, kind):
    generation = 'mount_generation' if kind == 'mounted_path' else 'source_generation'
    if not hexid(ref[generation]):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    if kind == 'network_path':
        network_metadata(ref['size'], ref['modified'])
    else:
        if type(ref['size']) is not int or not 0 < ref['size'] <= 512 * 1024**3:
            raise ValueError('CATALOG_REFERENCE_INVALID')
        ref['signature'] = _stat_fields(ref['signature'], _STAT_FIELDS)
        if kind == 'local_path':
            ref['root_signature'] = _stat_fields(ref['root_signature'], _ROOT_FIELDS)
    return ref


def validate(reference, *, kind=None):
    if type(reference) is not dict or reference.get('reference_kind') not in KINDS:
        raise ValueError('CATALOG_REFERENCE_INVALID')
    actual = reference['reference_kind']
    if ((kind is not None and kind != actual) or set(reference) != _FIELDS[actual]
            or type(reference['schema']) is not int or reference['schema'] != 1
            or not hexid(reference['source_id'], 32) or not hexid(reference['namespace'])):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    identity = _identity(actual, reference['source_id'], reference['namespace'], relative(reference['relative']))
    if any(reference[k] != v for k, v in identity.items()):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    return _evidence(dict(reference), actual)


def observed(authority, path, stat):
    kind, source, namespace = scope_key(authority)
    path = relative(path)
    ref = dict(reference_kind=kind, schema=1, source_id=source, namespace=namespace, relative=path,
               **_identity(kind, source, namespace, path))
    if kind == 'network_path':
        ref.update(size=stat.get('size'), modified=stat.get('modified'))
    else:
        ref.update(size=stat.st_size, signature=dict(device=stat.st_dev, inode=stat.st_ino,
                   mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns))
        if kind == 'local_path':
            ref['root_signature'] = authority.get('root_signature')
    ref['mount_generation' if kind == 'mounted_path' else 'source_generation'] = authority['generation']
    return _evidence(ref, kind)


def same_observation(saved, current):
    return validate(saved) == validate(current)


def scope_key(expected):
    fields = {'reference_kind', 'source_id', 'namespace', 'generation'}
    if type(expected) is dict and expected.get('reference_kind') == 'local_path' and 'root_signature' in expected:
        _stat_fields(expected['root_signature'], _ROOT_FIELDS)
        fields.add('root_signature')
    if (type(expected) is not dict or
            set(expected) != fields or
            expected.get('reference_kind') not in KINDS or
            not hexid(expected.get('source_id'), 32) or not hexid(expected.get('namespace')) or
            expected.get('generation') != '' and not hexid(expected.get('generation'))):
        raise ValueError('CATALOG_SCOPE_INVALID')
    return expected['reference_kind'], expected['source_id'], expected['namespace']
