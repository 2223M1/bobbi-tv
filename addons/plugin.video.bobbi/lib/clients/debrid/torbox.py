import copy
import time
from typing import Any, Dict, List, Optional

from lib.api.debrid.torbox import Torbox
from lib.clients.debrid.common import ProviderFiles, get_file_name, http_file_link, valid_file_id
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    DebridType,
    IndexerType,
    debrid_dialog_update,
    get_public_ip,
    info_hash_to_magnet,
    supported_video_extensions,
)
from lib.utils.kodi.utils import (
    dialog_text,
    get_setting,
    kodilog,
    notification,
    translation,
)

EXTENSIONS = supported_video_extensions()


class TorboxException(Exception):
    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class TorboxHelper:
    def __init__(self):
        self.client = Torbox(token=get_setting("torbox_token"))

    def check_cached(
        self,
        results: List[TorrentStream],
        cached_results: List[TorrentStream],
        uncached_results: List[TorrentStream],
        total: int,
        dialog: Any,
        lock: Any,
    ) -> None:
        hashes = [res.infoHash for res in results if res.infoHash]
        cached_response = set()

        if hashes:
            kodilog(
                f"TorboxHelper.check_cached: checking {len(hashes)} hashes against TorBox cache"
            )
            response = self.client.get_torrent_instant_availability(hashes)
            raw_data = response.get("data", [])
            for item in raw_data:
                if isinstance(item, dict):
                    if item.get("hash"):
                        cached_response.add(item.get("hash"))
                else:
                    cached_response.add(item)

        missing_hashes = len(results) - len(hashes)
        if missing_hashes:
            kodilog(
                f"TorboxHelper.check_cached: skipping {missing_hashes} results without info_hash"
            )

        for res in copy.deepcopy(results):
            debrid_dialog_update("TB", total, dialog, lock)
            res.type = IndexerType.DEBRID
            res.debridType = DebridType.TB

            with lock:
                if res.infoHash in cached_response:
                    res.isCached = True
                    cached_results.append(res)
                else:
                    res.isCached = False
                    uncached_results.append(res)

    def add_torbox_torrent(self, info_hash):
        kodilog(
            f"TorboxHelper.add_torbox_torrent: checking existing torrent for hash={str(info_hash).lower()[:12]!r}"
        )
        torrent_info = self.client.get_available_torrent(info_hash)
        if (
            torrent_info
            and torrent_info.get("download_finished")
            and torrent_info.get("download_present")
        ):
            return torrent_info

        magnet = info_hash_to_magnet(info_hash)
        kodilog("TorboxHelper.add_torbox_torrent: calling TorBox magnet upload API")
        response = self.client.add_magnet_link(magnet)

        if not response.get("success"):
            raise TorboxException(f"Failed to add magnet link to Torbox: {response}")

        if "Found Cached" in response.get("detail", ""):
            return self.client.get_available_torrent(info_hash)

        kodilog(
            f"TorboxHelper: Magnet added successfully, waiting for download. Detail: {response.get('detail', 'N/A')}"
        )
        return response

    def add_torrent_file(self, torrent_data: bytes, torrent_name: str = "torrent.torrent"):
        kodilog(
            "TorboxHelper.add_torrent_file: calling TorBox torrent file upload API with torrent_name={!r}, size={} bytes".format(
                torrent_name,
                len(torrent_data or b""),
            )
        )
        response = self.client.add_torrent_file(torrent_data, torrent_name=torrent_name)

        if not response.get("success"):
            raise TorboxException(f"Failed to add torrent file to Torbox: {response}")

        data = response.get("data", {}) or {}
        torrent_hash = data.get("hash", "")
        if torrent_hash:
            torrent_info = self.client.get_available_torrent(torrent_hash)
            if torrent_info:
                return torrent_info
        return data

    def get_cloud_downloads(self) -> List[Dict[str, Any]]:
        response = self.client.get_user_torrent_list()
        torrents = response.get("data", {}) or []
        downloads = []
        skipped_not_dict = 0
        skipped_not_present = 0
        skipped_no_playable = 0

        for torrent in torrents:
            if not isinstance(torrent, dict):
                skipped_not_dict += 1
                continue

            if not torrent.get("download_present"):
                skipped_not_present += 1
                continue

            files = torrent.get("files", []) or []
            video_files = [
                item
                for item in files
                if isinstance(item, dict) and str(self._path(item)).lower().endswith(tuple(EXTENSIONS))
            ]
            if not video_files:
                skipped_no_playable += 1
                continue

            for file_item in video_files:
                if valid_file_id(file_item.get("id")) and valid_file_id(torrent.get("id")):
                    downloads.append({
                        "name": self._path(file_item), "torrent_id": torrent["id"],
                        "file_id": file_item["id"], "info_hash": torrent.get("hash", ""),
                        "created_at": torrent.get("created_at", ""), "updated_at": torrent.get("updated_at", ""),
                    })

        kodilog(
            f"Torbox cloud listing: total={len(torrents)}, playable={len(downloads)}, skipped_not_dict={skipped_not_dict}, skipped_not_present={skipped_not_present}, skipped_no_playable={skipped_no_playable}"
        )

        return downloads

    @staticmethod
    def _path(item):
        return item.get("path") or item.get("name") or get_file_name(item)

    def _open_file(self, torrent_id, file_id):
        if valid_file_id(torrent_id) and valid_file_id(file_id):
            result = self.client.create_download_link(torrent_id, file_id, get_public_ip()) or {}
            return result.get("data")

    def get_link(self, info_hash, data):
        if "torrent_id" in data or "file_id" in data:
            return self._resolve_ids(data, data)
        return self.get_pack_info(info_hash).choose(data)

    def _resolve_ids(self, data, ids):
        url = self._open_file(ids.get("torrent_id"), ids.get("file_id"))
        if http_file_link(url):
            data["url"] = url
            return data

    def get_pack_link(self, data):
        return self._resolve_ids(data, data.get("pack_info") or {})

    def get_pack_info(self, info_hash):
        torrent_info = self.add_torbox_torrent(info_hash)
        for _ in range(3):
            if not torrent_info or torrent_info.get("files") or not info_hash:
                break
            time.sleep(1)
            torrent_info = self.client.get_available_torrent(info_hash) or torrent_info
        torrent_info = torrent_info or {}
        torrent_id = torrent_info.get("id")
        files, seen = [], set()
        for row in torrent_info.get("files") or []:
            if not isinstance(row, dict):
                continue
            fid, path = row.get("id"), self._path(row)
            if not valid_file_id(fid) or not isinstance(path, str) or not path.lower().endswith(tuple(EXTENSIONS)):
                continue
            if str(fid) in seen:
                raise RuntimeError("DUPLICATE_PROVIDER_FILE_ID")
            seen.add(str(fid))
            files.append((fid, path))
        return ProviderFiles(files if valid_file_id(torrent_id) else [],
                             lambda fid: self._open_file(torrent_id, fid), torrent_id)

    def get_info(self) -> None:
        """Fetches Torbox account details and displays them."""
        response = self.client.get_user()
        if not response.get("success"):
            notification("Failed to fetch Torbox user info")
            return

        user = response.get("data", {})
        customer_email = user.get("customer_email", "")
        plan = user.get("plan", 0)

        # Plan mapping (based on general knowledge of Torbox plans, might need adjustment)
        plans = {0: "Free", 1: "Essential", 2: "Pro", 3: "Standard"}
        plan_name = plans.get(plan, f"Plan {plan}")

        body = [
            f"[B]Account:[/B] {customer_email}",
            f"[B]Plan:[/B] {plan_name}",
            f"[B]User ID:[/B] {user.get('auth_id')}",
            f"[B]Cooldown Until:[/B] {user.get('cooldown_until') or 'None'}",
        ]

        days = self.client.days_remaining()
        if days is not None:
            body.append(f"[B]Days Remaining:[/B] {days}")
        dialog_text(translation(90656), "\n".join(body))
