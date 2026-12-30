"""The actual stock picker displays only the current exact source's typed error."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import share_failure as failure
from bobbi_core.source_list_session import SourceListSession
from test_portable_picker import picker

ROOT = Path(__file__).resolve().parents[1]


def source():
    return SimpleNamespace(type='Direct', indexer='自选源库 · 115分享', guid='sharelib:'+'e'*64,
        url='am6bsharelib://'+'e'*64, title='fixture.mkv', size=10, verifiedShareFile=True,
        infoHash='', debridType='')


def test_only_captured_exact_card_can_lose_verified_and_publish_cannot_revive_it():
    session = SourceListSession({'tmdb':1}, lambda rows:rows)
    card = source()
    assert session.publish(session.epoch, 'sharelib', [card], state='RUNNING')
    key = session.key(card)
    selected = session.capture(session.epoch, key)
    assert selected is not card
    assert not session.invalidate_share('wrong', selected)
    assert not session.invalidate_share(session.epoch, SimpleNamespace(**dict(vars(selected),size=11)))
    assert session.invalidate_share(session.epoch, selected)
    session.reopen()
    assert session.publish(session.epoch, 'sharelib', [card], state='COMPLETE')
    rows = session.snapshot()['entries']
    assert len(rows) == 1 and rows[0][0] == key and not rows[0][1].verifiedShareFile
    assert card.verifiedShareFile and selected.verifiedShareFile


@pytest.mark.parametrize('change', [
    'same', 'other_tuple', 'other_account', 'other_epoch', 'missing_receipt', 'unknown_code',
    'untyped', 'cancel', 'replacement', 'stale_window',
])
def test_resolver_failure_never_starts_playback_or_revives_a_stale_selection(picker, monkeypatch, change):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.catalog/lib'))
    from bobbi_catalog.api import ShareError
    media = 'tmdb:movie:42'
    session = SourceListSession({'media_key': media}, list)
    row = source()
    account = dict(account_id='115:' + 'd'*64, authenticated=True, epoch=3)
    selected = failure.card_tuple(vars(row), media)
    row.shareState = dict(failure.resolution_state(selected, account, 'share_revoked', 1), code='')
    assert session.publish(session.epoch, 'sharelib', [row])
    key = session.key(row)
    exact = session.capture(session.epoch, key)

    def resolve(_):
        if change == 'cancel':
            session.cancel()
        elif change == 'replacement':
            picker.actor.select('b'*32, picker.actor.current.account)
        elif change == 'stale_window':
            picker.window_props[picker.module.SELECTION] = 'b' * 32
        elif change == 'untyped':
            raise RuntimeError('share_revoked private media URL')
        elif change == 'missing_receipt':
            raise ShareError('identity_changed')
        code = 'private media URL' if change == 'unknown_code' else 'share_revoked'
        error = ShareError(code)
        if change == 'other_tuple':
            selected['size'] += 1
        owner = dict(account, account_id='115:' + 'f'*64) if change == 'other_account' else account
        if change == 'other_epoch':
            owner = dict(account, epoch=4)
        error.share_state = failure.resolution_state(selected, owner, error.code, 2)
        raise error

    win = picker.window([exact, None], resolve)
    win.source_session = session
    assert not picker.module.manual_modal(win, win.base_modal)
    assert not picker.opened
    assert not picker.dialogs and 'private media URL' not in win.last_error
    if change in ('cancel', 'replacement', 'stale_window'):
        assert not win._failed_source
    else:
        assert win._failed_source[1] == win.last_error and win.last_error
    if change == 'replacement':
        assert picker.actor.current_request('b'*32)
    if change == 'same':
        assert failure.message('share_revoked') == win.last_error
    [(visible_key, visible)] = session.snapshot()['entries']
    assert visible_key == key
    assert getattr(visible, 'shareFailure', '') == ('share_revoked' if change == 'same' else '')
    assert visible.verifiedShareFile == (change != 'same')
