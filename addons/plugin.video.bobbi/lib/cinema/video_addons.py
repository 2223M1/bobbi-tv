"""Local preferences for Kodi video plugins. Stored separately from portable Bobbi data."""
from contextlib import closing, contextmanager
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

_ID = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}\Z")
_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}\Z")
_PART = re.compile(r"[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]{0,79}\Z")


def valid_id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and '..' not in value


def valid_title(text):
    return (isinstance(text, str) and 0 < len(text) <= 256 and bool(text.strip())
            and all(ch.isprintable() for ch in text))


def compile_search(template, title):
    """Only an addon-relative directory and public literal selectors; interpolate as a query value."""
    if not valid_title(title) or not isinstance(template, str) or len(template) > 512:
        raise ValueError("Invalid search")
    if (not template.startswith('/') or template.startswith('//') or not template.isascii()
            or any(ord(c) < 33 or ord(c) >= 127 for c in template)
            or any(c in template for c in '#%:\\')):
        raise ValueError("Invalid route")
    url = urlsplit(template)
    if url.netloc or url.scheme or url.fragment or '//' in url.path:
        raise ValueError("Invalid path")
    if any(not _PART.fullmatch(s) for s in url.path.strip('/').split('/') if s):
        raise ValueError("Invalid path")
    fields = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
    if len({k for k, _ in fields}) != len(fields) or sum(v == '{title}' for _, v in fields) != 1:
        raise ValueError("One title parameter required")
    if any(not _KEY.fullmatch(k) or (v != '{title}' and not _PART.fullmatch(v)) for k, v in fields):
        raise ValueError("Invalid query")
    return url.path + '?' + urlencode([(k, title.strip() if v == '{title}' else v) for k, v in fields])


class PreferencesBusy(Exception):
    """An edit temporarily prevents reading or changing local pins and mappings."""


class Preferences:
    """Pin identity, never plugin results. A disabled plugin can be re-enabled without losing its pin."""
    def __init__(self, binding):
        self.binding = binding
        self.file = binding.root() / 'local-video-addons.sqlite3'

    @contextmanager
    def connection(self, *, read_only=False):
        import sqlite3
        self.binding.require_current()
        try:
            if read_only:
                conn = sqlite3.connect(self.file.as_uri() + '?mode=ro', uri=True, timeout=0.1)
            else:
                self.file.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self.file), timeout=3)
            with closing(conn) as db, db:
                if not read_only:
                    db.execute('CREATE TABLE IF NOT EXISTS addons (id TEXT PRIMARY KEY, pinned INTEGER NOT NULL DEFAULT 0, search TEXT NOT NULL DEFAULT "")')
                yield db
                self.binding.require_current()
        except sqlite3.OperationalError as exc:
            self.binding.require_current()
            code = getattr(exc, 'sqlite_errorcode', 0) & 0xff
            if code in (5, 6) or str(exc) in ('database is locked', 'database table is locked'):
                raise PreferencesBusy from exc
            raise

    def all(self):
        self.binding.require_current()
        if not self.file.is_file():
            return {}
        with self.connection(read_only=True) as db:
            # The first writer can create the file before its schema is committed.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='addons'").fetchone():
                return {}
            return {i: (bool(p), s) for i, p, s in db.execute('SELECT id,pinned,search FROM addons') if valid_id(i)}

    def save(self, addon, *, pinned=None, search=None):
        if not valid_id(addon) or (pinned is not None and type(pinned) is not bool):
            raise ValueError("Invalid addon preference")
        if search is not None and search != '':
            compile_search(search, 'title')
        with self.connection() as db:
            db.execute('INSERT OR IGNORE INTO addons(id) VALUES (?)', (addon,))
            if pinned is not None:
                db.execute('UPDATE addons SET pinned=? WHERE id=?', (int(pinned), addon))
            if search is not None:
                db.execute('UPDATE addons SET search=? WHERE id=?', (search, addon))
            db.execute("DELETE FROM addons WHERE pinned=0 AND search=''")
            return bool(db.execute('SELECT 1 FROM addons WHERE pinned=1 LIMIT 1').fetchone())


def inventory(call):
    """Kodi's virtual video content type includes plugins whose IDs don't start with plugin.video."""
    result = call('Addons.GetAddons', {'type': 'xbmc.addon.video', 'enabled': True,
                                      'properties': ['name', 'thumbnail', 'enabled']})
    return {r['addonid']: r for r in result.get('addons', ())
            if valid_id(r.get('addonid')) and r.get('enabled') is True
            and r['addonid'] != 'plugin.video.bobbi'}


def available(call, prefs, *, pinned=False, search=False):
    prefs.binding.require_current()
    settings = prefs.all() if pinned or search else {}
    return enabled_rows(call, settings, pinned=pinned, search=search)


def enabled_rows(call, settings, *, pinned=False, search=False):
    matches = None
    if pinned or search:
        matches = {k for k, (pin, template) in settings.items()
                   if (not pinned or pin) and (not search or template)}
        if not matches:
            return []
    rows = [a for k, a in inventory(call).items() if matches is None or k in matches]
    return sorted(rows, key=lambda a: (str(a.get('name') or '').casefold(), a['addonid']))


def destination(call, prefs, addon, title=None):
    prefs.binding.require_current()
    if not valid_id(addon) or addon not in inventory(call):
        return None
    if title is None:
        path = '/'
    else:
        template = prefs.all().get(addon, (False, ''))[1]
        if not template:
            return None
        path = compile_search(template, title)
    prefs.binding.require_current()
    return 'plugin://' + addon + path
