import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from lib.api.debrid.alldebrid import AllDebrid
from lib.api.debrid.base import ProviderException
from lib.clients.debrid.common import ProviderFiles, http_file_link, valid_file_id
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    DebridType,
    IndexerType,
    debrid_dialog_update,
    info_hash_to_magnet,
    supported_video_extensions,
)
from lib.utils.kodi.utils import (
    dialog_text,
    get_setting,
    kodilog,
    translation,
)


class AllDebridHelper:
    def __init__(self):
        self.client = AllDebrid(token=str(get_setting("alldebrid_token", "")))

    def check_cached(
        self,
        results: List[TorrentStream],
        cached_results: List[TorrentStream],
        uncached_results: List[TorrentStream],
        total: int,
        dialog: Any,
        lock: threading.Lock,
    ) -> None:
        # Checks if torrents are cached in AllDebrid.
        torr_available = self.client.get_user_torrent_list()
        magnets = (
            torr_available.get("data", {}).get("magnets") or torr_available.get("magnets") or []
        )
        listed = {}
        for magnet in magnets:
            if not isinstance(magnet, dict) or not isinstance(magnet.get("hash"), str) or not magnet["hash"]:
                continue
            key = magnet["hash"]
            if magnet.get("ready") is True or ("ready" not in magnet and magnet.get("status") == "Ready"):
                listed[key] = "ready"
            else:
                listed.setdefault(key, "listed")

        for res in results:
            debrid_dialog_update(DebridType.AD, total, dialog, lock)
            res.type = IndexerType.DEBRID
            res.debridType = DebridType.AD
            with lock:
                res.debridListState = listed.get(res.infoHash, "")
                if res.infoHash in listed:
                    res.isCached = True
                    cached_results.append(res)
                elif res.isCached:
                    cached_results.append(res)
                else:
                    res.isCached = False
                    uncached_results.append(res)

        if get_setting("show_uncached"):
            cached_results.extend(uncached_results)

    def get_link(self, info_hash: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:

        return self.get_pack_info(info_hash).choose(data)

    def add_torrent_file(
        self, torrent_data: bytes, torrent_name: str = "torrent.torrent"
    ) -> Optional[Dict[str, Any]]:
        kodilog(
            "AllDebridHelper.add_torrent_file: calling AllDebrid torrent file upload API with torrent_name={!r}, size={} bytes".format(
                torrent_name,
                len(torrent_data or b""),
            )
        )
        response = self.client.add_torrent_file(torrent_data, torrent_name=torrent_name)
        files = response.get("data", {}).get("files", []) or []
        if not files:
            raise ProviderException("Failed to upload torrent file to AllDebrid")

        file_info = files[0]
        if file_info.get("error"):
            error = file_info.get("error", {})
            raise ProviderException(error.get("message") or "Invalid torrent file")
        return file_info

    def get_pack_link(self, data):
        link = (data.get("pack_info") or {}).get("url")
        if not http_file_link(link):
            return None
        data["url"] = self.create_download_for_link(link)
        return data

    def get_pack_info(self, info_hash: str):
        response = self.client.add_magnet(info_hash_to_magnet(info_hash))
        magnets = (response.get("data") or {}).get("magnets") or []
        if len(magnets) != 1 or not magnets[0].get("ready") or not valid_file_id(magnets[0].get("id")):
            raise ProviderException("Torrent is not yet cached!")
        torrent_id = magnets[0]["id"]
        entries = self.client.get_files_and_links(torrent_id)
        if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
            return ProviderFiles([], self.create_download_for_link)
        entry = entries[0]
        if entry.get("id") is not None and str(entry["id"]) != str(torrent_id):
            raise RuntimeError("PROVIDER_TORRENT_CHANGED")
        files = []
        extensions = tuple(supported_video_extensions())
        def visit(nodes, parent):
            for node in nodes if isinstance(nodes, list) else ():
                if not isinstance(node, dict) or not isinstance(node.get("n"), str) or not node["n"].strip():
                    continue
                path = parent + node["n"]
                if "e" in node:
                    visit(node["e"], path + "/")
                elif http_file_link(node.get("l")) and path.lower().endswith(extensions):
                    files.append((node["l"], path))
        visit(entry.get("files"), "")
        return ProviderFiles(files, self.create_download_for_link)

    def create_download_for_link(self, link: str):
        response = self.client.create_download_link(link)
        if not response:
            raise ProviderException("Failed to unlock the download link.")
        url = response.get("data", {}).get("link")
        if not url:
            raise ProviderException("File not cached!")
        return url

    def get_info(self) -> None:
        try:
            response = self.client.get_user_info()
            user = response["user"]
        except Exception as exc:
            raise ProviderException("Failed to retrieve All-Debrid user info.") from exc
        status = "Premium" if user["isPremium"] else "Not Active"
        expires = datetime.fromtimestamp(user["premiumUntil"])
        days_remaining = (expires - datetime.today()).days
        body = [
            f"[B]Account:[/B] {user['email']}",
            f"[B]Username:[/B] {user['username']}",
            f"[B]Status:[/B] {status}",
            f"[B]Expires:[/B] {expires}",
            f"[B]Days Remaining:[/B] {days_remaining}",
            f"[B]Fidelity Points:[/B] {user['fidelityPoints']}",
        ]
        dialog_text(translation(90658), "\n".join(body))
