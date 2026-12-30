"""One cancellable, foreground alternative from the actually shown source list."""
from copy import copy
import json
import re

from bobbi_core.account_scope import validate_snapshot
from bobbi_core.source_candidates import playback_choices, raw_bt_hash, source_identity


def _context(session, information):
    original = json.loads(session.media)
    mode = original.get('mode')
    tmdb = str(original['ids']['tmdb_id'])
    if (mode not in ('movies', 'tv') or not re.fullmatch('[1-9][0-9]{0,11}', tmdb)
            or information.get('mode') != mode or str(information['ids']['tmdb_id']) != tmdb):
        return False
    if mode == 'tv':
        tv = information['tv_data']
        for field in ('season', 'episode'):
            if (type(tv[field]) is not int or tv[field] < 1
                    or str(original[field]) != str(tv[field])):
                return False
        if original.get('order_digest', '') != (information.get('release_order') or {}).get('order_digest', ''):
            return False
    return True


def _filename_matches(row, information, years):
    from bobbi_core.movie_identity import declared_years
    from lib.utils.general.cinema_source_rank import automatic_filename_matches
    # Require positive year evidence for films. A bare title cannot
    # distinguish a remake from the selected catalogue work.
    if information['mode'] == 'movies':
        aliases = information.get('catalog_aliases') or [information.get('title'), information.get('query')]
        if not declared_years(row.title, aliases):
            return False
    return automatic_filename_matches(row, information, years)


def _swarm(row, information, years, *, alternative=False):
    from bobbi_core.pack_parser import detect_pack_scope
    from lib.utils.general.cinema_source_rank import source_preference
    btih = raw_bt_hash(row)
    if (btih is None or (not btih and (alternative or not row.url.startswith(('http://', 'https://'))))
            or row.type != 'Torrent' or row.isPack or row.requiresCatalogEpisodeProof
            or row.shareFailure or detect_pack_scope(row.title)['is_pack']
            or playback_choices(row) != dict(file_index=None, file_path=None)
            or not _filename_matches(row, information, years)):
        return None
    ranking = source_preference(row, information, movie_years=years)
    if ranking['reason'] or (alternative and ranking['caution']):
        return None
    return btih or source_identity(row)


def _alternative(window, source, failure):
    from lib.stock_player import LocalSourceUnavailable
    session, info = window.source_session, window.item_information
    account = validate_snapshot(window._picker_account)
    if account != info['_account'] or not _context(session, info) or not session.retry_enabled():
        return None
    key = session.key(source)
    if (session.confirmed != key or not 0 <= window.position < len(window._rendered_keys)
            or key != window._rendered_keys[window.position]):
        return None
    # No hidden, filtered-out, or newly discovered choices. Never leave
    # the transport the viewer chose.
    if isinstance(failure, LocalSourceUnavailable):
        years = getattr(session, 'movie_years', None)
        initial = _swarm(source, info, years)
        if not initial:
            return None
        for row in window.list_sources[window.position + 1:]:
            other = _swarm(row, info, years, alternative=True)
            if other and other != initial and not (source.url and source.url == row.url):
                return row
        return None
    from bobbi_core.share_failure import failure_value
    from lib.clients.catalog_providers import provider_for
    from lib.sources.source_presenter import alternate_share
    receipt = failure_value(failure)
    if not receipt or receipt['code'] != 'share_revoked' or not receipt.get('share_state'):
        return None
    failed = session.inspect(session.epoch, key)
    if failed is None or failed.shareState != receipt['share_state']:
        return None
    # Revoked links rank last. An exact same-file mirror can precede them.
    other = alternate_share(failed, window.list_sources, info, account)
    if (getattr(other, 'verifiedShareFile', False) is True and provider_for(other)
            and _filename_matches(other, info, getattr(session, 'movie_years', None))
            and not other.preparedResourceId and not getattr(other, 'directCloudKey', '')):
        return other
    return None


def known_revocation(window, source):
    """A later search may already carry a scoped revocation from the last play.

    Ordinary share registration is local. A newly revoked upstream link may
    only be discovered after handoff, too late for an automatic switch.
    """
    try:
        from bobbi_catalog.api import ShareError
        error = ShareError('share_revoked')
        error.share_state = source.shareState
        if _alternative(window, source, error) is not None:
            return error
    except (AttributeError, ImportError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    return None  # Keep the manual resolution path when no backup was proved.


def offer(window, source, failure, monitor, current):
    """Recheck after the countdown. A stale offer cannot select another row."""
    import xbmcgui
    from bobbi_platform.i18n import tr
    session = window.source_session
    proposal = _alternative(window, source, failure)
    if proposal is None or not current():
        return None
    key = session.key(proposal)
    fresh = session.inspect(session.epoch, key)
    if key not in window._rendered_keys or fresh is None or vars(fresh) != vars(proposal):
        return None
    position = window._rendered_keys.index(key)
    label = tr(None, '片源暂不可用 · 即将换源一次，按返回键取消',
               'Source unavailable · Trying one alternative · Back to cancel')
    title = proposal.title[:120].replace('[', '［').replace(']', '］')
    progress = xbmcgui.DialogProgress()
    try:
        progress.create(label, title)
        for tick in range(20):
            if progress.iscanceled() or not current() or monitor.waitForAbort(.1):
                return None
            progress.update(5 * (tick + 1), title)
        if progress.iscanceled() or not current() or _alternative(window, source, failure) is not proposal:
            return None
        # Downgrades, stricter file proof, or another winning duplicate may
        # have arrived while resolving the first source or during the offer.
        session.reopen()
        picked = session.capture(session.epoch, key, collect_siblings=True)
        if (picked is None or vars(picked) != vars(proposal) or progress.iscanceled() or not current()):
            return None
        return picked, position, key
    finally:
        progress.close()


def verify_local_file(window, source, data):
    """Verify the resolver's actual filename and swarm, independently of its card."""
    torrent = data.get('_torrent') or {}
    path = data.get('torrent_path')
    if (not isinstance(path, str) or not isinstance(torrent, dict) or not isinstance(torrent.get('file'), dict)
            or torrent['file'].get('path') != path or torrent.get('info_hash') != data.get('info_hash')):
        raise ValueError('ALTERNATIVE_TORRENT_CHANGED')
    name = re.split(r'[/\\]', path)[-1]
    file = copy(source)
    file.title = name
    if (data.get('resolved_backend') != 'local_torrserver' or data.get('file_evidence') != 'AUTO_VERIFIED_FILE'
            or data.get('info_hash') != raw_bt_hash(source) or not name
            or not _filename_matches(file, window.item_information, getattr(window.source_session, 'movie_years', None))):
        raise ValueError('ALTERNATIVE_FILE_NOT_VERIFIED')
