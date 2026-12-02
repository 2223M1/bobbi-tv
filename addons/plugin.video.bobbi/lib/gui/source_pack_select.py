from typing import Any, Dict, Optional

from lib.domain.torrent import TorrentStream
from lib.gui.source_pack_window import SourcePackWindow
from lib.gui.base_window import _CAPTURE_PLAYBACK
from lib.utils.general.utils import DebridType
from lib.clients.stremio.playback import resolve_stremio_playback_url


def resolve_pack_file(source, pack_info, item_information, position, *, playback_client):
    """Resolve one original pack row without recapturing the playback owner."""
    if source is None or not isinstance(pack_info, dict):
        return None
    files = pack_info.get("files")
    if (not isinstance(files, (list, tuple)) or isinstance(position, bool)
            or not isinstance(position, int) or not 0 <= position < len(files)):
        return None
    row = files[position]
    if not isinstance(row, (list, tuple)) or len(row) != 2:
        return None
    locator, title = row
    if not isinstance(title, str) or not title.strip():
        return None

    if source.debridType in (DebridType.RD, DebridType.TB):
        torrent_id = pack_info.get("torrent_id")
        for identifier in (locator, torrent_id):
            if (isinstance(identifier, bool) or not isinstance(identifier, (int, str))
                    or isinstance(identifier, int) and identifier < 0
                    or isinstance(identifier, str) and not identifier.strip()):
                return None
        selected = {"file_id": locator, "file_position": position, "torrent_id": torrent_id}
    else:
        if not isinstance(locator, str) or not locator.strip():
            return None
        selected = {"url": locator, "file_position": position}

    information = item_information or {}
    data = {
        "type": source.type,
        "debrid_type": source.debridType,
        "is_torrent": False,
        "is_pack": True,
        "mode": information.get("mode"),
        "ids": information.get("ids"),
        "tv_data": information.get("tv_data"),
        "stream_subtitles": source.streamSubtitles,
        "title": title,
        "pack_info": selected,
    }
    if source.stremioMetadata is not None:
        data["stremio_metadata"] = source.stremioMetadata
    return resolve_stremio_playback_url(data, playback_client=playback_client)


class SourcePackSelect(SourcePackWindow):
    def __init__(
        self,
        xml_file: str,
        location: str,
        source: Optional[TorrentStream] = None,
        pack_info: Optional[Dict[str, Any]] = None,
        item_information: Optional[Dict[str, Any]] = None,
        playback_client=_CAPTURE_PLAYBACK,
    ) -> None:
        super().__init__(xml_file, location, pack_info=pack_info, item_information=item_information,
                         playback_client=playback_client)
        self.source: Optional[TorrentStream] = source
        self.pack_info: Optional[Dict[str, Any]] = pack_info
        self.position: int = -1
        self.playback_info: Optional[Dict[str, Any]] = None
        self.setProperty("instant_close", "false")
        self.setProperty("resolving", "false")

    def doModal(self) -> Optional[Dict[str, Any]]:
        super().doModal()
        return self.playback_info

    def handle_action(self, action_id: int, control_id: Optional[int] = None) -> None:
        self.position = self.display_list.getSelectedPosition()
        if action_id == 7 and control_id == 1000:
            self._resolve_item()

    def _resolve_item(self) -> None:
        self.setProperty("resolving", "true")
        self.playback_info = resolve_pack_file(
            self.source, self.pack_info, self.item_information, self.position,
            playback_client=self.playback_client,
        )

        if not self.playback_info:
            self.setProperty("resolving", "false")
            self.close()
            return

        self.setProperty("instant_close", "true")
        self.close()
