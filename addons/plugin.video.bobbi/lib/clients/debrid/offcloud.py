import copy
from urllib.parse import unquote, urlsplit
from typing import Any, Dict, List, Optional

from lib.api.debrid.offcloud import Offcloud
from lib.clients.debrid.common import ProviderFiles, get_file_name, http_file_link
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    DebridType,
    IndexerType,
    debrid_dialog_update,
    info_hash_to_magnet,
    supported_video_extensions,
)
from lib.utils.kodi.utils import dialog_text, get_setting, kodilog

EXTENSIONS = supported_video_extensions()


class OffcloudHelper:
    def __init__(self):
        self.client = Offcloud(token=str(get_setting("offcloud_token") or ""))

    def _get_cache_download_files(self, info_hash: str) -> List[Dict[str, Any]]:
        magnet = info_hash_to_magnet(info_hash)
        response = self.client.create_cache_download(magnet)
        return response if isinstance(response, list) else response.get("files", [])

    def _video_files(self, files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            item
            for item in files
            if isinstance(item, dict) and http_file_link(item.get("url")) and get_file_name(item).lower().endswith(tuple(EXTENSIONS))
        ]

    def check_cached(
        self,
        results: List[TorrentStream],
        cached_results: List[TorrentStream],
        uncached_results: List[TorrentStream],
        total: int,
        dialog: Any,
        lock: Any,
    ) -> None:
        filtered_results = [res for res in results if res.infoHash]
        cached_by_hash = {}

        if filtered_results:
            magnets = [info_hash_to_magnet(res.infoHash) for res in filtered_results]
            response = self.client.get_cache_info(magnets, include_files=True)
            if isinstance(response, list):
                for index, item in enumerate(response):
                    if index < len(filtered_results) and isinstance(item, dict):
                        cached_by_hash[filtered_results[index].infoHash] = bool(item.get("cached"))

        for res in copy.deepcopy(results):
            debrid_dialog_update("OC", total, dialog, lock)
            res.type = IndexerType.DEBRID
            res.debridType = DebridType.OC
            res.isCached = bool(cached_by_hash.get(res.infoHash))

            with lock:
                if res.isCached:
                    cached_results.append(res)
                else:
                    uncached_results.append(res)

    def add_cloud_download(self, info_hash: str):
        if not info_hash:
            return None
        return self.client.add_cloud_download(info_hash_to_magnet(info_hash))

    def get_cloud_downloads(self) -> List[Dict[str, Any]]:
        history = self.client.get_cloud_history()
        downloads = []

        for item in history if isinstance(history, list) else []:
            if not isinstance(item, dict) or item.get("status") != "downloaded":
                continue

            request_id = item.get("requestId", "")
            if not request_id:
                continue

            for file_item in self.cloud_files(request_id):
                downloads.append({
                    "name": get_file_name(file_item), "request_id": request_id,
                    "created_at": item.get("createdOn", ""),
                })

        return downloads

    def cloud_files(self, request_id):
        explored = self.client.explore_cloud_download(request_id, detailed=True)
        if isinstance(explored, dict):
            return self._video_files(explored.get("files") or [])
        # The documented archive representation is an array of URLs. Only
        # expose archive-relative names, never the signed service URL prefix.
        rows = []
        for link in explored if isinstance(explored, list) else ():
            if not http_file_link(link):
                continue
            parts = [unquote(part) for part in urlsplit(link).path.split("/") if part]
            if not parts:
                continue
            start = parts.index(str(request_id)) + 1 if str(request_id) in parts else len(parts)-1
            name = "/".join(parts[start:])
            if name and not any(ord(ch) < 32 for ch in name):
                rows.append({"path":name, "url":link})
        return self._video_files(rows)

    def get_link(self, info_hash, data) -> Optional[Dict[str, Any]]:
        return self.get_pack_info(info_hash).choose(data)

    def get_pack_link(self, data):
        url = (data.get("pack_info") or {}).get("url")
        if http_file_link(url):
            data["url"] = url
            return data

    def get_pack_info(self, info_hash):
        files = self._video_files(self._get_cache_download_files(info_hash))
        return ProviderFiles([(item["url"], get_file_name(item)) for item in files], lambda url: url)

    def get_info(self) -> None:
        user = self.client.get_account_info()
        body = [
            f"[B]Account:[/B] {user.get('email', '')}",
            f"[B]Premium:[/B] {'Yes' if user.get('is_premium') else 'No'}",
            f"[B]Can Download:[/B] {'Yes' if user.get('can_download') else 'No'}",
        ]
        if user.get("expiration_date"):
            body.append(f"[B]Expires:[/B] {user.get('expiration_date')}")
        dialog_text("Offcloud", "\n".join(body))
