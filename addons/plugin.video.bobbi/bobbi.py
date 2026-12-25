#!/usr/bin/env python3
import sys

from lib.boot_gate import ready
if not ready():
    import xbmcgui
    xbmcgui.Dialog().ok('波比 TV', '安装尚未完成，请打开“波比 TV · 开始使用”恢复或重试。')
    raise SystemExit(0)

from lib.router import addon_router


def prepare_catalog():
    import xbmc
    if xbmc.getSkinDir() == 'skin.bobbi.cinema':
        return  # The Cinema skin owns a single adaptive view (50).
    from lib.utils.kodi.utils import load_saved_view_properties
    load_saved_view_properties()


def _cleanup_request_state():
    """Release request-scoped store handles without importing unused modules."""
    cached_mod = sys.modules.get("lib.db.cached")
    if cached_mod is not None:
        cache_obj = getattr(cached_mod, "cache", None)
        if cache_obj is not None and hasattr(cache_obj, "close"):
            try:
                cache_obj.close()
            except Exception:
                pass
        runtime_cache = getattr(cached_mod, "RuntimeCache", None)
        if runtime_cache is not None and hasattr(runtime_cache, "clear"):
            try:
                runtime_cache.clear()
            except Exception:
                pass
    history_mod = sys.modules.get("lib.db.pickle_db")
    if history_mod is not None:
        pickle_obj = vars(history_mod).get("pickle_db")
        if pickle_obj is not None and hasattr(pickle_obj, "reset"):
            try:
                pickle_obj.reset()
            except Exception:
                pass


try:
    addon_router(prepare_catalog=prepare_catalog)
finally:
    _cleanup_request_state()
