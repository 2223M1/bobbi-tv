"""Release identity, picker choices and stable discovery merges. No UI or IPC."""
import base64
import hashlib
import json
import re
from urllib.parse import parse_qsl, urlsplit


_INVALID_LOCATOR = re.compile(r'[\x00-\x20\x7f\s]')


def _normalized_btih(value):
    """Representation equality only; never rewrite the source or its identity."""
    if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{40}', value):
        return value.lower()
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z2-7]{32}', value):
        return base64.b32decode(value.upper()).hex()
    return ''


def bt_evidence(source):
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


def is_raw_bt(source):
    return (getattr(source, 'type', '') in ('Torrent', 'Stremio')
            and not getattr(source, 'debridType', '') and not getattr(source, 'preparedResourceId', '')
            and not getattr(source, 'addedToDebrid', False) and not getattr(source, 'isCached', False))


def raw_bt_hash(source):
    """None excludes unsafe/non-raw rows. An empty hash permits only file evidence."""
    if not is_raw_bt(source):
        return None
    btih, invalid = bt_evidence(source)
    locator = getattr(source, 'url', '') or ''
    if invalid or (source.type == 'Stremio' and (not btih or (locator and not locator.startswith('magnet:?')))):
        return None
    return btih


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def source_identity(source):
    info_hash = getattr(source, 'infoHash', '')
    if isinstance(info_hash, str) and re.fullmatch('[0-9a-fA-F]{40}', info_hash):
        return 'bt:' + info_hash.lower()
    prepared = getattr(source, 'preparedResourceId', '')
    if isinstance(prepared, str) and prepared:
        return 'prepared:' + digest(prepared)
    url = getattr(source, 'url', '') or getattr(source, 'guid', '')
    if not isinstance(url, str) or not url:
        raise ValueError('片源缺少稳定身份，未启动未知资源')
    return 'transport:' + digest(url)


def playback_choices(source):
    """The explicit file and attachments that a replacement must preserve."""
    metadata = getattr(source, 'stremioMetadata', {}) or {}
    if not isinstance(metadata, dict):
        metadata = {}
    fields = dict(file_index=metadata.get('fileIdx'), file_path=metadata.get('filename'))
    # A swarm/file can be offered with different subtitle attachments or
    # playback hints. Preserve that choice before preprocessing and the
    # progressive pool coalesce it; rank_sources cannot recover a lost row.
    # Names, descriptions, display size and provider-specific extras are
    # not playback choices. A torrent also ignores metadata.url in favour
    # of its source locator; short-lived display copies must not split it.
    playback_metadata = {name: metadata[name] for name in (
        'ytId', 'externalUrl', 'videoHash', 'subtitles', 'sources', 'trackers',
        'fileMustInclude', 'nzbUrl', 'archiveUrls', 'servers',
        'behaviorHints', 'proxyHeaders', 'proxy_headers', 'headers',
        '_invalid_file_index') if metadata.get(name)}
    payload = dict(metadata=playback_metadata,
                   subtitles=getattr(source, 'streamSubtitles', []) or [],
                   local_subtitles=getattr(source, 'localSubtitles', []) or [],
                   prepared_subtitle=getattr(source, 'preparedSubtitle', {}) or {})
    if any(payload.values()):
        fields['payload'] = payload
    return fields


def candidate_key(source, media_json="{}"):
    """Stable picker choice within one media scope. No playback authority."""
    # Without a verified BT/cloud exact-file mapping these stay separate.
    # Identical URLs or paths never establish cross-transport equivalence.
    info_hash = getattr(source, 'infoHash', '')
    release = ('bt:' + base64.b32decode(info_hash.upper()).hex()
               if isinstance(info_hash, str) and re.fullmatch('[a-zA-Z2-7]{32}', info_hash)
               else source_identity(source))
    if (release.startswith('transport:') and getattr(source, 'indexer', '') == 'Jackett'
            and getattr(source, 'type', '') == 'Torrent'):
        # Jackett's encrypted download URL rotates between queries. Its
        # site-scoped RSS permalink remains the same release; titles do not.
        guid, provider = getattr(source, 'guid', ''), getattr(source, 'provider', '')
        try:
            locator = (urlsplit(guid) if isinstance(guid, str) and len(guid) <= 8192
                       and not any(ord(char) <= 32 or ord(char) == 127 for char in guid) else None)
            if (isinstance(provider, str) and provider and locator
                    and locator.scheme in ('http', 'https') and locator.hostname
                    and not locator.username and not locator.password
                    and (locator.path not in ('', '/') or locator.query)):
                release = 'indexer-guid:' + digest(provider + '\0' + guid)
        except ValueError:
            pass  # Unknown identity retains its original transport card.
    identity = dict(media=media_json, release=release,
                    transport=(getattr(source, 'preparedResourceId', '') or
                               getattr(source, 'debridType', '') or 'unprepared'),
                    **playback_choices(source))
    return digest(json.dumps(identity, sort_keys=True, separators=(',', ':'), ensure_ascii=False))


def discovery_keys(source, media_json="{}", *, retain_titles=False):
    """A playback choice can have multiple, mutually inconsistent claims.

    A stale key must never capture a different locator when the winning title
    changes. Keep claims separate within the same bounded candidate budget.
    """
    choice = candidate_key(source, media_json)
    if not is_raw_bt(source) or not getattr(source, 'infoHash', ''):
        return choice, choice
    key = choice
    if not raw_bt_hash(source):
        # Isolate conflicting locators without losing stricter proof requirements.
        key = digest(choice + '\0invalid\0' + str(getattr(source, 'url', '')))
    if retain_titles:
        key = digest(key + '\0' + str(getattr(source, 'title', '')))
    return choice, key


def merge_candidate(retained, incoming):
    """Keep the first locator and the strictest evidence required for this choice."""
    from .library_labels import merge_stations
    changed = merge_stations(retained, incoming)
    if (getattr(incoming, 'requiresCatalogEpisodeProof', False)
            and getattr(retained, 'requiresCatalogEpisodeProof', False) is not True):
        retained.requiresCatalogEpisodeProof = True
        changed = True
    return changed


def distinct_candidates(rows, *, retain_titles=False):
    """Merge into the first row in the caller-owned batch. Keep unknowns separate."""
    result, seen, groups = [], {}, {}
    for row in rows:
        try:
            choice, key = discovery_keys(row, retain_titles=retain_titles)
        except (ValueError, TypeError, AttributeError):
            result.append(row)
            continue
        if key in seen:
            merge_candidate(seen[key], row)
        else:
            seen[key] = row
            result.append(row)
            if key != choice:
                groups.setdefault(choice, []).append(row)
    for group in groups.values():
        if any(getattr(row, 'requiresCatalogEpisodeProof', False) for row in group):
            for row in group:
                row.requiresCatalogEpisodeProof = True
    return result
