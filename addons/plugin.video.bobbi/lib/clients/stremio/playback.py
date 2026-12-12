"""Bind Stremio's stream contract to Kodi capabilities and the selected playback client."""
from typing import Any, Dict, Optional

from lib.domain.stremio import (
    candidate_from_payload, canonicalize_stremio_playback_payload, classify,
    strip_stremio_file_index, valid_http_url,
)


def current_stremio_playback_capabilities() -> Dict[str, Any]:
    """Build Stremio playback capabilities from the current Kodi configuration."""
    from lib.utils.kodi.utils import is_youtube_addon_enabled
    return {"youtube_available": is_youtube_addon_enabled()}


def resolve_stremio_playback_url(data: Dict[str, Any], *, playback_client=None) -> Optional[Dict[str, Any]]:
    """Reject malformed or indexed non-torrent sources before legacy resolution."""
    canonical_data = canonicalize_stremio_playback_payload(data)
    if (
        canonical_data.get("file_idx") is None
        and canonical_data.get("fileIdx") is None
        and canonical_data.get("_invalid_stremio_metadata") is not True
    ):
        from lib.utils.player.utils import resolve_playback_url

        return resolve_playback_url(data, playback_client=playback_client)

    decision = classify(
        candidate_from_payload(canonical_data),
        current_stremio_playback_capabilities(),
    )
    if decision.source_class != "torrent_hash":
        return None

    from lib.utils.player.utils import resolve_playback_url

    resolved = resolve_playback_url(canonical_data, playback_client=playback_client)
    if (
        resolved
        and canonical_data.get("_stremio_debrid_intent")
        and valid_http_url(resolved.get("url", ""))
    ):
        # Once a debrid torrent becomes a direct URL the file index is
        # meaningless. Strip it so cached playback payloads are not rejected
        # as indexed non-torrent sources on replay.
        return strip_stremio_file_index(resolved)
    return resolved
