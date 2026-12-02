from datetime import datetime
from typing import Any, Dict, List, Optional

from lib.api.debrid.easydebrid import EasyDebrid
from lib.clients.debrid.common import linked_files
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    DebridType,
    IndexerType,
    debrid_dialog_update,
    get_public_ip,
    info_hash_to_magnet,
)
from lib.utils.kodi.utils import dialog_text, get_setting, notification, translation


class EasyDebridHelper:
    def __init__(self):
        self.client = EasyDebrid(token=get_setting("easydebrid_token"), user_ip=get_public_ip())

    def check_cached(
        self,
        results: List[TorrentStream],
        cached_results: List[TorrentStream],
        uncached_results: List[TorrentStream],
        total: int,
        dialog: Any,
        lock: Any,
    ) -> None:
        # Filter results that have an infoHash
        filtered_results = [res for res in results if res.infoHash]

        cached_response = []
        if filtered_results:
            magnets = [info_hash_to_magnet(res.infoHash) for res in filtered_results]
            torrents_info = self.client.get_torrent_instant_availability(magnets)
            cached_response = torrents_info.get("cached", [])

        for res in results:
            debrid_dialog_update("ED", total, dialog, lock)
            res.type = IndexerType.DEBRID
            res.debridType = DebridType.ED

            if res in filtered_results:
                # Get index in filtered results for matching cached response
                index = filtered_results.index(res)
                is_cached = cached_response[index] if index < len(cached_response) else False
                res.isCached = bool(is_cached)
                if res.isCached:
                    cached_results.append(res)
                else:
                    uncached_results.append(res)
            else:
                res.isCached = False
                uncached_results.append(res)

    def get_link(self, info_hash, data):
        return self.get_pack_info(info_hash).choose(data)

    def get_pack_info(self, info_hash):
        response = self.client.create_download_link(info_hash_to_magnet(info_hash)) or {}
        return linked_files(response.get("files"), "url")

    def get_info(self):
        user = self.client.get_user_info()
        expiration_timestamp = user["paid_until"]

        expires = datetime.fromtimestamp(expiration_timestamp)
        days_remaining = (expires - datetime.today()).days

        body = [
            f"[B]Expires:[/B] {expires}",
            f"[B]Days Remaining:[/B] {days_remaining}",
        ]
        dialog_text(translation(90657), "\n".join(body))
