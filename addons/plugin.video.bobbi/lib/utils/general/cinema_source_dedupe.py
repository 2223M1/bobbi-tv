"""Prefer an existing 115 copy of the SAME release; never merge by film/quality.

Pure candidate projection: no network, cloud tasks, file deletion or playback.
Uncertain equivalence stays separate. A cloud error must not silently start BT.
"""
import base64
import json
import re
import unicodedata
from urllib.parse import parse_qsl, urlsplit

from bobbi_core.source_candidates import playback_choices
from lib.utils.parsers.resolution import resolution_class


_INVALID_LOCATOR = re.compile(r'[\x00-\x20\x7f\s]')


def _positive_bytes(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,16}', value):
        return int(value)
    return 0  # Never treat rounded GB labels/floats as exact bytes.


def _normalized_btih(value):
    """Representation equality only; never rewrite the source or its identity."""
    if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{40}', value):
        return value.lower()
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z2-7]{32}', value):
        return base64.b32decode(value.upper()).hex()
    return ''


def _bt_evidence(source):
    value = getattr(source, 'infoHash', '')
    normalized = _normalized_btih(value)
    if value not in ('', None) and not normalized:
        return '', True
    locator = getattr(source, 'url', '')
    if locator is None:
        locator = ''
    if not isinstance(locator, str):
        return '', True
    # URL parsers may strip leading C0 controls/spaces, or embedded CR/LF/TAB.
    # Reject these before scheme dispatch so a disguised conflicting magnet
    # cannot enter the less-specific name/byte equality path.
    if len(locator) > 16384 or _INVALID_LOCATOR.search(locator):
        return '', True
    if not locator.lower().startswith('magnet:'):
        return normalized, False
    # A contradictory/malformed magnet may not be hidden even by the separate
    # exact-name/bytes fallback. Bound parsing and require every BTIH to agree.
    try:
        parts = urlsplit(locator)
        if parts.netloc or parts.path or parts.fragment:
            return '', True
        fields = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=64)
        hashes = [_normalized_btih(item[9:]) for key, item in fields
                  if key.lower() == 'xt' and item.lower().startswith('urn:btih:')]
    except ValueError:
        return '', True
    if not normalized or not hashes or any(item != normalized for item in hashes):
        return '', True
    return normalized, False


def _raw_bt_hash(source):
    """None excludes unsafe/non-raw rows. An empty hash permits only file evidence."""
    kind = getattr(source, 'type', '')
    if (kind not in ('Torrent', 'Stremio') or getattr(source, 'debridType', '')
            or getattr(source, 'addedToDebrid', False) or getattr(source, 'isCached', False)):
        return None
    btih, invalid = _bt_evidence(source)
    locator = getattr(source, 'url', '') or ''
    if invalid or (kind == 'Stremio' and (not btih or (locator and not locator.startswith('magnet:?')))):
        return None
    return btih


def _is_115_copy(source, context):
    if getattr(source, 'shareFailure', ''):
        return False
    from lib.utils.general.cinema_source_rank import catalog_identity_matches
    if (getattr(source, 'type', '') != 'Direct' or not catalog_identity_matches(source, context)
            or not _positive_bytes(getattr(source, 'size', 0))):
        return False
    guid = str(getattr(source, 'guid', '') or '')
    locator = str(getattr(source, 'url', '') or '')
    site = getattr(source, 'indexer', '')
    return bool(
        (site == '115 · CD2' and guid.startswith('bobi:')
         and locator.startswith('/storage/videos/Clouddrive/CloudDrive/115open/'))
        or (site in ('115 资源目录', '腾讯文档 · 115分享') and guid.startswith('qqdocs:')
            and locator.startswith('am6bqqdocs://'))
        or (site in ('自选源库 · 115', '自选源库 · 115分享') and guid.startswith('sharelib:')
            and locator.startswith('am6bsharelib://')
            and getattr(source, 'verifiedShareFile', False) is True))


def _release_name(value):
    """Conservative full-name equality, not fuzzy title/edition matching."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return ''
    value = unicodedata.normalize('NFC', value).strip()
    if any(c in value for c in ('\n', '\r', '\x00', '/', '\\', '…', '...')):
        return ''  # Paths, multi-title descriptions and truncated names are not evidence.
    # Case/separator differences and the optional container suffix are the
    # only normalization. Retain PROPER, REPACK, editions, audio/sub tags, group
    # and every season/episode token. Do not strip brackets and their contents.
    value = re.sub(r'\.(?:mkv|mp4|m4v|avi|ts|m2ts)$', '', value, flags=re.I)
    if not resolution_class(value):
        return ''
    if not re.search(r'hevc|[hx][. _-]?26[45]|avc|web[. _-]?(?:dl|rip)|blu[. _-]?ray|bdremux|remux|bdrip', value, re.I):
        return ''
    return re.sub(r'[.\s_]+', ' ', value.casefold()).strip()


def _file_key(source):
    if getattr(source, 'isPack', False) or getattr(source, 'requiresCatalogEpisodeProof', False):
        return None  # A pack's total byte count does not identify its target file.
    size = _positive_bytes(getattr(source, 'size', 0))
    name = _release_name(getattr(source, 'title', ''))
    suffix = re.search(r'\.(mkv|mp4|m4v|avi|ts|m2ts)$', str(getattr(source, 'title', '')).strip(), re.I)
    return (name, size, suffix[1].lower() if suffix else '') if name and size else None


def _cloud_evidence(sources, context):
    hashes, files = set(), set()
    for source in sources:
        if not _is_115_copy(source, context or {}):
            continue
        original = str(getattr(source, 'preparedInfoHash', '') or '').lower()
        version = str(getattr(source, 'preparedVersionKey', '') or '')
        if (getattr(source, 'preparedResourceId', '')
                and re.fullmatch(r'[0-9a-f]{40}', original)
                and re.fullmatch(r'[0-9a-f]{64}', version)):
            hashes.add(original)
        key = _file_key(source)
        if key:
            files.add(key)
            # A BT display title often omits the container suffix. Two explicit
            # DIFFERENT container types, however, are not the same-file proof.
            files.add((key[0], key[1], ''))
    return hashes, files


def _release_key(source, btih, choices):
    # Unverified or malformed file hints never justify dropping a choice.
    index, path = choices['file_index'], choices['file_path']
    if (not btih or (index is not None and type(index) is not int)
            or (path is not None and not isinstance(path, str))):
        return None
    proof = bool(getattr(source, 'requiresCatalogEpisodeProof', False))
    metadata = getattr(source, 'stremioMetadata', {})
    if not metadata and 'payload' not in choices:
        return btih, '', proof
    try:
        # Preserve unknown provider metadata without serializing playback hints twice.
        payload = json.dumps(dict(choices.get('payload', {}), metadata=metadata),
                             ensure_ascii=False, sort_keys=True, allow_nan=False)
        if len(payload.encode('utf-8')) <= 16384:
            return btih, payload, proof
    except (TypeError, ValueError, RecursionError):
        pass
    return None


def project_releases(sources, context=None):
    """Project verified 115 copies and equivalent raw BT encodings in one pass.

    A matching swarm or release name and size cannot prove that a different
    transport carries the selected file, subtitle or playback hints.
    """
    sources = list(sources)
    hashes, files = _cloud_evidence(sources, context)
    result, seen = [], {}
    for source in sources:
        btih = _raw_bt_hash(source)
        if btih is None or not isinstance(getattr(source, 'stremioMetadata', {}), dict):
            result.append(source)
            continue
        choices = playback_choices(source)
        if (choices['file_index'] is None and choices['file_path'] is None and 'payload' not in choices
                and (btih in hashes or (files and _file_key(source) in files))):
            continue
        key = _release_key(source, btih, choices)
        if key is not None:
            if key in seen:
                from bobbi_core.library_labels import merge_stations
                merge_stations(seen[key], source)
                continue
            seen[key] = source
        result.append(source)
    return result
