from __future__ import annotations
from bobbi_platform.i18n import addon_po_string
from datetime import timedelta
from typing import Any, Dict, Optional, cast
from threading import Event
from uuid import uuid4

from lib.db.cached import cache
from lib.domain.torrent import TorrentStream
from lib.gui.base_window import BaseWindow, _CAPTURE_PLAYBACK
from lib.gui.source_pack_select import SourcePackSelect, choose_pack
from lib.stock_player import JacktookPLayer
from lib.utils.debrid.debrid_utils import get_pack_info
from lib.utils.kodi.utils import (
    get_setting,
    kodilog,
    notification,
    set_property,
)


class ResolverWindow(BaseWindow):
    def __init__(
        self,
        xml_file: str,
        location: str,
        source: TorrentStream,
        item_information: Optional[Dict[str, Any]] = None,
        previous_window: Optional[BaseWindow] = None,
        is_subtitle_download: bool = False,
        local_subtitle_path: Optional[str] = None,
        local_subtitle_origin: str = "local",
        playback_client=_CAPTURE_PLAYBACK,
    ) -> None:
        super().__init__(xml_file, location, item_information=item_information,
                         previous_window=previous_window,
                         playback_client=playback_client)
        self._binding, _, self._call = self._picker_transport
        self.source = source
        self.is_subtitle_download = is_subtitle_download
        self.local_subtitle_path = local_subtitle_path
        self.local_subtitle_origin = local_subtitle_origin
        self.playback_info = None
        self.error_message = ""
        self.resolved = self.user_cancelled = self.resolution_answered = False
        self.cancel_event = Event()
        self._requested = self._closing = False
        self._request = uuid4().hex
        self.setProperty("BobbiLoadingPresenter", "true")
        self.setProperty("enable_busy_spinner", "false")

    def doModal(self, pack_select=False) -> bool:
        """Advanced saved actions use the same stock selection as the picker."""
        self.pack_select = pack_select
        if self._binding is None or not self._binding.is_current() or not callable(self._call):
            return False
        try:
            self._update_window_properties(self.source)
            self.show()
            account = self._call('account_status', {})
            captured = self.item_information.get('_account') or getattr(self.prepared_session, 'account', None)
            if self.cancel_event.is_set() or (captured is not None and captured != account):
                return False
            self._requested = True
            receipt = self._call('standard_playback', dict(operation='select',
                                 request_id=self._request, account=account))
            if not isinstance(receipt, dict) or receipt.get('request_id') != self._request:
                return False
            self.item_information.update(request_id=self._request, _ui_reserved_request=self._request,
                                         selection_policy='exact', _account=account)
            self.resolve_source()
            return self.resolved
        except (OSError, ValueError, RuntimeError, TypeError):
            if not self.cancel_event.is_set() and self._binding.is_current():
                notification(addon_po_string('plugin.video.bobbi', 92310), time=5000)
            return False
        finally:
            if self._requested and not self.resolution_answered:
                try:
                    self._call('standard_playback', dict(operation='cancel', request_id=self._request))
                except (OSError, ValueError, RuntimeError):
                    pass
            self.close()

    def onAction(self, action):
        if action.getId() in self.action_exitkeys_id:
            self.user_cancelled = True
            self.cancel_event.set()
            self.close()
            return
        super().onAction(action)

    def _owns_selection(self):
        if self.cancel_event.is_set() or not self._binding or not self._binding.is_current():
            return False
        try:
            return self._call('standard_playback', dict(operation='current',
                              request_id=self._request)).get('current') is True
        except (AttributeError, OSError, RuntimeError, ValueError):
            return False

    def close(self):
        if not self._closing:
            self._closing = True
            super().close()

    def resolve_source(self):
        player = None
        try:
            if not self._owns_selection():
                return
            if (self.source.isPack or self.pack_select) and self.source.debridType:
                self.resolve_pack_source()
            else:
                self.resolve_single_source()
            if not self.playback_info or not self._owns_selection():
                return
            if self.is_subtitle_download:
                self._download_subtitle()

            if self.local_subtitle_path and self.playback_info:
                # Carry only this user's choice into the selected stock request.
                self.playback_info['_manual_subtitle_file'] = (self.local_subtitle_path, self.local_subtitle_origin)

            if not self._owns_selection():
                return
            player = JacktookPLayer(host_call=self._call, cancel_event=self.cancel_event,
                                   prepared_session=self.prepared_session)
            player.run(data=self.playback_info)
            self.resolved = player._resolution_answered
        except Exception as error:
            # An ambiguous submission is never offered as an unused resolver handle.
            if player is not None and getattr(player, '_startup_failure_category', '') == 'submission_unknown':
                self.resolution_answered = True
                return
            if not self.user_cancelled and self._owns_selection():
                from lib.portable import _share_error_message
                self.error_message = (_share_error_message(error, self, self.source)
                                      or '片源解析失败，请重试或选择其他片源。')
                notification(self.error_message, time=5000)
        finally:
            if player is not None:
                self.resolution_answered |= bool(player._resolution_answered)

    def resolve_single_source(self) -> None:
        if getattr(self.source, "debridType", ""):
            from lib.clients.debrid.common import PackChoiceRequired, manual_file_choice
            try:
                with manual_file_choice(lambda: not self.cancel_event.is_set() and self._owns_selection()):
                    self.playback_info = self._ensure_playback_info(source=self.source)
            except PackChoiceRequired as choice:
                self.resolve_pack_source(choice.pack)
                return
        else:
            self.playback_info = self._ensure_playback_info(source=self.source)
        if self.playback_info and self._owns_selection():
            self._merge_item_information()
            self._cache_playback_info()

    def resolve_pack_source(self, discovered=None) -> None:
        self.playback_info = None
        def current():
            return not self.cancel_event.is_set() and self._owns_selection()
        if not current():
            return
        self.pack_info = discovered if discovered is not None else get_pack_info(
            debrid_type=self.source.debridType, info_hash=self.source.infoHash)
        self.playback_info, cancelled = choose_pack(self.source, self.pack_info, self.item_information,
            self.playback_client, current, factory=SourcePackSelect)
        if cancelled:
            self.user_cancelled = True
        if self.playback_info and self._owns_selection():
            self._merge_item_information()
            self._cache_playback_info()
        else:
            self.close()

    def _merge_item_information(self) -> None:
        # Keep the display title already assembled by the selected-source
        # adapter when metadata has no usable replacement. This is not catalog
        # identity proof; preparation still validates its independent catalog.
        resolved_title = self.playback_info.get('title')
        self.playback_info.update(self.item_information)
        incoming_title = self.item_information.get('title')
        if ('title' in self.item_information
                and (not isinstance(incoming_title, str) or not incoming_title.strip())
                and isinstance(resolved_title, str) and resolved_title.strip()):
            self.playback_info['title'] = resolved_title

    def _cache_playback_info(self) -> None:
        playback_info = cast(Dict[str, Any], self.playback_info or {})
        if playback_info.get('transient_url'):
            return
        if get_setting("super_quick_play", False):
            kodilog("Super quick play enabled, caching playback info")
            key = ""
            if "ids" in playback_info:
                ids = cast(Dict[str, Any], playback_info["ids"] or {})
                key = str(ids.get("original_id") or ids.get("imdb_id") or ids.get("tmdb_id") or "")

            if key:
                tv_data = cast(Dict[str, Any], playback_info.get("tv_data", {}) or {})
                if tv_data and "season" in tv_data and "episode" in tv_data:
                    key += f"_{tv_data['season']}_{tv_data['episode']}"

            if key:
                transient = {'request_id', '_ui_reserved_request', 'selection_policy', '_account',
                             '_manual_subtitle_intent', 'episode_binding'}
                cache.set(key, {k: v for k, v in playback_info.items() if k not in transient}, timedelta(days=30))
                kodilog(f"Playback info cached with key: {key}")

    def _download_subtitle(self):
        try:
            from lib.clients.subtitle.submanager import SubtitleManager
            subtitle_manager = SubtitleManager(self.playback_info, notification)
            subtitles_path = subtitle_manager.fetch_subtitles()
            if subtitles_path:
                set_property("search_subtitles", "true")
                if self.playback_info:
                    self.playback_info.update({"subtitles_path": subtitles_path})
            else:
                if subtitle_manager.last_fetch_status == "not_found":
                    kodilog("No subtitles found, continuing without subtitles")
                elif subtitle_manager.last_fetch_status == "not_selected":
                    kodilog("No subtitles selected, continuing without subtitles")
                else:
                    kodilog("Subtitle download skipped, continuing without subtitles")
        except Exception as e:
            kodilog(f"Subtitle download failed, continuing without subtitles: {e}")

    def _update_window_properties(self, source: TorrentStream) -> None:
        self.setProperty("enable_busy_spinner", "true")
        self.setProperty("loading_stage", "正在解析片源")
