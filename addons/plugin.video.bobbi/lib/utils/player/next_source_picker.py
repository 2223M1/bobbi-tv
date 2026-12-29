"""Explicit manual recovery for an unconfirmed start or an unavailable next episode.

The resident issues a one-use prompt for a known source-picker submission.
Only an affirmative answer can start a fresh search, never a playback command.
"""
from datetime import date
import json
import re
from time import monotonic
from uuid import uuid4


def _position(data):
    if data.get('mode') not in ('tv', 'anime', 'episode'):
        return None
    try:
        values = ((data.get('ids') or {})['tmdb_id'], (data.get('tv_data') or {})['season'],
                  (data.get('tv_data') or {})['episode'])
        if all(type(v) in (str, int) and re.fullmatch('[1-9][0-9]{0,8}', str(v)) for v in values):
            return tuple(map(int, values))
    except (KeyError, TypeError, ValueError):
        return None


def target_episode(current, cancelled):
    """Prove the adjacent aired catalogue episode, including a season boundary."""
    position = _position(current)
    if not position or cancelled():
        return None
    from lib.clients.tmdb.detail_cache import season_page_params, value
    from lib.clients.tmdb.utils.utils import tmdb_get
    tmdb, season, episode = position
    # The directory already warms this precise lean page. The unqualified
    # request has a different cache key and appends trailers/images/credits.
    def page(number):
        return tmdb_get('season_details', season_page_params(tmdb, number, 'en-US'))
    details = page(season)
    if cancelled():
        return None
    episodes = value(details, 'episodes') or []
    numbers = [value(row, 'episode_number') for row in episodes]
    # A stale/out-of-range current episode is not a season-ending receipt.
    if any(type(n) is not int for n in numbers) or numbers.count(episode) != 1:
        return None
    next_season, next_episode = season, episode + 1
    if next_episode not in numbers:
        if any(type(number) is int and number > episode for number in numbers):
            return None  # A gap is not permission to skip an episode.
        show = tmdb_get('tv_details', tmdb)
        if cancelled():
            return None
        seasons = [value(row, 'season_number') for row in value(show, 'seasons') or []]
        if season + 1 not in seasons:
            return None
        next_season, next_episode = season + 1, 1
        details = page(next_season)
        if cancelled():
            return None
        episodes = value(details, 'episodes') or []
    matches = [row for row in episodes if value(row, 'episode_number') == next_episode]
    if len(matches) != 1 or type(value(matches[0], 'episode_number')) is not int:
        return None
    target = matches[0]
    try:
        if date.fromisoformat(value(target, 'air_date')) > date.today():
            return None
    except (AttributeError, TypeError, ValueError):
        return None  # Unknown/future release dates must not advance unattended.
    from lib.utils.player.direct_continuity import episode_data
    data = episode_data(current, next_season, next_episode)
    data.update(mode='tv', autoplay=False, query=current.get('query') or current.get('title', ''))
    data['tv_data']['name'] = value(target, 'name', '')
    return data


def current_view():
    """Return a presentation identity only while the original directory is visible."""
    import xbmc
    import xbmcgui
    from lib.cinema.focus_anchor import opaque

    try:
        window = xbmcgui.getCurrentWindowId()
        if (type(window) is not int or not 10000 <= window < 12000
                or xbmc.getCondVisibility('System.HasActiveModalDialog')):
            return None
        path = xbmc.getInfoLabel('Container.FolderPath')
        card = xbmc.getInfoLabel('ListItem.Property(Bobbi.CardKey)') or xbmc.getInfoLabel('ListItem.FileNameAndPath')
        if card and isinstance(card, str) and isinstance(path, str):
            return opaque((window, path, card))
    except (AttributeError, TypeError, RuntimeError, ValueError):
        pass
    return None


def _media(item):
    """A search target has no locator, provider, account, or prior playback rights."""
    try:
        raw = item['ids']['tmdb_id']
        if type(raw) not in (str, int) or not re.fullmatch('[1-9][0-9]{0,8}', str(raw)):
            return None
        tmdb = int(raw)
        title = item.get('query') or item.get('title')
        if (not isinstance(title, str) or not title.strip()
                or not title.isprintable() or len(title) > 240 or '://' in title):
            return None
        media = dict(ids={'tmdb_id': tmdb}, query=title.strip(), mode='movies', tv_data={})
        if item.get('mode') in ('movie', 'movies'):
            return media
        position = _position(item)
        if position:
            media.update(mode='tv', tv_data=dict(season=position[1], episode=position[2]))
            return media
    except (AttributeError, KeyError, ValueError, TypeError):
        pass
    return None


def watch_submission(transport, request, item, view):
    """Opt in only after Kodi accepted the exact foreground dialog submission."""
    if not view or not transport or not request or item.get('direct_playback_handoff') is not True:
        return
    media = _media(item)
    if not media:
        return
    try:
        transport[2]('standard_playback', dict(operation='watch_picker',
            request_id=request, media=media, view=view), timeout=.25)
    except (OSError, ValueError, RuntimeError, TypeError):
        pass  # A lost optional UI reply never repeats the playback submission.


def picker_request(owner, body):
    """Called only on the resident's serialized control lane."""
    session = owner.session
    row = session.current
    if not row or session.closed or row.get('picker_blocked'):
        return {}
    if body.get('operation') == 'watch_picker':
        media = _media(body.get('media'))
        observed = _media(row.get('data'))
        if observed and media and any(observed[k] != media[k] for k in ('mode', 'ids', 'tv_data')):
            return {}
        view = body.get('view')
        if (media and isinstance(view, str) and re.fullmatch('[0-9a-f]{64}', view)
                and row['state'] in ('submitted', 'playing') and not row.get('picker')
                and session.current_request(body.get('request_id'))):
            row['picker'] = dict(media=media, view=view)
        return {}

    picker = row.get('picker')
    if not picker or not picker.get('ticket') or picker['ticket'] != body.get('ticket'):
        return {}
    if (session.clock() >= picker['expires'] or not _visible(owner, row, picker)
            or picker['step'] != body.get('step')):
        row.pop('picker', None)
        return {}
    if picker['step'] == 'read':
        picker['step'] = 'show'
        reply = dict(media=picker['media'], reason=picker['reason'])
        if row.get('start_failure'):
            reply['failure'] = row['start_failure']
            if reply['failure'] == 'share_revoked':
                from bobbi_core.share_failure import recovery_hint
                reply['revoked_hint'] = recovery_hint(row['account'], row['data'].get('_share_selection'))
        return reply
    if picker['step'] == 'show':
        picker['step'] = 'confirm'
    else:
        row.pop('picker')
    return {'allowed': True}


def _visible(owner, row, picker):
    return (owner.host.check_profile() and owner.session.accounts.is_current(row['account'])
            and not owner.player.isPlaying() and current_view() == picker['view'])


def offer(owner, row):
    """No polling or blocking dialogs on the resident thread."""
    from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
    import xbmc

    picker = row['picker']
    if picker.get('ticket'):
        if owner.session.clock() >= picker['expires']:
            row.pop('picker', None)
        return
    if row.get('startup_expired'):
        reason = 'start'
    elif (row['state'] == 'ended' and row.get('next_final_checked') and not row.get('next_data')
          and picker['media']['mode'] == 'tv'
          and (row.get('data') or {}).get('file_evidence') not in PLAY_ONCE_EVIDENCE):
        if owner.session.clock() - row['terminal'] < .25:
            return
        reason = 'next'
    else:
        return
    if not _visible(owner, row, picker):
        row.pop('picker')
        return
    picker.update(reason=reason, ticket=uuid4().hex, step='read', expires=owner.session.clock() + 15)
    xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_retry_sources&ticket='
                        + picker['ticket'] + ')')


def open_picker(params):
    """Kodi RunPlugin callback. A denied or stale offer is a silent return."""
    import xbmc
    import xbmcgui
    from bobbi_platform.playback_client import capture_transport
    from lib.utils.kodi.utils import get_addon_handle, get_setting

    ticket = params.get('ticket', '')
    if get_addon_handle() >= 0 or not re.fullmatch('[0-9a-f]{32}', ticket):
        return False
    binding, client, call = capture_transport()
    if not binding:
        return False
    monitor = xbmc.Monitor()
    def cancelled():
        return monitor.abortRequested() or not binding.is_current()
    def check(step):
        if cancelled():
            return {}
        return call('standard_playback', dict(operation='picker_offer', ticket=ticket, step=step), timeout=.4)

    try:
        reply = check('read')
        media = _media(reply.get('media'))
        if not media:
            return False
        from lib.utils.tmdb_init import ensure_tmdb_init
        ensure_tmdb_init()
        from bobbi_platform.i18n import is_english
        english = is_english()
        if reply.get('reason') == 'next':
            if not get_setting('cinema_continuity_enabled', False):
                return False
            from bobbi_core.metadata_transport import request_budget
            with request_budget(monotonic() + 3, cancelled=cancelled, quiet=True):
                media = target_episode(media, cancelled)
            if not media:
                return False
            episode = media['tv_data']
            message = (f"Couldn't start S{episode['season']} E{episode['episode']}. Choose a source?" if english else
                       f"第{episode['season']}季第{episode['episode']}集未能自动续播。要选择片源吗？")
        elif reply.get('reason') == 'start':
            if reply.get('failure'):
                from bobbi_core.share_failure import message as share_message
                message = share_message(reply['failure'], english=english)
            else:
                message = ("Playback didn't start. Choose another source?" if english else
                           "未确认影片开始播放。要重新选择片源吗？")
        else:
            return False
        if check('show').get('allowed') is not True:
            return False
        if not xbmcgui.Dialog().yesno('Bobbi TV' if english else '波比 TV', message,
                nolabel='Back' if english else '返回', yeslabel='Choose source' if english else '选择片源', autoclose=8000):
            return False
        if check('confirm').get('allowed') is not True or cancelled():
            return False
    except (AttributeError, OSError, KeyError, ValueError, TypeError, RuntimeError):
        return False
    from lib.search import run_search_entry
    params = dict(mode=media['mode'], ids=json.dumps(media['ids']),
                  tv_data=json.dumps(media['tv_data']), query=media['query'],
                  force_select=True, skip_cancel_on_back=True)
    if reply.get('revoked_hint'):
        params['_revoked_hint'] = reply['revoked_hint']
    return run_search_entry(params, playback_client=client)
