from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from urllib.parse import urlsplit

from typing import Any, Dict, Optional

from lib.api.debrid.base import ProviderException
from lib.utils.general.utils import supported_video_extensions
from lib.utils.kodi.utils import translation

PACKED_RELEASE_FALLBACK_TEMPLATE = (
    "{provider} cannot directly play packed releases (.rar/.zip). "
    "Choose a source with video files instead."
)


def get_packed_release_message(provider_name: str) -> str:
    template = translation(30918)
    if not isinstance(template, str) or not template:
        template = PACKED_RELEASE_FALLBACK_TEMPLATE
    return template.format(provider=provider_name)


def get_file_name(file_data: Optional[Dict[str, Any]]) -> str:
    if not file_data:
        return ""

    return str(
        file_data.get("path")
        or file_data.get("filename")
        or file_data.get("short_name")
        or file_data.get("name")
        or file_data.get("n")
        or ""
    )


def is_direct_playable_file(filename: Optional[str]) -> bool:
    if not filename:
        return False

    lowered = filename.lower()
    return any(lowered.endswith(ext) for ext in supported_video_extensions())


def ensure_direct_playable_file(filename: Optional[str]) -> None:
    if not filename:
        return

    if is_direct_playable_file(filename):
        return

    raise ProviderException(get_packed_release_message("This provider"))


def ensure_direct_playable_file_for_provider(filename: Optional[str], provider_name: str) -> None:
    if not filename:
        return

    if is_direct_playable_file(filename):
        return

    raise ProviderException(get_packed_release_message(provider_name))


def valid_file_id(value):
    return (type(value) is int and value >= 0
            or isinstance(value, str) and bool(value.strip()))


def http_file_link(value):
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ('http', 'https') and bool(url.hostname)
    except ValueError:
        return False


_provider_current = ContextVar("provider_credential_current", default=None)


@contextmanager
def provider_files_owner(current):
    token = _provider_current.set(current)
    try:
        yield
    finally:
        _provider_current.reset(token)


_manual_files = ContextVar("manual_provider_file_choice", default=None)


@contextmanager
def manual_file_choice(current=lambda: True):
    token = _manual_files.set(current)
    try:
        yield
    finally:
        _manual_files.reset(token)


def file_selection_current():
    current = _manual_files.get()
    owner = _provider_current.get()
    return (current is None or current()) and (owner is None or owner())


class PackChoiceRequired(RuntimeError):
    """A foreground selection may display this snapshot. Background resolution stops."""
    def __init__(self, pack):
        super().__init__('MULTIPLE_PROVIDER_FILES')
        self.pack = pack


class ProviderFiles(dict):
    """Ephemeral provider rows and the exact client that supplied their identities."""
    def __init__(self, files, unlock, torrent_id=None, owner=None):
        super().__init__(files=files)
        self.unlock = unlock
        self.owner = owner or _provider_current.get() or (lambda: True)
        if torrent_id is not None:
            self['torrent_id'] = torrent_id

    def choose(self, data):
        from bobbi_core.torrent_selection import movie_candidates, match_episode_file, is_sample_or_trailer
        if not self.owner() or not file_selection_current():
            return None
        if data.get('require_catalog_episode_binding') or any(
                isinstance(fields, dict) and any(fields.get(k) is not None for k in ('fileIdx', 'file_idx'))
                for fields in (data, data.get('stremio_metadata'), data.get('stremioMetadata'))):
            raise RuntimeError('PROVIDER_FILE_MAPPING_UNPROVEN')
        rows = [dict(locator=loc, path=path) for loc, path in self['files']]
        tv = data.get('tv_data')
        if tv:
            rows = [r for r in rows if not is_sample_or_trailer(r['path']) and
                    match_episode_file([r], tv.get('season'), tv.get('episode'), data.get('source_title'))]
        else:
            rows = movie_candidates(rows)
        if not rows:
            return None
        if len(rows) > 1:
            if not _manual_files.get():
                return None
            raise PackChoiceRequired(ProviderFiles([(r['locator'], r['path']) for r in rows],
                                                   self.unlock, self.get('torrent_id'), self.owner))
        return self.resolve(data, rows[0]['locator'], rows[0]['path'])

    def resolve(self, data, locator, title):
        if (locator, title) not in self['files'] or not file_selection_current():
            return None
        with provider_files_owner(self.owner):
            if not file_selection_current():
                return None
            url = self.unlock(locator)
        if not http_file_link(url) or not self.owner() or not file_selection_current():
            return None
        # Only the resolved file can cross a manual handoff; do not cache its short URL.
        key = '\0'.join(map(str, (data.get('debrid_type'), self.get('torrent_id'), locator)))
        data.update(url=url, filename=title, provider_file_key=sha256(key.encode()).hexdigest(),
                    transient_url=True, is_pack=False, is_torrent=False)
        data.pop('magnet', None)
        data.pop('pack_info', None)
        return data


def linked_files(items, *url_fields):
    """Providers returning a per-file URL need no second magnet submission."""
    rows = []
    extensions = tuple(supported_video_extensions())
    for row in items if isinstance(items, list) else ():
        if not isinstance(row, dict):
            continue
        path = get_file_name(row)
        if not path.lower().endswith(extensions):
            continue
        url = next((row[k] for k in url_fields if http_file_link(row.get(k))), None)
        if url:
            rows.append((url, path))
    return ProviderFiles(rows, lambda url: url)
