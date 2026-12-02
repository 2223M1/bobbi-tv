import copy
from typing import Any, Dict, List, Optional

from lib.api.debrid.premiumize import Premiumize
from lib.clients.debrid.common import linked_files
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    DebridType,
    IndexerType,
    debrid_dialog_update,
    info_hash_to_magnet,
)
from lib.utils.kodi.utils import get_setting, kodilog, notification


class PremiumizeHelper:
    def __init__(self):
        token = str(get_setting("premiumize_token") or "")
        self.client = Premiumize(token=token)

    def check_cached(
        self,
        results: List[TorrentStream],
        cached_results: List[TorrentStream],
        uncached_results: List[TorrentStream],
        total: int,
        dialog: Any,
        lock: Any,
    ) -> None:
        """Checks if torrents are cached in Premiumize."""
        hashes = [res.infoHash for res in results]
        torrents_info = self.client.get_torrent_instant_availability(hashes)
        cached_response = torrents_info.get("response", [])

        for index, res in enumerate(copy.deepcopy(results)):
            debrid_dialog_update("PM", total, dialog, lock)
            res.type = IndexerType.DEBRID
            res.debridType = DebridType.PM

            if index < len(cached_response) and cached_response[index] is True:
                res.isCached = True
                cached_results.append(res)
            else:
                res.isCached = False
                uncached_results.append(res)

    def get_link(self, info_hash, data):
        return self.get_pack_info(info_hash).choose(data)

    def get_pack_info(self, info_hash):
        response = self.client.create_download_link(info_hash_to_magnet(info_hash)) or {}
        if response.get("status") == "error":
            error = str(response.get("message") or "").lower()
            message = ("Premiumize: Account does not have an active premium subscription" if "not premium" in error
                       else "Premiumize: Not logged in. Please authorize the addon." if "not logged in" in error
                       else "Premiumize: File unavailable.")
            notification(message, "Premiumize Error")
            return linked_files([])
        return linked_files(response.get("content"), "link", "stream_link")
