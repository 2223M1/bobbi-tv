"""
Lazy TMDb initialization utility.

Provides a function to ensure the TMDb API key and language are configured
before any TMDB operation without importing TMDb/requests/LANGUAGES at module
import time.
"""


def ensure_tmdb_init():
    """Initialize TMDb API key and language from current settings."""
    from bobbi_core.project_metadata import tmdb_key
    from lib.api.tmdbv3api.tmdb import TMDb
    from lib.clients.tmdb.utils.utils import LANGUAGES
    from lib.utils.kodi.utils import get_setting

    tmdb = TMDb()
    tmdb.api_key = tmdb_key() or get_setting("tmdb_api_key", "")
    # This profile never silently inherits a private proxy or upstream app key.
    tmdb.proxies = None
    try:
        language_index = get_setting("language", 18)
        tmdb.language = LANGUAGES[int(language_index)]
    except (IndexError, ValueError):
        tmdb.language = "en-US"
