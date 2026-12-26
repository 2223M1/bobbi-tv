"""Local file and selection identities shared by public Kodi playback paths."""
import json
import re
from types import SimpleNamespace

from .source_candidates import digest, source_identity


class SelectionChanged(RuntimeError):
    """This playback request no longer owns the selected file."""


def data_identity(data):
    if '_debrid_cloud_row' in data:
        row = data['_debrid_cloud_row']
        proof = row.get('proof') if isinstance(row, dict) else None
        if not isinstance(proof, str) or not re.fullmatch('[0-9a-f]{64}', proof):
            raise ValueError('CLOUD_SELECTION_INVALID')
        # Same reservation before and after renewing the selected file URL.
        return 'transport:' + digest('cloud-history:' + proof)
    if data.get('_pan_file') is True:
        locator = data.get('_pan_locator')
        if type(locator) is not str or not re.fullmatch(r'bobbipan://(?:115|quark|uc|baidu|aliyun|123|189|139|guangya|xunlei|plex|jellyfin|emby)/[0-9a-f]{64}', locator):
            raise ValueError('PAN_SELECTION_INVALID')
        return 'transport:' + digest(locator)
    return source_identity(SimpleNamespace(infoHash=data.get('info_hash', ''),
        preparedResourceId=data.get('prepared_resource_id', ''), url=data.get('url', '')))


def torrent_file_identity(info_hash, file_id, path, size):
    if (not isinstance(info_hash, str) or not re.fullmatch('[0-9a-fA-F]{40}', info_hash)
            or type(file_id) is not int or file_id < 1 or not isinstance(path, str) or not path
            or type(size) is not int or size <= 0):
        raise ValueError('Verified torrent metadata identity required')
    exact = json.dumps(dict(id=file_id, path=path, bytes=size), sort_keys=True, separators=(',', ':'))
    return 'bt:' + info_hash.lower() + '|' + digest(exact)
