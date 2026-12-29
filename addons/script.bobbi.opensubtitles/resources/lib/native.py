"""Kodi 21 DialogSubtitles requests separate search and download directories."""
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl

import xbmc
import xbmcgui
import xbmcplugin

from bobbi_core.manual_subtitle import matches
from bobbi_core.subtitle_candidates import TEXT_EXTENSIONS
from bobbi_platform.kodi import rpc
from resources.lib.context import capture
from resources.lib.provider import Provider
from resources.lib.ui import Guard, InvocationLock, OPERATION_SECONDS, _label

BASE = 'plugin://script.bobbi.opensubtitles/'


def _options(argv):
    if argv[0].rstrip('/') != BASE.rstrip('/') or len(argv) < 3 or len(argv[2]) > 4096:
        raise ValueError('INVALID_REQUEST')
    fields = parse_qsl(argv[2].removeprefix('?'), keep_blank_values=True, strict_parsing=True,
                       errors='strict', max_num_fields=8)
    options = dict(fields)
    if len(options) != len(fields):
        raise ValueError('INVALID_REQUEST')
    action = options.pop('action', '')
    if action == 'download':
        if set(options) != {'choice'} or not re.fullmatch('[0-9a-f]{32}', options['choice']):
            raise ValueError('INVALID_REQUEST')
        return action, options['choice']
    query = options.pop('searchstring', '') if action == 'manualsearch' else ''
    if (action not in ('search', 'manualsearch') or set(options) - {'languages', 'preferredlanguage'}
            or any(value and not value.isprintable() for value in options.values())
            or (action == 'manualsearch' and (not 2 <= len(query.strip()) <= 128
                or not query.isprintable() or re.search(r'[/\\?&=|#]', query)))):
        raise ValueError('INVALID_REQUEST')
    return action, query.strip()


def _resident(session):
    request = session.visit.request
    if request:
        row = session.call('standard_playback', dict(operation='subtitle_candidate', request_id=request), timeout=.8)
        if isinstance(row, dict) and row.get('request_id') == request:
            return row
    return None


def _reference(record, path, root):
    path = Path(path)
    if (path.parent != Path(root) or path.suffix not in TEXT_EXTENSIONS
            or path.lstat().st_mode & 0o222 or not matches(str(path), record)):
        raise ValueError('DOWNLOAD_DESCRIPTOR_INVALID')
    return dict(sha256=record['sha256'], bytes=record['bytes'], extension=path.suffix,
                chinese=path.stem.endswith('.zh'))


def _search(session, query, store, deadline, guard):
    # A cached sidecar can be offered even for a video without catalogue IDs.
    cached = None if query else _resident(session)
    if cached:
        try:
            selector = _reference(cached, cached['file'], session.root)
        except (OSError, KeyError, TypeError, ValueError):
            # A stale file is a miss only during search. Never substitute
            # another file for the user's selected download.
            if guard(force=True):
                return None
            cached = None
    if cached:
        selector['resident'] = True
        selectors = [selector]
        labels = [session.addon.getLocalizedString(32031)]
    else:
        context = capture(rpc, session.visit)
        if query:
            suffix = (r'S0*{}E0*{}'.format(context['season'], context['episode'])
                      if context['mode'] == 'tv' else str(context['year']))
            context['_manual_query'] = re.sub(r'(?i)[\s._-]+(?:{0}|\({0}\))$'.format(suffix), '', query).strip()
        provider = session.provider(session.profile)
        rows = provider.search(context, deadline, guard)
        if len(rows) > 20:
            raise ValueError('PROVIDER_CANDIDATES_INVALID')
        labels = [_label(row) for row in rows]
        if session.api_key:
            selectors = [dict(candidate=row['key']) for row in rows]
        else:
            selectors = []
            for row in rows:
                result = provider.download(row, context, deadline, guard, session.root)
                selectors.append(_reference(result, result['path'], session.root))
    if guard(force=True):
        return None
    tokens = store.issue_choices(selectors, session.visit.key, deadline, guard)
    # Kodi's default languages list is English even on many Chinese installs.
    # This service only offers Chinese text. Kodi converts this label to 'zh'.
    return [(BASE + '?action=download&choice=' + token,
             xbmcgui.ListItem(label='Chinese', label2=label, offscreen=True), False)
            for token, label in zip(tokens, labels)]


def _personal_download_allowed(session):
    # Kodi can select the first row by itself. Require a real confirmation in
    # that case before submitting a personal quota-bearing POST.
    try:
        setting = rpc('Settings.GetSettingValue', {'setting': 'subtitles.downloadfirst'})
        if isinstance(setting, dict) and setting.get('value') is False:
            return True
    except (ValueError, RuntimeError, OSError):
        pass
    return xbmcgui.Dialog().yesno(session.addon.getLocalizedString(32027), session.addon.getLocalizedString(32030))


def _download(session, token, store, deadline, guard):
    selector = store.take_choice(token, session.visit.key, deadline, guard)
    if 'candidate' in selector:
        if not session.api_key or not _personal_download_allowed(session) or guard(force=True):
            return None
        context = capture(rpc, session.visit)
        selector = store.download(selector['candidate'], context, deadline, guard, session.root)
        path = selector['path']
    elif selector.pop('resident', False):
        cached = _resident(session)
        if not cached or any(cached.get(key) != selector[key] for key in ('sha256', 'bytes')):
            return None
        path = cached['file']
    else:
        digest, extension = selector['sha256'], selector['extension']
        if not re.fullmatch('[0-9a-f]{64}', digest) or extension not in TEXT_EXTENSIONS:
            return None
        tag = '.zh' if selector.get('chinese') is True else ''
        path = str(Path(session.root) / (digest[:32] + tag + extension))
    item = xbmcgui.ListItem(label=Path(path).name, offscreen=True)
    if guard(force=True):
        return None
    reference = _reference(selector, path, session.root)
    if (selector.get('extension', reference['extension']) != reference['extension']
            or time.monotonic() >= deadline or not session.visit.claim()):
        return None
    # Kodi copies this local file and attaches it. claim() consumed the old
    # stream revision, so never replay it or call Player.setSubtitles here.
    return path, item


def directory(argv, session_factory):
    if len(argv) < 2 or not re.fullmatch(r'[0-9]{1,10}', argv[1]) or int(argv[1]) >= 2 ** 31:
        return
    handle, success = int(argv[1]), False
    try:
        action, argument = _options(argv)
        session = session_factory()
        session.capture()
        deadline = time.monotonic() + OPERATION_SECONDS

        def current():
            return session.current() and xbmc.getCondVisibility('Window.IsActive(subtitlesearch)')

        guard = Guard(session.visit, session.monitor, None, current=current)
        if guard():
            return
        with InvocationLock(session.profile):
            store = Provider(session.profile, api_key=session.api_key)
            if action == 'download':
                result = _download(session, argument, store, deadline, guard)
                if result and current() and not session.monitor.abortRequested() and time.monotonic() < deadline:
                    success = xbmcplugin.addDirectoryItem(handle, *result, False)
            else:
                items = _search(session, argument, store, deadline, guard)
                if items is not None and not guard(force=True) and time.monotonic() < deadline:
                    success = not items or xbmcplugin.addDirectoryItems(handle, items, len(items))
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError, LookupError):
        # Kodi already supplies a localized empty/error state. Do not log
        # request arguments, credential-bearing transport exceptions or paths.
        pass
    finally:
        xbmcplugin.endOfDirectory(handle, succeeded=success, cacheToDisc=False)
