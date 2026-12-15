"""One explicit subscription search. Never share the owner's SQLite handle with workers."""
from queue import Empty, Queue
from threading import Event, Thread
import time

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError

MAX_WORKERS = 4
FIRST_RESULT_GRACE = 1.5
TOTAL_SECONDS = 8.0
PAGE_PREVIEW = 8


def _summary(data, folders, api=''):
    """Don't pin entire two-megabyte replies while slower sites are still reading."""
    cards = data.get('list')
    dirs = data.get('class', []) if folders else []
    if not all(isinstance(items, list) and len(items) <= t4.MAX_ROWS for items in (cards, dirs)):
        raise LibraryError('INVALID_DOCUMENT')
    try:
        more = int(data.get('pagecount') or 1) > 1
    except (ValueError, TypeError, OverflowError):
        more = False
    reply = {'list': []}
    seen = {}
    for row in cards:
        if not isinstance(row, dict):
            raise LibraryError('INVALID_DOCUMENT')
        ident = t4.identifier(row.get('vod_id'))
        if ident in seen:
            if seen[ident] == row:
                continue
            raise LibraryError('T4_CHANGED')
        seen[ident] = row
        if len(seen) > PAGE_PREVIEW:
            break
        brief = {'vod_id': ident}
        for key, limit in (('vod_name', 240), ('vod_remarks', 120)):
            v = row.get(key)
            if isinstance(v, str):
                brief[key] = v[:limit]
        for key, url in t4.card_art(row, api).items():
            brief['vod_pic' if key == 'poster' else key] = url
        reply['list'].append(brief)
    reply['class'] = dirs[:max(0, PAGE_PREVIEW - len(seen))]
    reply['pagecount'] = 2 if more or len(seen) + len(dirs) > PAGE_PREVIEW else 1
    return reply


def _drive(site):
    return site['api'], tuple(sorted(site.get('headers', {}).items()))


def searchable_indices(sites):
    """Browsing keeps aliases, searching visits each identical root once."""
    indices, roots = [], set()
    for i, site in enumerate(sites):
        if not site.get('searchable'):
            continue
        if site.get('protocol') == 'alist':
            key = _drive(site), site['extend']
            if key in roots:
                continue
            roots.add(key)
        indices.append(i)
    return indices


def _ordered(sites, indices, replies):
    # Search roots can overlap. Only identical absolute paths on the same
    # drive are aliases. Preserve the first matching site's playback scope.
    seen = set()
    for index in indices:
        data, error = replies.get(index, (None, 'T4_TIMEOUT'))
        site = sites[index]
        if data and site.get('protocol') == 'alist':
            for group, field in (('class', 'type_id'), ('list', 'vod_id')):
                rows = []
                for entry in data[group]:
                    identity = _drive(site), group, entry[field]
                    if identity not in seen:
                        rows.append(entry)
                        seen.add(identity)
                data[group] = rows
        yield index, data, error


def search(sites, term, fetch, deadline, cancelled):
    """Return bounded first pages in configuration order, plus individual retry targets."""
    pending = Queue()
    finished = Queue()
    stop = Event()
    indices = searchable_indices(sites)
    for i in indices:
        pending.put(i)
    end = min(deadline, time.monotonic() + TOTAL_SECONDS)

    def expired():
        return stop.is_set() or cancelled() or time.monotonic() >= end

    def run():
        while not expired():
            try:
                index = pending.get_nowait()
            except Empty:
                return
            site = sites[index]
            try:
                client = t4.Client(site, lambda u, body=None: fetch(site, u, end, expired, body))
                data = _summary(client.search(term, 1), site.get('protocol') == 'alist', site['api'])
                finished.put((index, data, ''))
            except (ValueError, OSError, RuntimeError, TypeError) as exc:
                finished.put((index, None, getattr(exc, 'code', 'T4_NETWORK')))

    replies = {}
    workers = [Thread(target=run, daemon=True, name='bobbi-tvbox-search')
               for _ in range(min(MAX_WORKERS, len(indices)))]
    try:
        for worker in workers:
            worker.start()
        show_at = end
        while len(replies) < len(indices) and not expired() and time.monotonic() < show_at:
            try:
                index, data, error = finished.get(timeout=.05)
            except Empty:
                continue
            replies[index] = data, error
            # Allow late sources a short grace period once every request has had a turn.
            if pending.empty() and any(d and (d.get('list') or d.get('class')) for d, _ in replies.values()):
                show_at = min(show_at, time.monotonic() + FIRST_RESULT_GRACE)
    finally:
        stop.set()
        for worker in workers:
            worker.join(.1)
    return list(_ordered(sites, indices, replies))
