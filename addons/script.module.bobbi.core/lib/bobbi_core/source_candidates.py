"""Release identity, picker choices and stable discovery merges. No UI or IPC."""
import base64
import hashlib
import json
import re
from urllib.parse import urlsplit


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


def merge_candidate(retained, incoming):
    """Keep the first locator and the strictest evidence required for this choice."""
    from .library_labels import merge_stations
    changed = merge_stations(retained, incoming)
    if (getattr(incoming, 'requiresCatalogEpisodeProof', False)
            and getattr(retained, 'requiresCatalogEpisodeProof', False) is not True):
        retained.requiresCatalogEpisodeProof = True
        changed = True
    return changed


def distinct_candidates(rows):
    """Merge into the first row in the caller-owned batch. Keep unknowns separate."""
    result, seen = [], {}
    for row in rows:
        try:
            key = candidate_key(row)
        except (ValueError, TypeError, AttributeError):
            result.append(row)
            continue
        if key in seen:
            merge_candidate(seen[key], row)
        else:
            seen[key] = row
            result.append(row)
    return result
