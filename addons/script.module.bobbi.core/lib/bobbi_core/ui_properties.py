"""Typed Window(10000) Home-property registry shared across Bobbi TV addons.

Pure Python contract with zero Kodi/platform/plugin imports. Centralizes the
canonical Window(10000) property names so plugin, platform, skin, and core
modules reference one typed source of truth without typo drift.
"""
from __future__ import annotations
from .rail_properties import RailProperties
import json
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Iterable, Mapping, NamedTuple, Optional, Tuple


class HomePropertyKey(NamedTuple):
    """Metadata descriptor for a canonical Window(10000) property."""

    name: str
    domain: str
    transient: bool = False
    is_prefix: bool = False
    description: str = ""

    def child(self, suffix: str) -> str:
        if not self.is_prefix:
            raise ValueError(f"Property key {self.name!r} is not a prefix")
        return f"{self.name}{suffix}"


class GlassProperties:
    """Liquid Glass renderer state and surface coordination keys."""

    DRAW_MODE = "Bobbi.Glass.DrawMode"
    LIVE_SURFACE = "Bobbi.Glass.LiveSurface"
    OBSERVER = "Bobbi.Glass.Observer"
    REQUESTED = "Bobbi.Glass.Requested"
    STATE = "Bobbi.Glass.State"
    STATE_LABEL = "Bobbi.Glass.StateLabel"


class EmbyProperties:
    """Emby dynamic directory, active source, and resume handoff keys."""

    ACTIVE_SOURCE = "Bobbi.Emby.ActiveSource"
    AUTHORITY = "Bobbi.Emby.Authority"
    FAVORITE = "Bobbi.Emby.Favorite"
    FOLDER_TICKET = "Bobbi.Emby.FolderTicket"
    RESUME_SECONDS = "Bobbi.Emby.ResumeSeconds"
    SOURCE_ID = "Bobbi.Emby.SourceId"
    SOURCE_NAME = "Bobbi.Emby.SourceName"
    VISIT = "Bobbi.EmbyVisit"


class PlaybackProperties:
    """Playback session handoff, presentation, cancellation, and track-state keys."""

    ACTIVE_SESSION = "bobbi_active_player_session"
    SELECTION = "bobbi_cinema_selection"
    CANCEL = "bobbi_cinema_cancel"
    PROGRESS = "bobbi_cinema_progress"
    PREPARATION_TARGET = "bobbi_cinema_preparation_target"
    TARGET = "bobbi_cinema_target"
    TERMINAL = "bobbi_cinema_terminal"
    STARTED = "bobbi_cinema_started"
    HANDOFF = "bobbi_cinema_handoff"
    PRESENTATION_STATUS = "bobbi_cinema_presentation_status"
    NEXT_DIALOG_ACTION = "bobbi_next_dialog_action"
    CONSECUTIVE_AUTOPLAYS = "bobbi_consecutive_autoplays"
    TRAKT_IDS = "script.trakt.ids"
    PORTABLE_SELECTION = "bobbi.portable_selection"
    STANDARD_REQUEST = "bobbi.standard.request"
    STANDARD_SUBTITLE = "bobbi.standard.subtitle"
    AUDIO_STATE = "AM6B.AudioState"
    SUBTITLE_STATE = "AM6B.SubtitleState"
    SUBTITLE_STATE_OWNER = "AM6B.SubtitleStateOwner"
    PLAYBACK_STATE_OWNER = "AM6B.PlaybackStateOwner"
    RESOLVER_TOKEN = "AM6B.ResolverToken"
    LOADING_PRESENTER = "BobbiLoadingPresenter"

    # Session labels/actions that must NEVER fall back to or write into
    # persistent SQLite cache (kept in sync with lib.utils.kodi.utils).
    TRANSIENT: FrozenSet[str] = frozenset(
        {
            ACTIVE_SESSION,
            SELECTION,
            NEXT_DIALOG_ACTION,
            TERMINAL,
            TRAKT_IDS,
            STARTED,
            HANDOFF,
            PRESENTATION_STATUS,
        }
    )


class OsdProperties:
    """Video OSD stream panels and next-episode overlay state keys."""

    RESIDENT = "Bobbi.OSD.Resident"
    MODE = "Bobbi.OSD.Mode"
    STREAM_PANEL = "Bobbi.OSD.StreamPanel"
    NEXT_STREAM_PANEL = "Bobbi.OSD.NextStreamPanel"
    STREAM_PANEL_READ = "Bobbi.OSD.StreamPanelRead"
    FAILED_STREAM_PANEL = "Bobbi.OSD.FailedStreamPanel"
    TAP_SCOPE = "Bobbi.OSD.TapScope"
    TRANSPORT_SCOPE = "Bobbi.OSD.TransportScope"
    DECISION_SCOPE = "Bobbi.OSD.DecisionScope"
    NEXT_SCOPE = "Bobbi.OSD.NextScope"
    STOCK = "Bobbi.OSD.Stock"
    VERSIONS = "Bobbi.OSD.Versions"
    CHAPTERS = "Bobbi.OSD.Chapters"
    MARKERS = "Bobbi.OSD.Markers"
    INTRO_START = "Bobbi.OSD.IntroStart"
    INTRO_END = "Bobbi.OSD.IntroEnd"
    AUDIO_BADGE = "Bobbi.OSD.AudioBadge"
    PROCESS_AUDIO_BADGE = "Bobbi.OSD.ProcessAudioBadge"
    SOURCE_AUDIO = "Bobbi.OSD.SourceAudio"
    DV_CONFIG = "Bobbi.OSD.DVConfig"
    STATIC_LIGHT = "Bobbi.OSD.StaticLight"
    HDMI_SIGNAL = "Bobbi.OSD.HDMISignal"
    CAST_ART = "Bobbi.OSD.CastArt."
    STREAM_VIEW = "Bobbi.OSD.StreamView"
    STREAM_STATUS = "Bobbi.OSD.StreamStatus"
    STREAM_ROWS = "Bobbi.OSD.Row."
    STREAM_PAGED = "Bobbi.OSD.StreamPaged"
    STREAM_FILTERED = "Bobbi.OSD.StreamFiltered"
    PREPARING = "Bobbi.OSD.Preparing"
    PREVIOUS_EPISODE = "Bobbi.OSD.PreviousEpisode"
    NEXT_EPISODE = "Bobbi.OSD.NextEpisode"
    EPISODE_STATUS = "Bobbi.OSD.EpisodeStatus"
    NEXT_PREFIX = "Bobbi.Next."
    NEXT_ADAPTER = "Bobbi.Next.Adapter"
    NEXT_LABEL = "Bobbi.Next.Label"
    NEXT_REVISION = "Bobbi.Next.Revision"
    NEXT_STATE = "Bobbi.Next.State"
    NEXT_CARD = "Bobbi.Next.Card"
    NEXT_CHOICE = "Bobbi.Next.Choice"


class SearchProperties:
    """Search state, query revision, and picker return-anchor keys."""

    SOURCE = "Bobbi.Search.Source"
    STATE = "Bobbi.Search.State"
    REV = "Bobbi.SearchRev"
    SCOPE = "Bobbi.SearchScope"
    SITE = "Bobbi.SearchSite"
    SEARCH_SOURCE = "Bobbi.SearchSource"
    TERM = "Bobbi.SearchTerm"
    LAST_MULTI = "bobbitv.search.last.multi"
    SOURCE_ANCHOR_ACTIVE = "bobbi.source_anchor.active"
    SOURCE_ANCHOR_TOKEN = "AM6B.SourceAnchorToken"


class SettingsProperties:
    """Settings snapshots, saved view keys, host capabilities, and L1 cache keys."""

    SNAPSHOT = "bobbi.settings"
    SETTING_PREFIX = "bobbi.setting."
    VIEW_PREFIX = "bobbi."
    UI_SOUND_VOLUME = "Bobbi.UISoundVolume"
    HOST_SUPPORTS_VS10 = "Bobbi.Host.SupportsVS10"
    CACHE_L1_SLOT_INFIX = "_L1_V304_"
    CACHE_L1_GEN_SUFFIX = "_GEN_V304_"
    CACHE_L1_INDEX_SUFFIX = "_KEY_INDEX_"

    @classmethod
    def setting_key(cls, setting_id: str) -> str:
        return f"{cls.SETTING_PREFIX}{setting_id}"

    @classmethod
    def view_key(cls, view_name: str) -> str:
        return f"{cls.VIEW_PREFIX}{view_name}"

    @classmethod
    def cache_l1_slot_key(cls, database_prefix: str, slot: int) -> str:
        return f"{database_prefix}{cls.CACHE_L1_SLOT_INFIX}{slot}"

    @classmethod
    def cache_l1_gen_key(cls, database_prefix: str) -> str:
        return f"{database_prefix}{cls.CACHE_L1_GEN_SUFFIX}"

    @classmethod
    def cache_l1_index_key(cls, database_prefix: str) -> str:
        return f"{database_prefix}{cls.CACHE_L1_INDEX_SUFFIX}"


class NavigationProperties:
    """Directory cancellation, focus handoff, detail routing, and custom section keys."""

    CANCEL_READ = "Bobbi.CancelRead"
    FIRST_CARD = "Bobbi.FirstCard"
    CARD_HANDLED = "Bobbi.CardHandled"
    DETAIL_TARGET = "Bobbi.Detail.Target"
    PENDING_GRID = "Bobbi.PendingGrid"
    SOURCE_VISIT = "Bobbi.SourceVisit"
    AM6B_HUB = "AM6BHub"
    LIBRARY_LOCATION = "Bobbi.Library.Location"
    CUSTOM_SECTION = "Bobbi.CustomSection"
    CUSTOM_TITLE = "Bobbi.CustomTitle"
    CUSTOM_PARENT = "Bobbi.CustomParent"
    CUSTOM_CHILDREN = "Bobbi.CustomChildren"
    CUSTOM_SELECTED = "Bobbi.CustomSelected"
    CUSTOM_SLOT = "Bobbi.CustomSlot"


class ServiceProperties:
    """Background service coordination, update notices, and installer refresh keys."""

    PAUSE_SERVICES = "bobbi.pause_services"
    UPDATE_CURRENT_SEQ = "Bobbi.Update.CurrentSeq"
    AUTO_UPDATE_ENABLED = "Bobbi.AutoUpdate.Enabled"
    AUTO_UPDATE_LABEL = "Bobbi.AutoUpdate.Label"
    INSTALL_REFRESH_PREFIX = "bobbi.install.refresh."

    @classmethod
    def install_refresh_key(cls, name: str) -> str:
        return f"{cls.INSTALL_REFRESH_PREFIX}{name}"


_ALL_DESCRIPTORS: Tuple[HomePropertyKey, ...] = (
    # Glass
    HomePropertyKey(GlassProperties.DRAW_MODE, "glass", transient=True, description="Liquid Glass renderer draw mode"),
    HomePropertyKey(GlassProperties.LIVE_SURFACE, "glass", transient=True, description="Liquid Glass live backdrop capture state"),
    HomePropertyKey(GlassProperties.OBSERVER, "glass", transient=True, description="Liquid Glass observer status"),
    HomePropertyKey(GlassProperties.REQUESTED, "glass", transient=True, description="Active skin requests glass"),
    HomePropertyKey(GlassProperties.STATE, "glass", transient=True, description="Liquid Glass runtime state"),
    HomePropertyKey(GlassProperties.STATE_LABEL, "glass", transient=True, description="Liquid Glass localized state label"),
    # Rail
    HomePropertyKey(RailProperties.READY, "rail", transient=True, description="Home providers released for this visit: local or all"),
    HomePropertyKey(RailProperties.PUBLIC_VISIT, "rail", transient=True, description="Public artwork visit"),
    HomePropertyKey(RailProperties.PUBLIC_PREFIX, "rail", transient=True, is_prefix=True, description="Public shelf display fields"),
    HomePropertyKey(RailProperties.STATE, "rail", transient=True, description="Active rail loading/error state"),
    HomePropertyKey(RailProperties.REASON, "rail", transient=True, description="Active rail status reason"),
    HomePropertyKey(RailProperties.REVISION, "rail", transient=True, description="Active rail revision marker"),
    HomePropertyKey(RailProperties.SCOPE, "rail", transient=True, description="Active rail account/profile scope"),
    HomePropertyKey(RailProperties.REVISION_PREFIX, "rail", transient=True, is_prefix=True, description="Per-rail revision counter prefix"),
    HomePropertyKey(RailProperties.SCOPE_PREFIX, "rail", transient=True, is_prefix=True, description="Per-rail scope prefix"),
    HomePropertyKey(RailProperties.ACCOUNT_PREFIX, "rail", transient=True, is_prefix=True, description="Per-rail account prefix"),
    HomePropertyKey(RailProperties.CATALOG_RAIL_PREFIX, "rail", transient=True, is_prefix=True, description="Personal catalog rail prefix"),
    HomePropertyKey(RailProperties.RAIL, "rail", transient=True, description="Focused home rail identifier"),
    HomePropertyKey(RailProperties.SECTION, "rail", transient=True, description="Focused home section identifier"),
    HomePropertyKey(RailProperties.PERSONAL_TAB, "rail", transient=True, description="Selected personal hub tab"),
    # Emby
    HomePropertyKey(EmbyProperties.ACTIVE_SOURCE, "emby", transient=True, description="Active Emby source identifier"),
    HomePropertyKey(EmbyProperties.AUTHORITY, "emby", transient=True, description="Emby authority metadata"),
    HomePropertyKey(EmbyProperties.FAVORITE, "emby", transient=True, description="Emby favorite state"),
    HomePropertyKey(EmbyProperties.FOLDER_TICKET, "emby", transient=True, description="Emby folder continuation ticket"),
    HomePropertyKey(EmbyProperties.RESUME_SECONDS, "emby", transient=True, description="Emby item resume offset seconds"),
    HomePropertyKey(EmbyProperties.SOURCE_ID, "emby", transient=True, description="Emby source ID"),
    HomePropertyKey(EmbyProperties.SOURCE_NAME, "emby", transient=True, description="Emby source display name"),
    HomePropertyKey(EmbyProperties.VISIT, "emby", transient=True, description="Active Emby directory visit marker"),
    # Playback
    HomePropertyKey(PlaybackProperties.ACTIVE_SESSION, "playback", transient=True, description="Active cinema playback request ID"),
    HomePropertyKey(PlaybackProperties.SELECTION, "playback", transient=True, description="Selected source metadata for playback handoff"),
    HomePropertyKey(PlaybackProperties.CANCEL, "playback", transient=True, description="Playback cancellation signal for active request"),
    HomePropertyKey(PlaybackProperties.PROGRESS, "playback", transient=True, description="BT/stream resolver progress JSON payload"),
    HomePropertyKey(PlaybackProperties.PREPARATION_TARGET, "playback", transient=True, description="Auto-verified BT file target for cloud preparation"),
    HomePropertyKey(PlaybackProperties.TARGET, "playback", transient=True, description="Final resolved playback target payload"),
    HomePropertyKey(PlaybackProperties.TERMINAL, "playback", transient=True, description="Playback terminal event notification"),
    HomePropertyKey(PlaybackProperties.STARTED, "playback", transient=True, description="Playback AV-started label"),
    HomePropertyKey(PlaybackProperties.HANDOFF, "playback", transient=True, description="Playback handoff status label"),
    HomePropertyKey(PlaybackProperties.PRESENTATION_STATUS, "playback", transient=True, description="Playback presentation status label"),
    HomePropertyKey(PlaybackProperties.NEXT_DIALOG_ACTION, "playback", transient=True, description="Play-next dialog user decision"),
    HomePropertyKey(PlaybackProperties.CONSECUTIVE_AUTOPLAYS, "playback", transient=True, description="Consecutive autoplay counter"),
    HomePropertyKey(PlaybackProperties.TRAKT_IDS, "playback", transient=True, description="Active media IDs for Trakt scrobbler"),
    HomePropertyKey(PlaybackProperties.PORTABLE_SELECTION, "playback", transient=True, description="Portable playback selection payload"),
    HomePropertyKey(PlaybackProperties.STANDARD_REQUEST, "playback", transient=True, description="Standard playback active request"),
    HomePropertyKey(PlaybackProperties.STANDARD_SUBTITLE, "playback", transient=True, description="Standard playback subtitle state"),
    HomePropertyKey(PlaybackProperties.AUDIO_STATE, "playback", transient=True, description="Active audio stream OSD label"),
    HomePropertyKey(PlaybackProperties.SUBTITLE_STATE, "playback", transient=True, description="Active subtitle stream OSD label"),
    HomePropertyKey(PlaybackProperties.SUBTITLE_STATE_OWNER, "playback", transient=True, description="Owner token for subtitle state property"),
    HomePropertyKey(PlaybackProperties.PLAYBACK_STATE_OWNER, "playback", transient=True, description="Owner token for playback state property"),
    HomePropertyKey(PlaybackProperties.RESOLVER_TOKEN, "playback", transient=True, description="Active resolver window token"),
    HomePropertyKey(PlaybackProperties.LOADING_PRESENTER, "playback", transient=True, description="Active loading presenter identifier"),
    # OSD
    HomePropertyKey(OsdProperties.RESIDENT, "osd", transient=True, description="Resident OSD service readiness marker"),
    HomePropertyKey(OsdProperties.MODE, "osd", transient=True, description="OSD stream panel mode"),
    HomePropertyKey(OsdProperties.STREAM_PANEL, "osd", transient=True, description="Active OSD stream panel status"),
    HomePropertyKey(OsdProperties.NEXT_STREAM_PANEL, "osd", transient=True, description="Queued next OSD stream panel"),
    HomePropertyKey(OsdProperties.STREAM_PANEL_READ, "osd", transient=True, description="OSD stream panel read completion flag"),
    HomePropertyKey(OsdProperties.FAILED_STREAM_PANEL, "osd", transient=True, description="OSD stream panel failure flag"),
    HomePropertyKey(OsdProperties.TAP_SCOPE, "osd", transient=True, description="OSD tap scope token"),
    HomePropertyKey(OsdProperties.TRANSPORT_SCOPE, "osd", transient=True, description="Visit claimed by the opening transport row"),
    HomePropertyKey(OsdProperties.DECISION_SCOPE, "osd", transient=True, description="OSD episode choice for this visit and seek"),
    HomePropertyKey(OsdProperties.NEXT_SCOPE, "osd", transient=True, description="One-use token for the next OSD visit"),
    HomePropertyKey(OsdProperties.STOCK, "osd", transient=True, description="Stock playback owner lease"),
    HomePropertyKey(OsdProperties.VERSIONS, "osd", transient=True, description="Number of versions supplied for this item"),
    HomePropertyKey(OsdProperties.CHAPTERS, "osd", transient=True, description="Chapter end percentages"),
    HomePropertyKey(OsdProperties.MARKERS, "osd", transient=True, description="Intro and credits ranges"),
    HomePropertyKey(OsdProperties.INTRO_START, "osd", transient=True, description="Intro start in seconds"),
    HomePropertyKey(OsdProperties.INTRO_END, "osd", transient=True, description="Intro end in seconds"),
    HomePropertyKey(OsdProperties.AUDIO_BADGE, "osd", transient=True, description="Current audio track format"),
    HomePropertyKey(OsdProperties.PROCESS_AUDIO_BADGE, "osd", transient=True, description="Selected track format in process info"),
    HomePropertyKey(OsdProperties.SOURCE_AUDIO, "osd", transient=True, description="Formats available on this file"),
    HomePropertyKey(OsdProperties.DV_CONFIG, "osd", transient=True, description="Verified HEVC Dolby configuration"),
    HomePropertyKey(OsdProperties.STATIC_LIGHT, "osd", transient=True, description="File MaxCLL and MaxFALL in nits"),
    HomePropertyKey(OsdProperties.HDMI_SIGNAL, "osd", transient=True, description="HDMI EOTF at process dialog open"),
    HomePropertyKey(OsdProperties.CAST_ART, "osd", transient=True, is_prefix=True, description="Cached cast portraits for the current video"),
    HomePropertyKey(OsdProperties.STREAM_VIEW, "osd", transient=True, description="Current track page token"),
    HomePropertyKey(OsdProperties.STREAM_STATUS, "osd", transient=True, description="Track page count or empty status"),
    HomePropertyKey(OsdProperties.STREAM_ROWS, "osd", transient=True, is_prefix=True, description="Visible track captions"),
    HomePropertyKey(OsdProperties.STREAM_PAGED, "osd", transient=True, description="More track pages are available"),
    HomePropertyKey(OsdProperties.STREAM_FILTERED, "osd", transient=True, description="Active track filter"),
    HomePropertyKey(OsdProperties.PREPARING, "osd", transient=True, description="Preparing a different file version"),
    HomePropertyKey(OsdProperties.NEXT_PREFIX, "osd", transient=True, is_prefix=True, description="Next-episode summary property prefix"),
    HomePropertyKey(OsdProperties.NEXT_ADAPTER, "osd", transient=True, description="Next-episode summary adapter name"),
    HomePropertyKey(OsdProperties.NEXT_LABEL, "osd", transient=True, description="Next-episode OSD display label"),
    HomePropertyKey(OsdProperties.NEXT_REVISION, "osd", transient=True, description="Next-episode summary revision"),
    HomePropertyKey(OsdProperties.NEXT_STATE, "osd", transient=True, description="Next-episode availability state"),
    HomePropertyKey(OsdProperties.NEXT_CARD, "osd", transient=True, description="Fullscreen next-episode notice or countdown"),
    HomePropertyKey(OsdProperties.NEXT_CHOICE, "osd", transient=True, description="Current episode's autoplay choice"),
    # Search
    HomePropertyKey(SearchProperties.SOURCE, "search", transient=True, description="Active search source filter"),
    HomePropertyKey(SearchProperties.STATE, "search", transient=True, description="Active search status state"),
    HomePropertyKey(SearchProperties.REV, "search", transient=True, description="T4 search revision token"),
    HomePropertyKey(SearchProperties.SCOPE, "search", transient=True, description="T4 search scope"),
    HomePropertyKey(SearchProperties.SITE, "search", transient=True, description="T4 search site filter"),
    HomePropertyKey(SearchProperties.SEARCH_SOURCE, "search", transient=True, description="T4 search source identifier"),
    HomePropertyKey(SearchProperties.TERM, "search", transient=True, description="T4 search query term"),
    HomePropertyKey(SearchProperties.LAST_MULTI, "search", transient=False, description="Last multi-search query"),
    HomePropertyKey(SearchProperties.SOURCE_ANCHOR_ACTIVE, "search", transient=True, description="Source picker return anchor active flag"),
    HomePropertyKey(SearchProperties.SOURCE_ANCHOR_TOKEN, "search", transient=True, description="Source picker return anchor token"),
    # Settings & Cache
    HomePropertyKey(SettingsProperties.SNAPSHOT, "settings", transient=True, description="Serialized addon settings JSON snapshot"),
    HomePropertyKey(SettingsProperties.SETTING_PREFIX, "settings", transient=True, is_prefix=True, description="Per-setting Window property prefix"),
    HomePropertyKey(SettingsProperties.VIEW_PREFIX, "settings", transient=False, is_prefix=True, description="Saved Kodi section view property prefix"),
    HomePropertyKey(SettingsProperties.UI_SOUND_VOLUME, "settings", transient=True, description="UI navigation sound volume"),
    HomePropertyKey(SettingsProperties.HOST_SUPPORTS_VS10, "settings", transient=True, description="CoreELEC host Dolby Vision VS10 capability"),
    # Navigation
    HomePropertyKey(NavigationProperties.CANCEL_READ, "navigation", transient=True, description="Active directory read cancellation flag"),
    HomePropertyKey(NavigationProperties.FIRST_CARD, "navigation", transient=True, description="First focusable card key after directory load"),
    HomePropertyKey(NavigationProperties.CARD_HANDLED, "navigation", transient=True, description="Personal hub card activation latch"),
    HomePropertyKey(NavigationProperties.DETAIL_TARGET, "navigation", transient=True, description="Detail dialog target payload"),
    HomePropertyKey(NavigationProperties.PENDING_GRID, "navigation", transient=True, description="Deferred grid focus target"),
    HomePropertyKey(NavigationProperties.SOURCE_VISIT, "navigation", transient=True, description="Active source list visit marker"),
    HomePropertyKey(NavigationProperties.AM6B_HUB, "navigation", transient=True, description="AM6B streaming hub active marker"),
    HomePropertyKey(NavigationProperties.LIBRARY_LOCATION, "navigation", transient=True, description="Current library directory location"),
    HomePropertyKey(NavigationProperties.CUSTOM_SECTION, "navigation", transient=True, description="Custom home section identifier"),
    HomePropertyKey(NavigationProperties.CUSTOM_TITLE, "navigation", transient=True, description="Custom home section title"),
    HomePropertyKey(NavigationProperties.CUSTOM_PARENT, "navigation", transient=True, description="Custom home section parent"),
    HomePropertyKey(NavigationProperties.CUSTOM_CHILDREN, "navigation", transient=True, description="Custom home section children"),
    HomePropertyKey(NavigationProperties.CUSTOM_SELECTED, "navigation", transient=True, description="Custom home section selected item"),
    HomePropertyKey(NavigationProperties.CUSTOM_SLOT, "navigation", transient=True, description="Custom home section slot index"),
    # Service / Updates
    HomePropertyKey(ServiceProperties.PAUSE_SERVICES, "service", transient=True, description="Pause background sync/refresh services flag"),
    HomePropertyKey(ServiceProperties.UPDATE_CURRENT_SEQ, "service", transient=True, description="Installed CE update sequence number"),
    HomePropertyKey(ServiceProperties.AUTO_UPDATE_ENABLED, "service", transient=True, description="Auto-update toggle state"),
    HomePropertyKey(ServiceProperties.AUTO_UPDATE_LABEL, "service", transient=True, description="Localized auto-update status label"),
    HomePropertyKey(ServiceProperties.INSTALL_REFRESH_PREFIX, "service", transient=True, is_prefix=True, description="Installer refresh latch prefix"),
)

_BY_NAME: Dict[str, HomePropertyKey] = {}
for _descriptor in _ALL_DESCRIPTORS:
    if _descriptor.name in _BY_NAME:
        raise ValueError(f"Duplicate HomePropertyKey registration: {_descriptor.name!r}")
    _BY_NAME[_descriptor.name] = _descriptor

REGISTRY: Mapping[str, HomePropertyKey] = MappingProxyType(_BY_NAME)
_PREFIX_DESCRIPTORS: Tuple[HomePropertyKey, ...] = tuple(
    sorted(
        (d for d in _ALL_DESCRIPTORS if d.is_prefix),
        key=lambda d: len(d.name),
        reverse=True,
    )
)


def all_keys() -> Tuple[HomePropertyKey, ...]:
    """Return every registered Home-window property descriptor."""
    return _ALL_DESCRIPTORS


def keys_in_domain(domain: str) -> Tuple[HomePropertyKey, ...]:
    """Return all registered descriptors belonging to ``domain``."""
    return tuple(d for d in _ALL_DESCRIPTORS if d.domain == domain)


def lookup(key: str) -> Optional[HomePropertyKey]:
    """Resolve an exact key or longest matching prefix descriptor."""
    if not isinstance(key, str) or not key:
        return None
    exact = _BY_NAME.get(key)
    if exact is not None:
        return exact
    for descriptor in _PREFIX_DESCRIPTORS:
        if key.startswith(descriptor.name):
            return descriptor
    return None


def is_transient_playback(key: str) -> bool:
    """Return True if ``key`` must never fall back to persistent cache."""
    return key in PlaybackProperties.TRANSIENT


class HomePropertyStore:
    """Typed pure-Python adapter over a Kodi Home-window object.

    Callers inject ``xbmcgui.Window(10000)`` (or an in-memory fake in tests).
    """

    def __init__(self, window: Any):
        self._window = window

    def get(self, key: str, default: str = "") -> str:
        value = self._window.getProperty(key)
        return value if value else default

    def set(self, key: str, value: Any) -> None:
        self._window.setProperty(key, "" if value is None else str(value))

    def clear(self, key: str) -> None:
        self._window.clearProperty(key)

    def clear_many(self, keys: Iterable[str]) -> None:
        for key in keys:
            self._window.clearProperty(key)

    def get_bool(self, key: str) -> bool:
        return self.get(key).strip().lower() in ("1", "true", "yes", "on")

    def set_bool(self, key: str, value: bool) -> None:
        self.set(key, "true" if value else "")

    def get_json(self, key: str, default: Any = None) -> Any:
        raw = self.get(key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return default

    def set_json(self, key: str, value: Any) -> None:
        self.set(key, json.dumps(value, separators=(",", ":")))
