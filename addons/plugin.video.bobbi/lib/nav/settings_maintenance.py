"""Settings, view choosers, cache clearing, logs, downloads menu, and mock dialog actions."""
from xbmcplugin import addDirectoryItem

from lib.gui.custom_dialogs import (
    download_dialog_mock,
    resume_dialog_mock,
    run_next_mock,
    source_select_mock,
)
from lib.utils.general.utils import (
    build_list_item,
    clear_all_cache,
    clear_database_cache as utils_clear_database_cache,
    clear_debrid_cache as utils_clear_debrid_cache,
    clear_mdblist_cache as utils_clear_mdblist_cache,
    clear_stremio_cache as utils_clear_stremio_cache,
    clear_tmdb_cache as utils_clear_tmdb_cache,
    clear_trakt_db_cache,
    set_content_type,
    set_pluging_category,
    show_log_export_dialog,
)
from lib.utils.kodi.settings import addon_settings, subtitle_automation_enabled
from lib.utils.kodi.settings_backup import (
    export_settings_backup as kodi_export_settings_backup,
    factory_reset_action as kodi_factory_reset_action,
    reset_all_settings_action as kodi_reset_all_settings_action,
    restore_settings_backup as kodi_restore_settings_backup,
)
from lib.utils.kodi.utils import (
    ADDON_PATH,
    apply_section_view,
    build_url,
    burst_addon_settings,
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
from lib.utils.torrentio.utils import open_providers_selection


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


def export_settings_backup(params):
    kodi_export_settings_backup(params)


def restore_settings_backup(params):
    kodi_restore_settings_backup(params)


def reset_all_settings(params):
    kodi_reset_all_settings_action(params)


def factory_reset(params):
    kodi_factory_reset_action(params)


def clear_all_cached(params):
    clear_all_cache()
    notification(translation(30244))


def clear_trakt_cache(params):
    clear_trakt_db_cache()


def clear_tmdb_cache(params):
    utils_clear_tmdb_cache()


def clear_stremio_cache(params):
    utils_clear_stremio_cache()


def clear_debrid_cache(params):
    utils_clear_debrid_cache()


def clear_mdblist_cache(params):
    utils_clear_mdblist_cache()


def clear_database_cache(params):
    utils_clear_database_cache()


def kodi_logs(params):
    show_log_export_dialog(params)


def open_burst_config(params):
    burst_addon_settings()


def torrentio_selection(params):
    open_providers_selection()


def test_run_next(params):
    run_next_mock()


def test_source_select(params):
    source_select_mock()


def test_resume_dialog(params):
    resume_dialog_mock()


def test_download_dialog(params):
    download_dialog_mock()
