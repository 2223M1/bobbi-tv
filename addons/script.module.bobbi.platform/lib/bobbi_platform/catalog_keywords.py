"""Opt-in TMDB title matching. No paths, identifiers or library records leave the profile."""
from collections import OrderedDict
from contextlib import closing
from http.client import HTTPException
import json
import sqlite3
from threading import Thread
import time
from urllib.parse import urlencode

from bobbi_core.catalog_match import exact_result
from .paths import file_stamp


def _lookup(title, attempt):
    from bobbi_core.bounded_http import open_connection
    from bobbi_core.project_metadata import tmdb_key
    key = tmdb_key()
    if not key:
        raise ValueError('CATALOG_NO_APPLICATION_KEY')
    # The local year, kind and episode are filters, never query parameters.
    query = urlencode(dict(query=title, language='zh-CN', page=1, api_key=key))
    conn, target = open_connection('https://api.themoviedb.org/3/search/multi?' + query, attempt)
    with closing(conn):
        attempt.check()
        conn.request('GET', target, headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'})
        with conn.getresponse() as reply:
            if reply.status != 200:
                raise ValueError('CATALOG_SEARCH_UNAVAILABLE')
            raw = reply.read(262145)
            if len(raw) > 262144:
                raise ValueError('CATALOG_REPLY_LIMIT')
            attempt.finish()
            return json.loads(raw)


def _permission(path):
    try:
        before = file_stamp(path)
        if not path.is_symlink() and path.is_file() and before[2] <= 128:
            with path.open('rb') as f:
                if json.loads(f.read(129)) == {'tmdb': 'title-only'} and before == file_stamp(path):
                    return before
    except (ValueError, OSError, RecursionError):
        pass
    return None


class IdleTitles:
    """One bounded lookup per idle turn. Foreground scans never wait for HTTP."""
    def __init__(self, owner, lookup=_lookup):
        self.owner, self.lookup = owner, lookup
        self.path = owner.root / 'tmdb-keywords.json'
        self.permission = _permission(self.path)
        self.after, self.cache = '', OrderedDict()
        self.worker = self.attempt = None
        self.due = 0
        self.interrupted = False

    def tick(self, idle):
        if not self.permission:
            return
        if not idle or self.owner.playing():
            self.interrupt()
            return
        if (self.owner.stop.is_set() or time.monotonic() < self.due
                or self.worker and self.worker.is_alive()
                or self.owner.worker and self.owner.worker.is_alive()):
            return
        self.interrupted = False
        self.worker = Thread(target=self._run, name='bobbi-idle-titles', daemon=True)
        try:
            self.worker.start()
        except RuntimeError:
            self.worker = None
            self.due = time.monotonic() + 300

    def interrupt(self):
        self.interrupted = True
        attempt = self.attempt
        if attempt:
            attempt.abort()

    def close(self):
        self.interrupt()
        if self.worker:
            self.worker.join(1.5)
            if self.worker.is_alive():
                raise RuntimeError('CATALOG_MATCH_DRAIN_PENDING')

    def _cancelled(self):
        owner = self.owner
        return (self.interrupted or owner.stop.is_set() or owner.profile_revoked.is_set() or owner.playing()
                or bool(owner.worker and owner.worker.is_alive()))

    def _check(self):
        self.owner._profile()
        if self._cancelled() or not self.permission:
            raise ValueError('CATALOG_MATCH_CANCELLED')
        if _permission(self.path) != self.permission:
            self.permission = None
            raise ValueError('CATALOG_MATCH_DISABLED')

    def _run(self):
        try:
            self.due = time.monotonic() + self._page()
        except (OSError, HTTPException, RuntimeError, ValueError, TypeError, sqlite3.Error):
            self.due = time.monotonic() + 300  # No retries or private request diagnostics.

    def _page(self):
        from bobbi_core.bounded_http import AttemptHandle
        owner = self.owner
        self._check()
        visible = owner.visible_sources()
        page, following = owner.index.keyword_batch(visible, self.after)
        requested = False
        for file, source, key in page:
            self._check()
            if key not in self.cache:
                if requested:
                    return 5
                owner.visible_sources(visible.stamp)
                self._check()
                with AttemptHandle(deadline=time.monotonic() + 2, cancelled=self._cancelled) as attempt:
                    self.attempt = attempt
                    try:
                        response = self.lookup(key[1], attempt)
                        attempt.finish()
                    finally:
                        self.attempt = None
                self._check()
                self.cache[key] = exact_result(key, response)
                requested = True
                if len(self.cache) > 512:
                    self.cache.popitem(last=False)
            found = self.cache[key]
            if found:
                owner.visible_sources(visible.stamp)
                self._check()
                expected = visible.owners[source]
                owner.run_in_scope(expected, lambda: owner.index.suggest_title(expected, source, file, key, found))
            self.after = file
        self.after = following
        return 5 if following else 1800
