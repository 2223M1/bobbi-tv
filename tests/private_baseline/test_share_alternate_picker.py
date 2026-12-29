"""A revoked 115 share can change the picker cursor, never the selected file."""
from types import SimpleNamespace

import pytest

from bobbi_core import share_failure as failure
from bobbi_core.source_list_session import SourceListSession
from lib.domain.torrent import TorrentStream, catalog_identity
from lib.gui import source_select as ui
from lib.sources.source_presenter import alternate_share
from lib.utils.general.cinema_source_rank import rank_sources
from test_source_incremental_ui import window


ACCOUNT = dict(account_id='test', authenticated=True, epoch=7)
CONTEXT = dict(ids=dict(tmdb_id=42), mode='tv', tv_data=dict(season=1, episode=3))


def share(n, code='', verified=False):
    guid = 'sharelib:' + str(n)*64
    row = TorrentStream(type='Direct', indexer='自选源库 · 115', guid=guid,
                        url='am6bsharelib://' + guid[9:], title='Fixture.S01E03.1080p.WEB-DL.mkv',
                        size=2**30, shareFailure=code, catalogIdentity=catalog_identity(42, 'tv', 1, 3))
    identity = failure.card_tuple(vars(row), 'tv:42:1:3')
    row.shareState = dict(failure.resolution_state(identity, ACCOUNT, 'share_revoked', n), code=code)
    row.verifiedShareFile = verified
    return row


@pytest.mark.parametrize('change', ['account', 'epoch', 'logout', 'size', 'title', 'episode',
                                    'same', 'stale', 'unscoped', 'failed', 'identity_changed'])
def test_alternate_requires_the_exact_work_version_and_scoped_receipts(change):
    failed, other = share(1, 'share_revoked'), share(2, verified=True)
    account = dict(ACCOUNT)
    if change == 'account':
        account['account_id'] = 'other'
    elif change == 'epoch':
        account['epoch'] += 1
    elif change == 'logout':
        account['authenticated'] = False
    elif change == 'size':
        other.size += 1
    elif change == 'title':
        other.title = 'Fixture.S01E03.1080p.BluRay.mkv'
    elif change == 'episode':
        other.catalogIdentity['episode'] += 1
    elif change == 'same':
        other = share(1)
    elif change == 'stale':
        other.shareState['tuple'] = failed.shareState['tuple']
    elif change == 'unscoped':
        other.shareState = {}
    elif change == 'failed':
        other = share(2, 'share_revoked')
    else:
        failed = share(1, 'identity_changed')
    assert alternate_share(failed, [other], CONTEXT, account) is None


@pytest.mark.parametrize('case', ['remembered', 'new_search', 'late', 'moved', 'filtered', 'switched'])
def test_revoked_link_reopens_on_eligible_backup_only_for_manual_confirmation(window, monkeypatch, case):
    monkeypatch.setattr(ui, 'get_setting', lambda *args: '0')
    monkeypatch.setattr(ui, 'kodilog', lambda *args, **options: None)
    failed, untested, checked = share(1, 'share_revoked'), share(2), share(3, verified=True)
    live = dict(ACCOUNT)
    reader = SimpleNamespace(account_scope=lambda **kw: live)
    session = SourceListSession(CONTEXT, lambda rows: rank_sources(rows, CONTEXT),
                                limit=1, share_reader=reader)
    window.source_session = session
    window.item_information = CONTEXT
    window._picker_account = ACCOUNT
    window._source_interacted = window._selection_locked = False
    window._filters, window.list_sources, window._restore_position = {}, [], None
    window._auto_select_pending = False
    window._source_revision, window.last_error = -1, ''
    window.getControlList = lambda _: window.display_list
    window._refresh_frontend_metadata = lambda **kwargs: None
    picks = []
    window._resolve_item = lambda row, **kwargs: picks.append(row.guid)
    if case == 'filtered':
        window.filter_applied = True
        window._filtered_rows = lambda rows: [r for r in rows if r.guid != checked.guid]
    if case == 'switched':
        live['epoch'] += 1
    if case == 'remembered':
        window._restore_key = session.key(failed)
    else:
        session.revoked_hint = failure.recovery_hint(ACCOUNT, failed.shareState['tuple'])
    late = case in ('late', 'moved')
    session.publish(session.epoch, 'initial', [untested] if late else [failed, untested, checked])
    window.onInit()
    if late:
        if case == 'moved':
            window.handle_action(4, 1000)
        session.publish(session.epoch, 'later', [failed, checked])
        window._refresh_progressive_sources()
    assert not picks and session.confirmed is None and not window._auto_select_pending
    card = window.display_list.getSelectedItem()
    if case in ('switched', 'moved'):
        assert card.getProperty('recommendation_status') != '同版备选'
        return
    target = untested if case == 'filtered' else checked
    assert card.getProperty('source_key') == session.key(target)
    assert card.getProperty('recommendation_status') == '同版备选'
    assert session.inspect(session.epoch, session.key(failed)).shareFailure == 'share_revoked'
    window.onClick(1000)
    assert picks == [target.guid]
