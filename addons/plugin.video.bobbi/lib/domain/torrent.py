from dataclasses import dataclass, field
from typing import Any, Dict, List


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


@dataclass
class OwnedFile(TorrentStream):
    indexed_params: dict = field(default_factory=dict)
    match: dict = field(default_factory=dict)
