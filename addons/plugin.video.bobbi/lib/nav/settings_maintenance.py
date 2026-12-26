"""Settings, view choosers, downloads and confirmed maintenance actions."""
from xbmcplugin import addDirectoryItem

from lib.utils.general.utils import build_list_item, clear_all_cache, set_content_type, set_pluging_category
from lib.utils.kodi.settings import addon_settings, subtitle_automation_enabled
from lib.utils.kodi.utils import (
    ADDON_PATH,
    apply_section_view,
    build_url,
    capture_current_view_id,
    clear_cached_settings,
    end_of_directory,
    finish_action,
    get_addon_handle,
    notification,
    reset_saved_views,
    save_view_id,
    translation,
)


def _translate_view_label(label):
    if isinstance(label, str) and label.isdigit():
        return translation(int(label))
    return label or translation(90712)


def _set_chooser_content(content_type):
    chooser_modes = {
        "movies": "movies",
        "tvshows": "tv",
        "seasons": "season",
        "episodes": "episode",
        "files": "files",
    }
    chooser_mode = chooser_modes.get(content_type)
    if chooser_mode:
        set_content_type(chooser_mode)


def choose_view(params):
    view_key = params.get("view_key", "view.main")
    content_type = params.get("content_type", "")
    label = _translate_view_label(params.get("label", "90712"))
    set_pluging_category(label)
    addDirectoryItem(
        get_addon_handle(),
        build_url(
            "save_view",
            view_key=view_key,
            content_type=content_type,
            label=params.get("label", "90712"),
        ),
        build_list_item(translation(90721), "settings.png"),
        isFolder=False,
    )
    _set_chooser_content(content_type)
    end_of_directory(cache=False)
    apply_section_view(view_key, content_type=content_type)


def settings_menu(params):
    set_pluging_category(translation(90016))
    addDirectoryItem(
        get_addon_handle(),
        build_url("settings"),
        build_list_item(translation(90742), "settings.png"),
        isFolder=False,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url("views_menu"),
        build_list_item(translation(90743), "settings.png"),
        isFolder=True,
    )
    end_of_directory(cache=False)
    apply_section_view("view.main")


def views_menu(params):
    set_pluging_category(translation(90712))
    view_items = (
        ("view.main", "", "90713"),
        ("view.movies", "movies", "90714"),
        ("view.tvshows", "tvshows", "90715"),
        ("view.seasons", "seasons", "90716"),
        ("view.episodes", "episodes", "90717"),
        ("view.library", "tvshows", "90718"),
        ("view.history", "", "90719"),
        ("view.downloads", "files", "90720"),
    )
    for view_key, content_type, label in view_items:
        addDirectoryItem(
            get_addon_handle(),
            build_url(
                "choose_view",
                view_key=view_key,
                content_type=content_type,
                label=label,
            ),
            build_list_item(_translate_view_label(label), "settings.png"),
            isFolder=True,
        )
    addDirectoryItem(
        get_addon_handle(),
        build_url("reset_views"),
        build_list_item(translation(90725), "settings.png"),
        isFolder=False,
    )
    end_of_directory(cache=False)
    apply_section_view("view.main")


def save_view(params):
    view_key = params.get("view_key", "view.main")
    label = _translate_view_label(params.get("label", "90712"))
    view_id = capture_current_view_id()
    if not view_id or not save_view_id(view_key, view_id):
        notification(label, translation(90723))
        return
    notification(label, translation(90722))


def reset_views(params):
    reset_saved_views()
    notification(translation(90712), translation(90724))


def downloads_menu(params):
    set_pluging_category(translation(90015))
    addDirectoryItem(
        get_addon_handle(),
        build_url("downloads_viewer"),
        build_list_item(translation(90806), "download2.png"),
        isFolder=True,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url("open_download_manager"),
        build_list_item(translation(90805), "download2.png"),
        isFolder=False,
    )
    end_of_directory(cache=False)
    apply_section_view("view.main")


def open_download_manager(params):
    from lib.gui.download_manager_window import DownloadManagerWindow

    window = DownloadManagerWindow("download_manager.xml", ADDON_PATH)
    window.doModal()
    del window


def settings(params):
    finish_action()
    subtitle_automation_enabled()
    addon_settings()
    clear_cached_settings()


def clear_all_cached(params):
    from lib.public_page import invalidate
    invalidate()
    clear_all_cache()
    notification(translation(30244))
