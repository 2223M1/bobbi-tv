"""UI-only local metadata rows. Never mistake this preview for ready resources."""
import json
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlencode, urlsplit


ROWS = {"weekly": "本周值得看", "anime": "热门番剧", "movies": "热门电影", "series": "热门剧集", "anime_movies": "热门动漫电影"}
_ROW_IDS = {
    "weekly": (91189, "本周值得看", "Worth Watching This Week"),
    "anime": (91190, "热门番剧", "Popular Anime"),
    "movies": (91191, "热门电影", "Popular Movies"),
    "series": (91192, "热门剧集", "Popular Series"),
    "anime_movies": (91193, "热门动漫电影", "Popular Anime Movies"),
}
_SEARCH_HEADING_IDS = {
    'multi': (91194, '搜索影视', 'Search Movies & TV'),
    'tv': (91195, '搜索电视剧', 'Search TV Series'),
    'movie': (91196, '搜索电影', 'Search Movies'),
    'anime_tv': (91197, '搜索动漫', 'Search Anime'),
    'anime_movie': (91198, '搜索动漫电影', 'Search Anime Movies'),
}


def _tr(po_id, zh_text, en_text):
    try:
        from lib.utils.kodi import utils as kodi_utils
        translate = getattr(kodi_utils, 'translation', None)
        if callable(translate):
            val = translate(po_id)
            if isinstance(val, str) and val and val != str(po_id):
                return val
    except Exception:
        pass
    try:
        from bobbi_platform.i18n import tr
        return tr(po_id, zh_text, en_text, addon_id='plugin.video.bobbi')
    except Exception:
        return zh_text


def catalog_playable_property():
    # Source-picker actions never fulfill a Kodi media resolver callback.
    # This is a route contract, not a skin-specific presentation setting.
    return 'false'


def is_ui_action():
    try:
        return int(sys.argv[1]) < 0
    except (IndexError, TypeError, ValueError):
        return False


def search_prompt(params):
    import xbmc
    section = params.get('section', 'multi')
    if section not in _SEARCH_HEADING_IDS:
        return
    from lib.utils.kodi.utils import get_property, set_property
    memory_key = 'bobbitv.search.last.' + section
    previous = get_property(memory_key) or ''
    initial = params.get('query', previous)
    if not isinstance(initial, str):
        initial = previous if isinstance(previous, str) else ''
    heading = _tr(*_SEARCH_HEADING_IDS[section])
    keyboard = xbmc.Keyboard(initial, heading)
    keyboard.doModal()
    query = str(keyboard.getText() or '').strip() if keyboard.isConfirmed() else ''
    if query:
        import xbmcgui
        if section == 'multi':
            from lib.cinema.search_groups import query_text
            if not query_text(query):
                xbmcgui.Dialog().ok(heading, _tr(91939, '请输入 1 至 120 个可显示字符。', 'Enter between 1 and 120 printable characters.'))
                return
            target = {'action':'bobbi_search_groups', 'query':query}
        else:
            target = {'action':'am6b_streaming_search', 'section':section, 'query':query, 'page':1}
        set_property(memory_key, query)
        xbmcgui.Window(10000).setProperty('BobbiSection', 'search')
        url = 'plugin://plugin.video.bobbi/?' + urlencode(target)
        if xbmc.getCondVisibility('Window.IsActive(videos)'):
            xbmc.executebuiltin('Container.Update("' + url + '")')
        else:
            xbmc.executebuiltin('ActivateWindow(Videos,"' + url + '",return)')


def load_preview(path):
    path = Path(path)
    if path.stat().st_size > 512 * 1024:
        raise ValueError("UI snapshot budget")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or data.get("status") != "CATALOG_UI_PREVIEW_NOT_READY_RECOMMENDATIONS":
        raise ValueError("Explicit preview contract required")
    if set(data.get("rows", {})) != set(ROWS):
        raise ValueError("Five bounded preview rows required")
    for rows in data["rows"].values():
        if not isinstance(rows, list) or len(rows) > 8:
            raise ValueError("Eight-item row limit")
        for item in rows:
            url = urlsplit(item["file"])
            if url.scheme != "plugin" or url.netloc != "plugin.video.bobbi" or parse_qs(url.query).get("action") != ["am6b_open_streaming_item"]:
                raise ValueError("Preview cannot open files or a player")
    return data


def handle(params):
    import xbmcgui
    import xbmcplugin
    handle_id = int(sys.argv[1])
    section = params.get("section", "weekly")
    if section not in ROWS:
        raise ValueError("Unknown presentation row")
    path = Path(__file__).resolve().parents[2] / "resources/cinema/ui-catalog-preview.json"
    try:
        data = load_preview(path)
        items = []
        for entry in data["rows"][section]:
            label = re.sub(r"\[/?(?:COLOR[^\]]*|B|I|UPPERCASE)\]", "", entry.get("label", ""), flags=re.I)
            title = entry.get("title") or label
            item = xbmcgui.ListItem(label=title, label2=entry.get("originaltitle", ""))
            item.setInfo("video", {key: entry[key] for key in ("title", "originaltitle", "year", "genre", "plot") if key in entry})
            item.setArt(entry.get("art", {}))
            item.setProperty("Bobbi.Preview", "true")
            item.setProperty("Bobbi.SnapshotDate", data["captured_at"][:10])
            plot = re.sub(r"\s+", " ", entry.get("plot", "")).strip()
            item.setProperty("Bobbi.ShortPlot", plot[:90].rstrip("，,。 ") + "…" if len(plot) > 90 else plot)
            item.setContentLookup(False)
            # Follow the catalog's folder/playable semantics and actual route;
            # no ready-resource claim, guessed media or second play entry point.
            folder = entry.get("filetype") == "directory"
            item.setProperty("IsPlayable", "false" if folder else catalog_playable_property())
            route = parse_qs(urlsplit(entry['file']).query)
            if folder and route.get('mode') == ['tv']:
                from lib.clients.tmdb.season_cards import apply
                apply(item, (route.get('id') or [''])[0], title)
            items.append((entry["file"], item, folder))
        xbmcplugin.setContent(handle_id, "movies")
        xbmcplugin.setPluginCategory(handle_id, _tr(*_ROW_IDS[section]) + _tr(91199, " · 片单预览", " · Preview"))
        xbmcplugin.addDirectoryItems(handle_id, items)
        xbmcplugin.endOfDirectory(handle_id, cacheToDisc=False)
        from lib.clients.tmdb.season_cards import enqueue_directory
        enqueue_directory(items, home=True)
    except (OSError, ValueError, KeyError):
        xbmcplugin.endOfDirectory(handle_id, succeeded=True, cacheToDisc=False)
