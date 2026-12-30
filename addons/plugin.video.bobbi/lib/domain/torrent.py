from dataclasses import dataclass, field
from typing import Any, Dict, List


def catalog_identity(tmdb_id, mode, season, episode):
    """Picker metadata only. Providers still validate the account and exact file."""
    return dict(tmdb_id=str(tmdb_id), mode=mode, season=season, episode=episode)


def catalog_identity_matches(source, context):
    """Equal evidence for all catalogues, bound to this exact media request."""
    identity = getattr(source, 'catalogIdentity', None)
    if not isinstance(identity, dict) or not identity:
        return False
    requested = (context.get('ids') or {}).get('tmdb_id')
    if not requested or str(identity.get('tmdb_id')) != str(requested):
        return False
    if identity.get('mode') != context.get('mode'):
        return False
    if context.get('mode') == 'tv':
        tv = context.get('tv_data') or {}
        return all(tv.get(k) is not None and str(identity.get(k)) == str(tv[k])
                   for k in ('season', 'episode'))
    return context.get('mode') == 'movies'


@dataclass
class TorrentStream:
    # Identification
    title: str = ""
    # Explicit personal-index provenance, not inferred from a cloud filename.
    bobbiAnimeRelease: bool = False
    type: str = ""  # e.g., "torrent" or "debrid" or "direct"
    debridType: str = ""
    indexer: str = ""
    subindexer: str = ""
    addonKey: str = ""
    addonName: str = ""
    addonSourceName: str = ""
    addonInstanceLabel: str = ""
    guid: str = ""
    infoHash: str = ""

    # Stats
    size: int = 0  # in bytes
    seeders: int = 0
    peers: int = 0

    # Language info
    languages: List[str] = field(default_factory=list)
    fullLanguages: str = ""

    # Source info
    provider: str = ""
    publishDate: str = ""  # ISO format preferred

    # Quality and URLs
    quality: str = "N/A"
    url: str = ""
    streamSubtitles: List[Dict[str, Any]] = field(default_factory=list)

    # Flags
    isPack: bool = False
    isCached: bool = False
    addedToDebrid: bool = False

    # Codec & HDR
    codec: str = ""
    hdr: str = ""

    # Optional fields stay after the original positional fields for compatibility.
    stremioMetadata: Dict[str, Any] = field(default_factory=dict)
    localSubtitles: List[str] = field(default_factory=list)
    preparedResourceId: str = ""
    preparedVersionKey: str = ""
    preparedInfoHash: str = ""
    preparedSubtitle: Dict[str, Any] = field(default_factory=dict)
    # Set only after an independent catalogue's exact ID/episode gate.
    # Not a platform preference and not proof of playback or subtitle presence.
    catalogIdentity: Dict[str, Any] = field(default_factory=dict)
    # Converter-issued, exact-file-bound optional display facts; never authority.
    # Raw provider dictionaries are deliberately not accepted by its consumer.
    preparedMediaProfile: Any = None
    # Restriction only: unscoped range cards require catalogue-bearing exact
    # playback proof. Never a pack/file/readiness or provider identity claim.
    requiresCatalogEpisodeProof: bool = False
    # Account-scoped catalog failure; presentation/recommendation only.
    shareFailure: str = ''
    shareState: Dict[str, Any] = field(default_factory=dict)
    # Indexer-declared category joined to its own caps; negative search evidence only.
    jackettReleaseType: str = ''
    # Captured catalogue IDs and public labels. Neither is used to resolve a file.
    sourceLibraries: Dict[str, str] = field(default_factory=dict)
    sourceStations: Dict[str, str] = field(default_factory=dict)
    sourceReleaseNote: str = ''
    # Display only: a cloud-list match can be queued despite the legacy isCached flag.
    debridListState: str = field(default='', compare=False)
    # Exact download origin, set by the feed adapter. Never merge display labels into this.
    publicBtOrigin: str = field(default='', compare=False)


@dataclass
class OwnedFile(TorrentStream):
    indexed_params: dict = field(default_factory=dict)
    match: dict = field(default_factory=dict)
    reviewed: bool = True
    # Missing or ambiguous group evidence always leaves a manual choice.
    auto_group: str = ''
