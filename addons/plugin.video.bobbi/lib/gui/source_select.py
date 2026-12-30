from __future__ import annotations
import contextlib
from copy import deepcopy
import json
from time import monotonic
from uuid import uuid4
from typing import Dict, List, Optional

import xbmc
import xbmcgui

from lib.clients.stremio.constants import STREMIO_ADDON_ALIASES_KEY
from lib.db.cached import cache
from lib.domain.torrent import TorrentStream
from lib.cinema import source_facets, source_filters
from lib.cinema.source_facets import (
    addon_key as _source_addon_key,
    quality_key as _quality_key,
    show_release_group as _show_release_group,
    source_quality as _source_quality,
)
from lib.sources import source_presenter
from lib.sources.source_presenter import (
    THEMES,
    get_source_indexer_label as _get_source_indexer_label,
    manual_source_limit as _manual_source_limit,
    plain_addon_card as _plain_addon_card,
    plain_source_badges as _plain_source_badges,
    provider_display_name as _provider_display_name,
    source_card_fields as _source_card_fields,
)
from lib.utils.general.release_quality import cinema_quality_order
from lib.utils.general.source_platform import DELIVERY
from lib.gui.base_window import BaseWindow, _CAPTURE_PLAYBACK
from lib.gui.filter_items_window import FilterWindow
from lib.gui.filter_type_window import FilterTypeWindow, _tr
from lib.gui.resume_window import ResumeDialog

from lib.utils.debrid.debrid_utils import (
    add_source_to_debrid,
    get_source_status,
    get_torrent_data_from_uri,
)
from lib.utils.general.utils import (
    extract_publish_date,
    format_season_episode,
    get_colored_languages,
    get_info_hash_from_magnet,
    get_provider_color,
    get_random_color,
    normalize_tv_data,
    safe_json_loads,
)
from lib.utils.kodi.utils import (
    ADDON_PATH,
    action_url_run,
    bytes_to_human_readable,
    get_property,
    get_setting,
    kodilog,
    notification,
    translation,
)
from lib.utils.parsers.title_parser import parse_release_badges


def _quality_labels():
    return source_presenter.quality_labels(_tr)


def _quality_tabs(sources, active=None, context=None, *, cache=None):
    return source_presenter.quality_tabs(sources, active, context, translate=_tr, cache=cache)


_RESELECT = '片源列表已更新，请重新选择当前显示的版本'
_NAVIGATION_QUIET = .18
_SOURCE_BATCH_INTERVAL = .30


def _native_source_key():
    # ControlList.getSelectedItem indexes Python's new items by the GUI's
    # current position. Inspect the bound native card only on explicit actions.
    try:
        return xbmc.getInfoLabel('Container(1000).ListItem.Property(source_key)')
    except RuntimeError:
        return None


def _native_source_matches(key):
    visible = _native_source_key()
    return visible is not None and (not isinstance(visible, str) or visible == key)


class _CardUpdate:
    """Project owned fields once; retain the native item and its GUI locking."""
    def __init__(self, item, previous, fields=None):
        self.item = item
        self.previous = previous
        self.fields = fields
        self.values = {}

    def setProperty(self, key, value):
        if self.fields is None or key in self.fields:
            self.values[key] = value

    def flush(self):
        changed = {key: self.values.get(key, '')
                   for key in self.values.keys() | self.previous.keys()
                   if self.values.get(key, '') != self.previous.get(key, '')}
        if changed:
            # setProperties still takes Kodi's per-field GUI locks. Avoid
            # native reads, duplicate writes, and repeated Python crossings,
            # not the locks required for already-visible WindowXML items.
            self.item.setProperties(changed)
        self.previous.clear()
        self.previous.update(self.values)


def _addon_filter_options(sources):
    """Keep a configured plugin instance separate from its abbreviated indexer."""
    return source_presenter.addon_filter_options(sources, aliases=cache.get(STREMIO_ADDON_ALIASES_KEY))


class SourceSelect(BaseWindow):
    """One Kodi dialog owns the visible list and its exact selection."""
    def add_item_information_to_window(self, item_information):
        super().add_item_information_to_window(item_information)
        self._refresh_frontend_metadata(force=True)

    def _refresh_frontend_metadata(self, force=False):
        if not force and monotonic() < getattr(self, '_metadata_next_check', 0):
            return
        self._metadata_next_check = monotonic() + 2
        from lib.clients.tmdb.frontend_metadata import source_window, flush
        fields = source_window(getattr(self, 'item_information', {}))
        if force or fields != getattr(self, '_display_metadata', None):
            for key, value in fields.items():
                self.setProperty('info.' + key, value)
            self._display_metadata = fields
        flush()

    def __init__(
        self,
        xml_file: str,
        location: str,
        item_information: Optional[Dict] = None,
        sources: Optional[List[TorrentStream]] = None,
        uncached: Optional[List[TorrentStream]] = None,
        playback_client=_CAPTURE_PLAYBACK,
        prepared_session=None,
    ):
        super().__init__(xml_file, location, item_information=item_information,
                         playback_client=playback_client, prepared_session=prepared_session)
        self._card_fields = _source_card_fields(xml_file, xbmc.getSkinDir())
        self._has_retry_button = xml_file == 'source_select.xml'
        self.uncached_sources: List[TorrentStream] = uncached or []
        self.position: int = -1
        self.sources: List[TorrentStream] = sources or []
        self.list_sources: List[TorrentStream] = []
        self.item_information: Dict = item_information or {}
        from lib.utils.general.cinema_source_rank import rank_sources
        self.sources = rank_sources(self.sources, self.item_information)
        self.playback_info: Optional[Dict] = None
        self.resume: Optional[bool] = None
        self.CACHE_KEY: str = str(self.item_information.get("tv_data", "")) or str(
            self.item_information.get("ids", "")
        )
        self.setProperty("instant_close", "false")
        self.setProperty("resolving", "false")
        self.filtered_sources: Optional[List[TorrentStream]] = None
        self.filter_applied: bool = False
        self.resolved = False
        self._pending_selection = None
        self._restore_position = None
        self._selection_locked = False
        self.last_error = ""
        self.source_session = None
        from bobbi_platform.source_libraries import capture_context
        captured = capture_context()
        self._share_reader = captured.reader if captured is not None else None
        self._catalog_source = captured.source if captured is not None else None
        self._preferences = source_filters.Preferences.capture(captured)
        self._filters = self._preferences.read() if self._preferences else {}
        saved = self._filters.get('quality')
        if saved and saved[0] == 'quality_tab':
            self._filters['quality'] = (saved[0], saved[1], _quality_labels().get(saved[1], saved[2]))
        self.filter_applied = bool(self._filters)
        if self.filter_applied:
            self.filtered_sources = self._filtered_rows(self.sources)
        self._filter_summary = source_filters.summary(self._filters)
        self.source_pump = None
        self._source_revision = -1
        self._source_interacted = False
        self._retry_shown = False
        self._show_filter_status()
        self._auto_select_pending = self.item_information.get('auto_select_sources') is True

    def onInit(self) -> None:
        if getattr(self, '_source_closed', None) is not None and self._source_closed.is_set():
            return
        # Kodi recreates controls when a closed resolver returns to this dialog.
        self._rendered_cards = {}
        self._rendered_card_values = {}
        self._rendered_keys = []
        self._cursor_after_bind = None
        self._pressed_source = None
        self._displaced_focus = False
        self._list_clicked = False
        self._clicked_first = False
        self._revoked_key = None
        self._quality_items = {}
        self._quality_keys = []
        theme_index = get_setting("source_select_theme", "0")
        theme = source_presenter.resolve_theme(theme_index, xbmc.getSkinDir())
        self.setProperty("style.card_bg", theme["card_bg"])
        self.setProperty("style.card_focus", theme["card_focus"])
        self.setProperty("style.card_accent", theme["card_accent"])

        self.display_list: xbmcgui.ControlList = self.getControlList(1000)
        self.getControl(1300).reset()  # Once per actual window opening.
        if getattr(self, 'source_session', None):
            # Render one current snapshot before accepting GUI focus receipts.
            # selectItem is queued; reading the old native selection here would
            # overwrite the card captured before the resolver closed us.
            self._refresh_progressive_sources(capture_focus=False, force=True)
            if getattr(self, '_source_closed', None) is not None and self._source_closed.is_set():
                return
        else:
            self.populate_qualities_header()
            self.populate_sources_list()
        self._empty_dialog = None
        if self.list_sources:
            if not self.source_session and self._restore_position is not None:
                self.display_list.selectItem(max(0, min(self._restore_position, len(self.list_sources) - 1)))
            self.setFocus(self.display_list)
        else:
            self.setFocusId(1400 if self.filter_applied else 1300)
            if (self.source_session and not self.filter_applied and not self._source_interacted
                    and not getattr(self, '_restore_key', None) and self._restore_position is None):
                with contextlib.suppress(RuntimeError):
                    dialog = xbmcgui.getCurrentWindowDialogId()
                    if dialog not in (-1, 0, 9999):
                        self._empty_dialog = dialog
        super().onInit()
        if hasattr(self, '_source_ready'):
            self._source_ready.set()

    def populate_qualities_header(self, *, align_active=False):
        items = getattr(self, '_quality_items', {})
        keys = getattr(self, '_quality_keys', [])
        rules = getattr(self, '_filters', {})
        saved_quality = rules.get('quality')
        active = _quality_key(saved_quality[1]) if saved_quality else '__all__'
        context = getattr(self, 'item_information', None) or {}
        available = source_facets.filtered(self.sources, rules, context, exclude='quality')
        # Only the title and release family affect the filename interpretation.
        quality_context = {key: context.get(key) for key in (
            'mode', 'media_kind', 'genre_ids', 'original_title', 'title', 'query', 'catalog_aliases')}
        if quality_context != getattr(self, '_quality_context', None):
            self._quality_context = deepcopy(quality_context)
            self._quality_classes = {}
        desired = _quality_tabs(available, active, quality_context, cache=self._quality_classes)
        if keys and not align_active and (active, desired) == self._quality_header:
            return
        qualities_list = self.getControl(1300)
        wanted = {key for _, key, _ in desired}
        rebound = set(keys) != wanted
        selected = qualities_list.getSelectedItem() if rebound and keys and not align_active else None
        selected_key = selected.getProperty('quality') if selected else active
        selected_position = keys.index(selected_key) if selected_key in keys else 0
        if not keys or self._quality_header[0] != active:
            self.setProperty('selected_quality', active)
        if not keys:
            self.setProperty("quality_item_width", '200')
        for position in range(len(keys) - 1, -1, -1):
            if keys[position] not in wanted:
                items.pop(keys.pop(position))
                qualities_list.removeItem(position)
        additions = []
        for display, key, count in desired:
            label = f"{display} ({count})"
            if key in items:
                if items[key].getLabel() != label:
                    items[key].setLabel(label)
            else:
                # Tab counts change while these items are visible. Keep the GUI lock.
                list_item = xbmcgui.ListItem(label, offscreen=False)
                list_item.setProperty("quality", key)
                additions.append(list_item)
                items[key] = list_item
                keys.append(key)
        if additions:
            qualities_list.addItems(additions)
        self._quality_header = active, desired
        self._quality_items, self._quality_keys = items, keys
        if (rebound or align_active) and keys:
            # Kodi queues LABEL_BIND (which selects zero). Queue compensation
            # AFTER it even when a synchronous read still reports the old index.
            # No timer/delayed retry: subsequent user navigation wins normally.
            qualities_list.selectItem(keys.index(selected_key) if selected_key in keys
                                      else min(selected_position, len(keys) - 1))

    def doModal(self) -> bool:
        from lib.portable import manual_modal, remembered_choice

        if self.source_session is None and not self._picker_transport[0]:
            notification('播放器尚未就绪，请稍后重试。', time=5000)
            return False
        self._picker_account = (self.item_information.get('_account')
                                or getattr(getattr(self, 'prepared_session', None), 'account', None))
        if self.item_information.get('direct_playback_handoff') is True:
            from lib.utils.player.next_source_picker import current_view
            self._picker_view = current_view()  # Before the source dialog covers the caller.
        self._restore_key = remembered_choice(self)
        return manual_modal(self, super().doModal)

    def close(self):
        if getattr(self, '_source_closed', None) is not None:
            if self._source_closed.is_set():
                return
            self._source_closed.set()
        super().close()

    def _run_progressive_window(self):
        # Uses the existing WindowXMLDialog.show and ControlList's native
        # SendThreadMessage binding, as SearchStatusWindow already does.
        from functools import partial
        from threading import Event
        from lib.portable import search_visit_current
        self._source_ready, self._source_closed = Event(), Event()
        self._next_source_batch = self._navigation_until = 0.0
        opened = monotonic()
        self._auto_select_deadline = opened + 30.0
        opening_deadline = opened + 10.0
        monitor = xbmc.Monitor()
        current = partial(search_visit_current, self.source_pump)
        if not current():
            return
        try:
            self.show()
            while current() and not self._source_closed.is_set() and not monitor.abortRequested():
                # WindowXMLDialog.show queues onInit/onAction on this Python
                # interpreter. Event.wait does not dispatch Kodi callbacks;
                # the finite native wait does. Recheck closure after dispatch
                # so Back cannot redraw or reopen a closed selection window.
                # Keep dispatching remote callbacks during rapid repeats.
                now = monotonic()
                waiting_for_rows = now - opened < 1 and not getattr(self, 'list_sources', self.sources)
                interval = .04 if waiting_for_rows or now < self._navigation_until else .12
                if monitor.waitForAbort(interval) or self._source_closed.is_set() or not current():
                    break
                self._clicked_first = False
                self._list_clicked = False
                if not self._source_ready.is_set() and monotonic() >= opening_deadline:
                    notification('未能打开片源列表，请返回后重试。', time=5000)
                    break
                if self._source_ready.is_set() and not self._selection_locked and not getattr(self, '_source_modal', False):
                    self._refresh_progressive_sources()
                    self._maybe_auto_select()
                    if (getattr(self, '_empty_dialog', None) and self.list_sources
                            and not self._auto_select_pending and not self.list_sources[0].shareFailure):
                        self._focus_first_batch(current)
        finally:
            self.close()

    def _focus_first_batch(self, current):
        from lib.portable import selection_current
        dialog, self._empty_dialog = self._empty_dialog, None
        # The list bind has already queued its cursor. Move focus once, with
        # no synthetic click, and only from this dialog's untouched header.
        with contextlib.suppress(RuntimeError):
            if (current() and selection_current(self) and xbmcgui.getCurrentWindowDialogId() == dialog
                    and self.getFocusId() == 1300 and not self._source_interacted
                    and not self._source_closed.is_set() and not self._selection_locked
                    and not self.source_session.confirmed and self._restore_position is None
                    and not self.filter_applied and not getattr(self, '_source_modal', False)):
                self.setFocus(self.display_list)

    def onAction(self, action):
        action_id = action.getId()
        # Native arrows already moved. Only a pending list bind needs the
        # control id to distinguish a source move from a header move.
        if action_id in (3, 4) and not getattr(self, '_cursor_after_bind', None):
            return self.handle_action(action_id)
        # WindowXML can dispatch the native click before its SELECT callback.
        # Pair those within one dispatch, never arm the following list click.
        if action_id == 7:
            if getattr(self, '_clicked_first', False):
                self._clicked_first = False
                return
            closed = getattr(self, '_source_closed', None)
            if closed is not None and closed.is_set():
                return
            self._take_manual_control()
            session = getattr(self, 'source_session', None)
            if session and hasattr(self, 'display_list'):
                self._navigation_until = monotonic() + _NAVIGATION_QUIET
                # A provider may replace the card between SELECT and onClick.
                # A press on an empty list must not claim the first late result.
                key = self._source_cursor()[0] if self.list_sources else ''
                self._pressed_source = (session.epoch, key if key and _native_source_matches(key) else '')
            return
        super().onAction(action)

    def _take_manual_control(self):
        if getattr(self, 'last_error', '') == _RESELECT:
            self.last_error = ''
            self.setProperty('playback_error', '')
        self._empty_dialog = None
        self._source_interacted = True
        if getattr(self, '_auto_select_pending', False):
            self._source_revision = -1
        self._auto_select_pending = False

    def _eligible_for_auto_play(self, source, context):
        """Only independently bound personal files can skip manual selection."""
        from lib.clients.owned_sources import target_for
        session = self.source_session
        return source_presenter.is_eligible_for_auto_play(
            source,
            context,
            auto_quality=getattr(session, 'auto_quality', None),
            movie_years=getattr(session, 'movie_years', None),
            indexed_transport=getattr(session, 'indexed_transport', None),
            auto_prepared=getattr(session, 'auto_prepared', None),
            owned_target_fn=target_for,
        )

    def _unique_auto_play_choice(self, snapshot):
        from lib.domain.torrent import OwnedFile

        context = dict(self.item_information, **snapshot['metadata'])
        # A quality or language filter must not silently decide which cut
        # to watch. Only matching copies can share the first eligible choice.
        personal = [s for _, s in snapshot['entries'] if isinstance(s, OwnedFile) or s.preparedResourceId]
        if not personal:
            return None
        if len(personal) > 1 or isinstance(personal[0], OwnedFile):
            group = getattr(personal[0], 'auto_group', None)
            if not group or any(not isinstance(s, OwnedFile) or s.auto_group != group for s in personal):
                return None
        if not all(self._eligible_for_auto_play(row, context) for row in personal):
            return None
        if self.filter_applied:
            personal = self._filtered_rows(personal)
        return personal[0] if personal else None

    def _auto_play_still_allowed(self, selected, key):
        session = self.source_session
        try:
            if selected.preparedResourceId:
                prepared = session.auto_prepared
                if not prepared or not prepared.account_current(prepared.account):
                    return False
            current = getattr(session, 'auto_play_current', None)
            if current is not None and not current():
                return False
            if not self.source_pump.scope_current():
                return False
        except (OSError, RuntimeError, ValueError, TypeError):
            return False
        # Account and settings checks may have yielded to a Back or cursor action.
        return (not session.cancelled and session.confirmed == key
                and not self._source_interacted and not self._source_closed.is_set()
                and not self._selection_locked)

    def _maybe_auto_select(self):
        """Try once after a complete search. Any user action keeps the picker manual."""
        if (not self._auto_select_pending or self._source_interacted
                or self._selection_locked or self._source_closed.is_set()):
            return
        session = self.source_session
        status = session.status()
        providers = status['providers'].values()
        pending = any(row['state'] not in session.TERMINAL for row in providers)
        if pending and monotonic() < self._auto_select_deadline:
            return
        self._auto_select_pending = False
        self._source_revision = -1  # Clear the automatic-selection hint on fallback.
        if not providers or status['cancelled'] or status['confirmed']:
            return
        if not self.source_pump.scope_current() or not getattr(session, 'auto_quality', None):
            return
        if any(row['state'] != 'COMPLETE' for row in providers):
            return

        snapshot = session.snapshot(full=True, pin_focus=False)
        if snapshot['revision'] != status['revision']:
            return
        source = self._unique_auto_play_choice(snapshot)
        if source is None or self._source_interacted or self._source_closed.is_set():
            return
        key = session.key(source)
        selected = session.capture(session.epoch, key)
        if selected is None:
            return
        position = next((i for i, row in enumerate(self.list_sources) if session.key(row) == key), 0)
        if (not self._auto_play_still_allowed(selected, key)
                or session.content_revision != snapshot['content_revision']):
            if session.confirmed == key:
                session.reopen()
            return
        if getattr(selected, 'auto_group', ''):
            # capture() returned a copy. A subsequent manual pick keeps its
            # own exact file proof even when a different cut arrives.
            selected.match['auto_group'] = selected.auto_group
        self.position = position
        self._resolve_item(selected, pack_select=False)
        if not self._selection_locked:
            session.reopen()

    def _refresh_progressive_sources(self, capture_focus=True, force=False):
        from lib.portable import selection_current
        if not selection_current(self):
            self.close()
            return
        # Only the live polling loop coalesces. Opening, an empty filtered
        # list and explicit retry feedback should never wait for another batch.
        live = getattr(self, '_source_ready', None) is not None
        defer = live and not force and bool(self.list_sources)
        if defer and monotonic() < self._navigation_until:
            if self._cursor_after_bind:
                self._source_cursor()
            return
        # A metadata worker can finish after the final provider revision.
        # Update only header properties; never reset cards or selected identity.
        self._refresh_frontend_metadata(force=force)
        status = self.source_session.status()
        if not force and status['revision'] == self._source_revision:
            if getattr(self, '_cursor_after_bind', None):
                self._source_cursor()  # Retire the guard once the GUI confirms its key and ordinal.
            return
        if (defer and monotonic() < self._next_source_batch
                and any(row['state'] not in self.source_session.TERMINAL for row in status['providers'].values())):
            return
        snapshot = self.source_session.snapshot(full=True,
            pin_focus=False,
            after_content_revision=None if force else getattr(self, '_source_content_revision', None),
            previous=None if force else getattr(self, '_display_rows', None))
        self._source_revision = snapshot['revision']
        self._source_content_revision = snapshot['content_revision']
        self._recommended_key = snapshot['recommended_key']
        if snapshot['metadata'] and (force or snapshot['metadata'] !=
                                     getattr(self, '_applied_source_metadata', None)):
            self.add_item_information_to_window(dict(self.item_information, **snapshot['metadata']))
            # A status receipt carries the same metadata snapshot. Do not turn
            # each provider tick into another full native header/queue update.
            self._applied_source_metadata = snapshot['metadata']
        if snapshot['entries'] is not None:
            self._display_rows = dict(snapshot['entries'])
            self.sources = [source for _, source in snapshot['entries']]
            self.populate_qualities_header()
            if self.filter_applied:
                self.filtered_sources = self._filtered_rows(self.sources)
            self.populate_sources_list(incremental=not force)
            if live:
                self._next_source_batch = monotonic() + _SOURCE_BATCH_INTERVAL
        restored = getattr(self, '_restore_key', None)
        if restored and (not capture_focus or not self._source_interacted) and restored in self._rendered_keys:
            # Restore once by identity. Until it arrives, let the ranked
            # result at zero take focus. Any later remote navigation wins.
            position = self._rendered_keys.index(restored)
            self._cursor_after_bind = restored, position
            self.source_session.focus(restored, position)
            self._restore_key = None
            self.display_list.selectItem(position)
            if capture_focus:
                self.setFocus(self.display_list)
        pending = sum(row['state'] not in self.source_session.TERMINAL for row in snapshot['providers'].values())
        pump = getattr(self, 'source_pump', None)
        retryable = bool(not pending and getattr(self, '_has_retry_button', True) and pump and pump.retry_candidates())
        self._retry_shown = getattr(self, '_retry_shown', False) or retryable
        from lib.cinema.source_presentation import empty_search_failure, search_status
        summary, error, diagnostic = search_status(snapshot['providers'], bool(self.sources))
        self._empty_failure = None
        if not pending and not self.sources:
            if error:
                self._empty_failure = empty_search_failure(snapshot['providers'], retryable)
            summary = ''  # The empty panel already explains the result.
        if not pending and not getattr(self, '_provider_terminal_logged', False):
            from lib.cinema.source_presentation import provider_diagnostics
            self._provider_terminal_logged = True
            kodilog('BOBBI-PROVIDERS ' + json.dumps(provider_diagnostics(snapshot['providers']),
                                                  ensure_ascii=True, sort_keys=True), level=xbmc.LOGINFO)
        if self._auto_select_pending and not self._source_interacted and pending:
            summary = '正在自动选源，操作列表可改为手选'
        if snapshot.get('superseded_count'):
            summary += ' · {} 个重复或不匹配的结果已隐藏'.format(snapshot['superseded_count'])
        self._base_source_status = summary
        if force:
            self._search_fields = {}
        self._show_filter_status(
            source_coalesced_count=str(snapshot.get('superseded_count', 0)),
            source_loading='true' if pending else 'false',
            source_retry_visible='true' if self._retry_shown else 'false',
            source_retry_label='正在查询…' if pending else '补查失败来源' if retryable else '查询已完成',
            source_diagnostics=diagnostic, source_error=error)

    def handle_action(self, action_id: int, control_id: Optional[int] = None) -> None:
        # Back and a queued click can be dispatched by the same native wait.
        closed = getattr(self, '_source_closed', None)
        if ((closed is not None and closed.is_set()) or getattr(self, '_selection_locked', False)
                or getattr(self, '_source_modal', False)):
            return
        if action_id == 7 and control_id == 1000 and getattr(self, '_source_ready', None) is not None:
            # A failed first click must not let a queued repeat confirm the
            # replacement card during the same dispatch.
            if getattr(self, '_list_clicked', False):
                self._pressed_source = None
                return
            self._list_clicked = True
        self._clicked_first = (action_id == 7 and getattr(self, '_source_ready', None) is not None
                               and getattr(self, '_pressed_source', None) is None)
        if action_id == 7 and control_id != 1000:
            self._pressed_source = None
        # An explicit move, page, or pointer action takes ownership of the cursor.
        if action_id in (1, 2, 3, 4, 5, 6, 159, 160) or 100 <= action_id <= 109:
            # A pointer press may be the first half of the stale click itself.
            if not 100 <= action_id <= 109:
                self._displaced_focus = False
            self._source_moved(control_id)
        self._take_manual_control()
        # Native dialog callbacks may yield while a popup is open. Retain its
        # cards/focus; producers may publish, but the window loop must not redraw.
        self._source_modal = True
        try:
            self._handle_source_action(action_id, control_id)
        finally:
            self._source_modal = False

    def _source_moved(self, control_id):
        self._navigation_until = monotonic() + _NAVIGATION_QUIET
        pending = getattr(self, '_cursor_after_bind', None)
        keys = getattr(self, '_rendered_keys', ())
        if control_id != 1000 or not pending:
            return
        # Kodi has already moved. A queued bind resets even an append to
        # zero, and a reordering may have moved that card to another slot.
        before = self.display_list.getSelectedPosition()
        visible = _native_source_key() if getattr(self, 'source_session', None) else None
        if not isinstance(visible, str) or not visible:
            self._cursor_after_bind = None
        elif visible in keys and visible != pending[0]:
            position = keys.index(visible)
            if self.display_list.getSelectedPosition() == before:
                self._cursor_after_bind = visible, position
                self.display_list.selectItem(position)

    def _handle_source_action(self, action_id: int, control_id: Optional[int] = None) -> None:
        if action_id == 7 and control_id == 1500:
            self._retry_failed_sources()
        elif action_id == 7 and control_id == 1400:
            self._handle_filter_action()
        elif action_id == 117:  # Context menu action
            self._handle_context_menu_action()
        elif action_id == 7 and control_id == 1300:
            self._handle_quality_select_action()
        elif action_id == 7 and control_id == 1000:  # Select action
            self._handle_select_action(control_id)

    def _retry_failed_sources(self):
        pump = getattr(self, 'source_pump', None)
        if pump is None or not pump.retry_candidates():
            return
        if not pump.retry_failed():
            if self.sources:
                field, message = 'source_status', '上次查询尚未结束，可先选择已有片源'
            else:
                field, message = 'source_empty_hint', '上次查询仍在收尾，请稍后补查'
            self.setProperty(field, message)
            getattr(self, '_search_fields', {}).pop(field, None)
            return
        self._provider_terminal_logged = False
        self._next_source_batch = self._navigation_until = 0.0
        self._refresh_progressive_sources()  # Incremental only; keep native cards/filter/focus.

    def _show_filter_status(self, **fields):
        summary = getattr(self, '_filter_summary', '')
        status = getattr(self, '_base_source_status', '')
        fields['filter_button_label'] = '已筛选' if summary else '筛选'
        fields['source_status'] = '   ·   '.join(x for x in (('已筛选 · ' + summary) if summary else '', status) if x)
        if getattr(self, '_empty_failure', None):
            title, hint = self._empty_failure
        elif self.sources or summary:
            title = '没有符合条件的片源'
            hint = '可在“筛选”中重置条件' if summary else '按上键选择“全部”清晰度，或放宽筛选条件'
        else:
            title, hint = '未找到匹配片源', ''
        fields.update(source_empty_title=title, source_empty_hint=hint)
        previous = getattr(self, '_search_fields', {})
        for key, value in fields.items():
            if previous.get(key) != value:
                self.setProperty(key, value)
                previous[key] = value
        self._search_fields = previous

    def _filtered_rows(self, rows):
        rules = getattr(self, '_filters', {})
        filtered_rows, updated_summary = source_presenter.filter_sources(
            rows,
            rules,
            getattr(self, 'item_information', {}),
            aliases=cache.get(STREMIO_ADDON_ALIASES_KEY),
        )
        if updated_summary is not None:
            self._filter_summary = updated_summary
        return filtered_rows

    def _change_filter(self, kind, value=None, label=None):
        mutated = source_presenter.mutate_filter_rules(
            getattr(self, '_filters', {}), kind, value, label, translate=_tr
        )
        if mutated is None:
            return
        rules, self._last_filter_menu, align_active = mutated
        self._filters = rules
        self.filter_applied = bool(rules)
        self.filtered_sources = self._filtered_rows(self.sources) if rules else None
        self._filter_summary = source_filters.summary(rules)
        self._show_filter_status()
        preferences = getattr(self, '_preferences', None)
        if preferences:
            try:
                preferences.write(rules)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                notification('筛选仅对本次生效，未能保存到当前用户')
        elif getattr(self, '_preferences', True) is None:
            notification('筛选仅对本次生效，未能保存到当前用户')
        # Only an explicit change of resolution should move an existing cursor.
        self.populate_qualities_header(align_active=align_active)
        # The filter menu is part of this picker interaction. Keep the visible
        # file by identity when narrowing or broadening, even if its rank moves.
        self.populate_sources_list(incremental=True, filter_change=True)
        self.setFocusId(1000 if self.list_sources else 1400)

    def _library_options(self):
        return source_presenter.build_library_filter_options(
            self.sources,
            active_source=getattr(self, '_filters', {}).get('source'),
            known_libraries=source_filters.catalog_options(getattr(self, '_catalog_source', None)),
            aliases=cache.get(STREMIO_ADDON_ALIASES_KEY),
        )

    def _facet_counts(self, axis):
        return source_facets.counts(self.sources, getattr(self, '_filters', {}), axis,
                                    getattr(self, 'item_information', {}))

    def _handle_filter_action(self):
        group_sources = [source for source in self.sources if _show_release_group(getattr(self, "item_information", {}), source)]
        rules = getattr(self, '_filters', {})
        focus = getattr(self, '_last_filter_menu', None)
        while True:
            menu = FilterTypeWindow("filter_type.xml", ADDON_PATH)
            menu.active_kinds = {rule[0] for rule in rules.values()}
            menu.preferred_kind = focus
            menu.allow_release_groups = bool(group_sources)
            menu.doModal()
            selected_type = menu.selected_type
            del menu
            if selected_type is None or not self._edit_filter(selected_type, group_sources):
                return
            focus = selected_type

    def _edit_filter(self, selected_type, group_sources):
        """Return True only for an explicit Back to the category menu."""
        if selected_type == 'reset':
            self._change_filter('reset')
            return
        if selected_type in ('indexer', 'delivery'):
            total, counts = self._facet_counts('source' if selected_type == 'indexer' else 'type')
            template = _tr(91872, '当前 {} 条')
            def counted(label, n):
                return '{} · {}'.format(label, template.format(n))
        if selected_type == 'delivery':
            active = getattr(self, '_filters', {}).get('type')
            selected = (source_filters.ROUTES.get(active[0], active[1]) if active else None)
            keys = source_facets.delivery_options(self.sources, counts, total, selected)
            items = [counted(_tr(91873, '不限播放方式'), total)] + [
                counted(_tr(DELIVERY[k][0], DELIVERY[k][1]), counts['delivery', k]) for k in keys]
            popup = FilterWindow("filter_items.xml", ADDON_PATH, filter=items)
            popup.active_position = keys.index(selected)+1 if selected in keys else (None if active else 0)
            popup.doModal()
            pos = popup.selected_position
            if pos is None:
                return getattr(popup, 'go_back', False)
            if pos == 0:
                self._change_filter('clear_type')
            elif pos is not None and 1 <= pos <= len(keys):
                self._change_filter('delivery', keys[pos-1])
            return
        if selected_type == 'indexer':
            options = self._library_options()
            from lib.clients import qqdocs_provider
            others = []
            if qqdocs_provider.enabled():
                from bobbi_catalog.collection_labels import headings
                visible = {key for kind, key, name in options if kind == 'library'}
                others = [('library', k, v) for k, v in sorted(headings().items(), key=lambda p:p[1].casefold())
                          if k not in visible]
            options = [('clear_source', None, _tr(91982, '不限源库'))] + options
            active = getattr(self, '_filters', {}).get('source')
            selected = active[:2] if active else ('clear_source', None)
            def pick(rows, more=False, focus=None):
                prefix = {'library': _tr(91983, '源库'), 'station': 'BT',
                          'addon': _tr(91984, '来源插件'), 'indexer': _tr(91985, '来源站点')}
                popup = FilterWindow("filter_items.xml", ADDON_PATH, filter=[
                    counted(' · '.join(filter(None, (prefix.get(kind), label))), total if kind == 'clear_source' else counts[kind, key])
                    for kind, key, label in rows]
                    + ([_tr(91986, '其他腾讯文档源库…')] if more else []))
                popup.active_position = next((i for i, row in enumerate(rows) if row[:2] == selected), None)
                if focus is not None:
                    popup.focus_position = focus
                popup.doModal()
                return popup.selected_position, getattr(popup, 'go_back', False)
            focus = None
            while True:
                position, back = pick(options, bool(others), focus)
                if position is None:
                    return back
                rows = options
                if position == len(options) and others:
                    position, back = pick(others)
                    if back:
                        focus = len(options)
                        continue
                    rows = others
                if position is not None and 0 <= position < len(rows):
                    self._change_filter(*rows[position])
                return

        value_lists = {
            'quality': lambda: source_presenter.unique_source_values(
                self.sources, 'quality', getattr(self, 'item_information', {})
            ),
            'type': lambda: source_presenter.unique_source_values(self.sources, 'type'),
            'provider': lambda: source_presenter.extract_release_groups(group_sources),
            'release_group': lambda: source_presenter.extract_release_groups(group_sources),
            'language': self._get_all_languages,
        }
        axis = source_filters.AXIS.get(selected_type)
        active = getattr(self, '_filters', {}).get(axis)
        if selected_type in source_filters.FLAGS:
            if active and active[0] == selected_type:
                self._change_filter('clear_axis', axis)
            else:
                self._change_filter(selected_type)
        elif selected_type in value_lists:
            items = list(value_lists[selected_type]())
            if not items and not active:
                if selected_type == 'language':
                    notification(translation(90406))
                return
            # Keep the previous choice available when the next title has zero
            # matches. The first row changes just this dimension.
            current = active[1] if active and (active[0] == selected_type or axis == 'group') else None
            if current and axis in ('language', 'group'):
                current = next((v for v in items if v.casefold() == current.casefold()), current)
            if current is not None and current not in items:
                items.append(current)
            labels = [_tr(91989, '全部')]
            broad = selected_type == 'quality' and active and active[0] == 'quality_tab'
            if broad:
                tab = _quality_labels().get(active[1], active[2])
                labels.append(tab + ' · ' + _tr(91989, '全部'))
            popup = FilterWindow("filter_items.xml", ADDON_PATH, filter=labels + items)
            popup.active_position = 1 if broad else items.index(current)+1 if current is not None else 0
            popup.doModal()
            pos = popup.selected_position
            if pos is None:
                return getattr(popup, 'go_back', False)
            if pos == 0:
                self._change_filter('clear_axis', axis)
            elif len(labels) <= pos < len(labels) + len(items):
                self._change_filter(selected_type, items[pos-len(labels)])

    def _apply_source_filter(self, kind, value, sources=None):
        return source_facets.select(self.sources if sources is None else sources, kind, value,
                                    getattr(self, 'item_information', {}))

    def _source_cursor(self):
        """ControlList binds at row zero before Kodi dispatches our queued selectItem."""
        item = self.display_list.getSelectedItem()
        key = item.getProperty('source_key') if item else ''
        position = self.display_list.getSelectedPosition()
        if item and not key and not getattr(self, 'source_session', None):
            # The static picker has no published session key on its ListItems.
            keys = getattr(self, '_rendered_keys', ())
            if 0 <= position < len(keys):
                key = keys[position]
        pending = getattr(self, '_cursor_after_bind', None)
        if pending and (key, position) != pending:
            return pending
        self._cursor_after_bind = None
        return key, position

    def _handle_context_menu_action(self):
        if getattr(self, '_displaced_focus', False):
            self._request_reselection()
            return
        key, self.position = self._source_cursor()
        if not 0 <= self.position < len(self.list_sources):
            return
        if getattr(self, 'source_session', None):
            if not _native_source_matches(key):
                return
            selected_source = self.source_session.inspect(self.source_session.epoch, key)
            if selected_source is None:
                return
        else:
            selected_source = self.list_sources[self.position]

        menu_items = []
        menu_actions = []

        from lib.clients.owned_sources import OwnedFile
        if isinstance(selected_source, OwnedFile):
            # This local selection has no shareable/downloadable URL.
            if xbmcgui.Dialog().select('片库文件', ['播放所选文件']) == 0:
                session = getattr(self, 'source_session', None)
                chosen = session.capture(session.epoch, key) if session else None
                if chosen is not None:
                    self._resolve_item(chosen)
            return

        spec = source_presenter.context_menu_actions(selected_source)
        menu_items = [translation(label_id) for label_id, _ in spec]
        menu_actions = [action_key for _, action_key in spec]
        from lib.portable import offline_115_available
        from bobbi_platform.i18n import tr
        if offline_115_available(self, selected_source):
            menu_items.append(tr(None, '本机 BT 直接播放', 'Play locally via BitTorrent'))
            menu_actions.append('local_bt')

        response = xbmcgui.Dialog().contextmenu(menu_items)
        if response < 0 or response >= len(menu_actions):
            return

        action = menu_actions[response]
        kodilog(
            f"SourceSelect context action selected: action={action}, mode={self.item_information.get('mode')}, query={self.item_information.get('query')}, year={self.item_information.get('year')}"
        )
        if action == "download_to_debrid":
            try:
                self._download_to_debrid(selected_source)
            except Exception as e:
                kodilog(f"SourceSelect _download_to_debrid raised: {e}")
                notification(str(e))
        elif action == "add_to_torrserver":
            self._add_to_torrserver(selected_source)
        elif action == "download_file":
            self._download_file(selected_source)
        elif action == "subtitle_download":
            self._resolve_item(selected_source, is_subtitle_download=True)
        elif action == "pack_select":
            self._resolve_item(selected_source, pack_select=True)
        elif action == "upload_subtitle":
            self._upload_subtitle(selected_source)
        elif action == "local_bt":
            self._resolve_item(selected_source, local_bt=True)

    def _handle_quality_select_action(self):
        quality_list = self.getControl(1300)
        selected_item = quality_list.getSelectedItem()
        if selected_item:
            selected_quality = selected_item.getProperty("quality")
            self._change_filter('quality_tab', selected_quality)

    def _request_reselection(self):
        self._displaced_focus = False
        self.last_error = _RESELECT
        self.setProperty('playback_error', self.last_error)

    def _handle_select_action(self, control_id):
        from lib.portable import selection_current
        pressed, self._pressed_source = getattr(self, '_pressed_source', None), None
        if not selection_current(self):
            self.close()
            return
        key, self.position = self._source_cursor()
        if getattr(self, 'source_session', None):
            session = self.source_session
            selected_source = None
            if (not getattr(self, '_displaced_focus', False)
                    and 0 <= self.position < len(self.list_sources)
                    and (pressed is None or pressed == (session.epoch, key)) and _native_source_matches(key)
                    and key == session.key(self.list_sources[self.position])):
                session.focus(key, self.position)
                selected_source = session.capture(session.epoch, key, collect_siblings=True)
            if selected_source is None:
                self._request_reselection()
                return
        else:
            if not 0 <= self.position < len(self.list_sources):
                return
            selected_source = self.list_sources[self.position]

        # Only an actual selection can start an offline job. Autoplay, scrolling
        # and opening the context menu never exercise this branch.
        offline = False
        playback = {}
        if getattr(self, 'prepared_session', None):
            from lib.portable import _playing_request
            # Pin the old video before the account and 115 readiness calls.
            playback['replace_request'] = _playing_request() or ''
        if getattr(selected_source, 'type', None) == 'Torrent':
            from lib.portable import offline_115_available
            offline = offline_115_available(self, selected_source, selected=True)
        self._resolve_item(selected_source, offline_115=offline, **playback)
        # The enclosing search still owns its original deadline and cancellation
        # on exit. An early manual click must not close the retry list's providers.
        if getattr(self, 'source_session', None) and not self._selection_locked:
            self.source_session.reopen()

    def _share_alternative(self, rows, incremental):
        """Never restore a known broken link ahead of a manual alternative."""
        session = self.source_session
        cards = getattr(self, '_display_rows', {})
        account = getattr(self, '_picker_account', None) or self.item_information.get('_account')
        restored = getattr(self, '_restore_key', None)
        if restored and not (incremental and self._source_interacted):
            old = cards.get(restored)
            if old and old.shareFailure:
                self._restore_key = self._restore_position = None
                self._auto_select_pending = False
                self._revoked_key = restored if old.shareFailure == 'share_revoked' else None
        hint = getattr(session, 'revoked_hint', None)
        if hint and not getattr(self, '_revoked_key', None) and not self._source_interacted:
            # A fresh search may know fewer external IDs than the first visit.
            # Require independent current catalogue evidence of the revocation.
            from bobbi_core.share_failure import recovery_hint
            self._revoked_key = next((key for key, row in cards.items()
                if row.shareFailure == 'share_revoked' and row.shareState
                and recovery_hint(account, row.shareState.get('tuple')) == hint), None)
        failed = cards.get(getattr(self, '_revoked_key', None))
        if not failed or failed.shareFailure != 'share_revoked':
            return None
        alternate = source_presenter.alternate_share(failed, rows, self.item_information, account)
        if alternate is None:
            return None
        from bobbi_core.share_failure import account_scope
        from lib.portable import selection_current
        if account_scope(reader=session.share_reader, timeout=.1) == account and selection_current(self):
            return alternate
        return None

    def _show_playback_error(self, keys):
        # Keep the reason visible alongside actions that are possible in
        # the filtered, capped list. The live picker needs no extra popup.
        message = getattr(self, 'last_error', '')
        failed = getattr(self, '_failed_source', None)
        if failed and message == failed[1]:
            if any(key != failed[0] and not getattr(row, 'shareFailure', '')
                   for key, row in zip(keys, self.list_sources)):
                message += (' · 按上下键选择其他片源，再按确认键尝试' if len(keys) > 1
                            else ' · 请核对新的片源，按确认键尝试')
            elif (self.filter_applied and self.filtered_sources is not None
                  and len(self.sources) > len(self.filtered_sources)):
                message += ' · 可在“已筛选”中重置条件，查看其他片源'
        self.setProperty('playback_error', message)

    def populate_sources_list(self, incremental=False, *, filter_change=False) -> None:
        previous_keys = getattr(self, '_rendered_keys', ()) if incremental else ()
        session = getattr(self, 'source_session', None)
        previous_rows = dict(zip(previous_keys, self.list_sources)) if session and previous_keys else {}
        previous_recommended = getattr(self, '_rendered_recommended_key', None)
        self.list_sources = (
            self.filtered_sources
            if self.filter_applied and self.filtered_sources is not None
            else self.sources
        )
        snapshot_rows = getattr(self, '_display_rows', None) or {}
        # The ranked snapshot already carries the key of every display copy.
        # A click still recomputes identity before the session can capture it.
        bound = {id(row): key for key, row in snapshot_rows.items()}

        def key_for(source):
            return (bound.get(id(source)) or session.key(source)) if session else str(id(source))

        cards = getattr(self, '_rendered_cards', {}) if incremental else {}
        card_values = getattr(self, '_rendered_card_values', {}) if incremental else {}
        if not incremental:
            self._cursor_after_bind = None
            self.display_list.reset()
        # Row zero is already a visible choice once the dialog has focused
        # it, even before the first directional key. A late better score or
        # saved preference may not claim that same OK click.
        focused = False
        if session and incremental and previous_keys and not filter_change:
            with contextlib.suppress(RuntimeError):
                focused = self.getFocusId() == 1000
        if focused:
            self._restore_key = None
        alternate = self._share_alternative(self.list_sources, incremental) if session else None
        if alternate and not focused and (not incremental or not self._source_interacted):
            # Work on the filtered view before its cap. Only the viewer can
            # capture this distinct card; a later navigation always wins.
            self.list_sources = [alternate] + [row for row in self.list_sources if row is not alternate]
            if not incremental or session.focus_key != key_for(alternate):
                self._restore_key = key_for(alternate)
            self._auto_select_pending = False
        selected_key = self._source_cursor()[0] if incremental else getattr(self, '_restore_key', None)
        if focused and not selected_key:
            # The first bind can still be pending when another batch arrives.
            selected_key = previous_keys[0]
        selected_position = previous_keys.index(selected_key) if selected_key in previous_keys else 0
        context = getattr(self, 'item_information', {})
        film_quality = cinema_quality_order(context)
        hold_order = bool(getattr(self, '_source_interacted', False)) and not focused
        if (focused or hold_order) and selected_key in previous_keys and hasattr(session, 'focus'):
            session.focus(selected_key, selected_position)
        if (session and incremental and not focused and not hold_order and not filter_change
                and not selected_position and selected_key != getattr(session, 'focus_key', None)):
            selected_key = None
        pinned_key = None
        if session is not None:
            reserve = selected_key or (getattr(self, '_restore_key', None) if not hold_order else None)
            if focused or len(self.list_sources) > session.limit:
                pinned_key = selected_key
            self.list_sources = source_presenter.apply_display_budget(
                self.list_sources,
                session.limit,
                selected_key=reserve,
                key_for=key_for,
                preserve_selected=bool(reserve),
            )
        keys, desired, removed_positions, reorder, recommended_key = source_presenter.plan_incremental_list_order(
            previous_keys,
            self.list_sources,
            key_for=key_for,
            incremental=incremental,
            hold_order=hold_order,
            pinned_key=pinned_key,
            filter_change=filter_change,
            recommended_key=key_for(alternate) if alternate else getattr(self, '_recommended_key', None),
            filter_applied=self.filter_applied,
            filtered_sources=self.filtered_sources,
        )
        rebound = bool(removed_positions)
        for position in removed_positions:
            removed_key = previous_keys[position]
            cards.pop(removed_key, None)
            card_values.pop(removed_key, None)
        self.list_sources = [desired[key] for key in keys]
        if focused and selected_key and selected_key not in desired:
            # A deduplicated or withdrawn card cannot be pinned. Kodi may
            # send onClick before onAction after the new list has bound.
            self._displaced_focus = True
        elif filter_change:
            self._displaced_focus = False
        if not incremental or getattr(self, '_failed_source', None):
            self._show_playback_error(keys)
        card_fields = getattr(self, '_card_fields', None)
        movie_years = getattr(session, 'movie_years', None)
        aliases = {}
        render_inputs = None
        with contextlib.suppress(Exception):
            aliases = cache.get(STREMIO_ADDON_ALIASES_KEY) or {}
            if session:
                # Aliases can change without a SourceListSession publication.
                render_inputs = deepcopy((context, aliases, movie_years, key_for(alternate) if alternate else None))
        reuse = (render_inputs is not None and render_inputs == getattr(self, '_rendered_filter_inputs', None))
        # A new result outside the visible budget can change tab counts
        # without changing a single projected card.
        unchanged = {key for key in keys if not filter_change
                     and previous_rows.get(key) is desired[key] is snapshot_rows.get(key)}
        if (reuse and incremental and not filter_change and card_fields is not None
                and previous_keys == keys and previous_recommended == recommended_key
                and len(unchanged) == len(keys)):
            return

        previous_chinese = getattr(self, '_chinese_keys', set())
        self._chinese_keys = source_presenter.chinese_candidate_keys(desired, unchanged, previous_chinese)
        if not incremental or len(previous_chinese) != len(self._chinese_keys):
            self.setProperty("chinese_subtitle_count", str(len(self._chinese_keys)) if self._chinese_keys else "")
        if not incremental or len(previous_keys) != len(keys):
            self.setProperty("source_count", str(len(keys)))

        from lib.clients.catalog_providers import provider_for
        menu_items = []
        rendered_recommended = None
        for position, key in enumerate(keys):
            source = desired[key]
            recommended = (key == recommended_key if session else position == 0)
            recommended = recommended and not getattr(source, 'shareFailure', '')
            if recommended:
                rendered_recommended = key
            # The session reuses a display copy only after comparing every
            # field. Recheck BT recommendations and explicit filter changes.
            if (reuse and key in cards and previous_rows.get(key) is source
                    and recommended == (key == previous_recommended)
                    and _plain_addon_card(source, unchanged_torrent=not recommended and key in unchanged)):
                continue
            if key not in cards:
                # Incremental refresh writes to cards already bound to the control.
                cards[key] = xbmcgui.ListItem(label=source.title, offscreen=False)
                menu_items.append(cards[key])
            elif cards[key].getLabel() != source.title:
                cards[key].setLabel(source.title)
            card_props = source_presenter.format_source_card(
                source,
                context=context,
                film_quality=film_quality,
                recommended=recommended,
                alternate=source is alternate,
                aliases=aliases,
                fields=card_fields,
                source_key=key if session else None,
                movie_years=movie_years,
                is_catalog_provider=bool(provider_for(source)),
                translate=_tr,
                provider_color=get_provider_color,
                random_color=get_random_color,
                colored_languages=get_colored_languages,
                size_formatter=bytes_to_human_readable,
                source_status_fn=get_source_status,
                publish_date_fn=extract_publish_date,
                parse_badges_fn=parse_release_badges,
            )
            menu_item = _CardUpdate(cards[key], card_values.setdefault(key, {}), card_fields)
            menu_item.values.update(card_props)
            menu_item.flush()

        # Prepare every card before touching the native order. In particular
        # do not leave an empty list on screen while formatting a replacement.
        if reorder:
            self.display_list.reset()
            menu_items = [cards[key] for key in keys]
        if menu_items:
            self.display_list.addItems(menu_items)
            rebound = True
        if not reorder:
            for position in removed_positions:
                self.display_list.removeItem(position)
        self._rendered_cards, self._rendered_keys = cards, keys
        self._rendered_recommended_key = rendered_recommended
        self._rendered_filter_inputs = render_inputs
        self._rendered_card_values = card_values
        if incremental and rebound:
            if not keys:
                self._cursor_after_bind = None
                return
            # Every bind selects zero. Track even that default until it is
            # confirmed, and queue any retained choice after the last bind.
            position, retained = source_presenter.resolve_cursor_after_rebind(
                keys, selected_key, selected_position, filter_change=filter_change
            )
            self._cursor_after_bind = retained or (keys[position], position)
            if retained or position or filter_change:
                self.display_list.selectItem(position)

    def _refresh_sources_list(self) -> None:
        if not hasattr(self, "display_list"):
            return

        current_position = max(getattr(self, "position", 0), 0)
        self.populate_sources_list()
        if self.list_sources:
            self.set_default_focus(self.display_list, 1000, control_list_reset=True)
            self.display_list.selectItem(min(current_position, len(self.list_sources) - 1))

    def _download_to_debrid(self, selected_source) -> None:
        kodilog("SourceSelect _download_to_debrid entered")
        url, magnet, _ = self._extract_source_details(selected_source)
        info_hash = selected_source.infoHash or ""
        torrent_data = b""

        if not info_hash and magnet:
            info_hash = get_info_hash_from_magnet(magnet).lower()

        if not info_hash and url.startswith("magnet:"):
            info_hash = get_info_hash_from_magnet(url).lower()

        if url:
            kodilog(f"Fetching torrent URL to extract info_hash: {url}")
            torrent_data, magnet_candidate, extracted_hash, torrent_url = get_torrent_data_from_uri(
                url
            )
            if magnet_candidate and not magnet:
                magnet = magnet_candidate
            if extracted_hash and not info_hash:
                info_hash = extracted_hash
            if torrent_url:
                selected_source.url = torrent_url

        if not info_hash and not torrent_data:
            notification(translation(90361))
            return

        debrid_type = add_source_to_debrid(
            info_hash,
            selected_source.debridType,
            torrent_data=torrent_data,
            torrent_name=selected_source.title or self.item_information.get("title", ""),
        )
        if debrid_type:
            kodilog(f"SourceSelect download_to_debrid succeeded via {debrid_type}")
            if info_hash:
                selected_source.infoHash = info_hash
            selected_source.debridType = debrid_type
            selected_source.addedToDebrid = True
            self._refresh_sources_list()

    def _add_to_torrserver(self, selected_source) -> None:
        url, magnet, _ = self._extract_source_details(selected_source)
        title = selected_source.title or self.item_information.get("title", "")
        poster = self.item_information.get("poster", "")

        import json as _json

        metadata = {
            "title": title,
            "mode": self.item_information.get("mode", ""),
            "ids": self.item_information.get("ids", {}),
            "tv_data": self.item_information.get("tv_data", {}),
        }
        data = _json.dumps(metadata)

        from lib.utils.torrent.torrserver_utils import add_source_to_torrserver
        add_source_to_torrserver(
            magnet=magnet,
            url=url,
            info_hash=selected_source.infoHash or "",
            title=title,
            poster=poster,
            data=data,
            category=self.item_information.get("mode"),
        )

    def _download_file(self, selected_source) -> None:
        self.playback_info = self._ensure_playback_info(selected_source)
        if self.playback_info:
            self.playback_info.update(self.item_information)
        else:
            notification(translation(90407))
            return

        try:
            title = (
                self.playback_info.get("title") or self.item_information.get("title") or ""
            ).strip()
            year = self.item_information.get("year", "")
            tv_data = self.playback_info.get("tv_data")
            if isinstance(tv_data, str):
                tv_data = safe_json_loads(tv_data, {})
            tv_data = normalize_tv_data(tv_data)
            if tv_data and tv_data.get("season") and tv_data.get("episode"):
                season = int(tv_data["season"])
                episode = int(tv_data["episode"])
                file_name = f"{title} - {format_season_episode(season, episode)}"
            elif year:
                file_name = f"{title} ({year})"
            else:
                file_name = title

            mode = self.playback_info.get("mode", "movie")
            dest_data = {
                "title": title,
                "mode": "movies" if mode in ("movie", "movies") else mode,
            }
            if tv_data:
                dest_data["tv_data"] = tv_data

            from lib.downloader import get_destination_path

            destination = get_destination_path(dest_data)
            if not destination:
                notification(translation(90407))
                return

            xbmc.executebuiltin(
                action_url_run(
                    "handle_download_file",
                    file_name=file_name,
                    url=self.playback_info["url"],
                    destination=destination,
                )
            )
        except Exception as e:
            kodilog(f"Failed to start download: {e!s}")
            xbmcgui.Dialog().notification(translation(90653), translation(90654) % str(e))

    def _upload_subtitle(self, selected_source) -> None:
        """Show upload subtitle dialog with local/web options."""
        kodilog("[UPLOAD_SUBTITLE] Starting subtitle upload process")
        dialog = xbmcgui.Dialog()
        options = [
            translation(90746),  # Local File
            translation(90747),  # Upload from Browser
        ]
        choice = dialog.select(translation(90744), options)  # Upload Subtitle

        if choice == 0:  # Local file
            self._upload_subtitle_local(selected_source)
        elif choice == 1:  # Web upload
            self._upload_subtitle_from_web(selected_source)

    def _upload_subtitle_local(self, selected_source) -> None:
        """Open file browser to select a local subtitle file and resolve the source with it."""
        initial_session = get_property("bobbi_active_player_session")
        prepared = getattr(self, "prepared_session", None)
        initial_account = prepared.account if prepared is not None else None
        dialog = xbmcgui.Dialog()
        subtitle_file = dialog.browse(
            1, translation(90745), "files", ".srt|.ass|.ssa|.sub|.vtt|.txt"
        )
        if not subtitle_file:
            kodilog("[UPLOAD_SUBTITLE] User cancelled subtitle upload (no file selected)")
            return
        if (
            getattr(self, "_selection_locked", False)
            or get_property("bobbi_active_player_session") != initial_session
            or (
                prepared is not None
                and initial_account is not None
                and not prepared.account_current(initial_account)
            )
        ):
            kodilog("[UPLOAD_SUBTITLE] Ignoring local subtitle after selection/account switch")
            return
        self._resolve_item(
            selected_source,
            local_subtitle_path=subtitle_file,
            local_subtitle_origin="local",
        )

    def _upload_subtitle_from_web(self, selected_source) -> None:
        from lib.services.companion_drop import receive_subtitle
        path = receive_subtitle(self, selected_source)
        if path:
            self._resolve_item(selected_source, local_subtitle_path=path, local_subtitle_origin="phone_upload")

    def _resolve_item(
        self,
        selected_source,
        pack_select: bool = False,
        is_subtitle_download=False,
        local_subtitle_path: Optional[str] = None,
        local_subtitle_origin: str = "local",
        offline_115: bool = False,
        local_bt: bool = False,
        replace_request: Optional[str] = None,
    ) -> None:
        from lib.clients.owned_sources import OwnedFile
        from lib.portable import queue_selected, selection_current

        closed = getattr(self, '_source_closed', None)
        if self._selection_locked or (closed is not None and closed.is_set()) or not selection_current(self):
            return
        session = getattr(self, 'source_session', None)
        self._restore_position = getattr(self, 'position', -1)
        self._restore_key = session.key(selected_source) if session else None
        # Context menus and file browsers can outlive the card they inspected.
        # Capture it again by identity before sending any selection command.
        inspected = session is not None and session.confirmed != self._restore_key
        if inspected:
            selected_source = session.capture(session.epoch, self._restore_key, collect_siblings=True)
            if selected_source is None:
                self.last_error = _RESELECT
                self.setProperty('playback_error', self.last_error)
                return
        if isinstance(selected_source, OwnedFile):
            # Only the original indexed transport can authorize this file.
            if session is None or session.confirmed != self._restore_key:
                return
            self._selection_locked = True
            self._pending_selection = selected_source
            self.close()
            return
        subtitle = {}
        if offline_115:
            subtitle['offline_115'] = True
        if local_bt:
            subtitle['local_bt'] = True
        if local_subtitle_path:
            subtitle = dict(local_subtitle=local_subtitle_path, local_subtitle_origin=local_subtitle_origin)
        queue_selected(self, selected_source, pack_select, is_subtitle_download,
                       replace_request=replace_request, **subtitle)
        if inspected and not self._selection_locked:
            session.reopen()

    def show_resume_dialog(self, playback_percent: float) -> Optional[bool]:
        try:
            resume_window = ResumeDialog(
                "resume_dialog.xml",
                ADDON_PATH,
                resume_percent=playback_percent,
            )
            resume_window.doModal()
            return resume_window.resume
        finally:
            del resume_window

    def _get_all_languages(self):
        return source_presenter.collect_all_languages(self.sources)
