"""Only a confirmed stock picker click may retry an interrupted 115 status read."""
import json
import sys

import pytest

from bobbi_core.capabilities import descriptor
from bobbi_core.public_torrent import source_origin
from bobbi_platform.prepared_sessions import PreparedSession
from test_bobbi_torrent_adapter import BackendError, HASH, MAGNET
from bobbi_torrent.entry import failure_log
from test_portable_picker import picker, source


@pytest.mark.parametrize('fault,expected,attempts', [
    ('ready', 'magnet', 1), ('file_index', 'magnet', 1),
    ('timeout', 'magnet', 2),
    ('reset', 'magnet', 2),
    ('busy', 'magnet', 2),
    ('exhausted', 'ping_timeout', 1),
    ('late', 'ping_timeout', 2),
    ('down', 'ping_transport', 2),
    ('replaced', 'ping_transport', 1),
    ('changed_source', 'ping_timeout', 1),
    ('changed_account', 'ping_rejected', 1),
    ('changed_profile', 'ping_rejected', 1),
    ('wrong_owner', 'service_account', 1),
    ('starting', 'service', 1),
    ('refresh', 'magnet', 1),
    ('checking', 'dependency_checking', 1),
    ('unavailable', 'dependency_unavailable', 1),
    ('mismatch', 'dependency_account', 1),
    ('absent', 'dependency_unknown', 1),
    ('context', None, 1),
])
def test_one_bound_session_shares_status_budget_and_refuses_changed_or_unready_answers(
        picker, tmp_path, monkeypatch, fault, expected, attempts):
    owner = dict(account_id='115:' + 'a' * 64, epoch=2, authenticated=True)
    account, profile, now, budgets, logs = dict(owner), [True], [10.], [], []
    card = source(type='Torrent', indexer='Jackett', guid='', url=MAGNET,
                  publicBtOrigin=source_origin('knaben', MAGNET), infoHash=HASH)

    if fault == 'file_index':
        card.stremioMetadata = {'fileIdx': 0}

    def call(action, body, timeout):
        if action == 'account_status':
            return dict(account)
        assert action == 'preparation' and body['method'] == 'ping' and body['account'] == owner
        budgets.append(timeout)
        if fault == 'replaced':
            raise OSError('RUNTIME_INSTANCE_CHANGED')
        if fault == 'down' or fault == 'busy' and len(budgets) == 1:
            raise OSError('Local service temporarily unavailable')
        if fault == 'reset' and len(budgets) == 1:
            raise ConnectionResetError('private fixture')
        if len(budgets) == 1 and fault in ('timeout', 'late', 'context', 'exhausted',
                                         'changed_source', 'changed_account', 'changed_profile'):
            now[0] += .31 if fault == 'exhausted' else .15
            if fault == 'changed_account':
                account['epoch'] += 1
            if fault == 'changed_profile':
                profile[0] = False
            if fault == 'changed_source':
                card.url += '&token=private'
            raise TimeoutError('private fixture')
        if fault == 'late':
            now[0] += .16
        dependency = {'checking': dict(state='CHECKING', ready=False),
                      'refresh': dict(state='CHECKING', ready=True),
                      'unavailable': dict(state='DEPENDENCY_UNAVAILABLE', ready=False, error='private fixture'),
                      'mismatch': dict(state='ACCOUNT_MISMATCH', ready=False),
                      'absent': None}.get(fault, dict(state='READY', ready=True))
        return dict(component=descriptor(), state='STARTING' if fault == 'starting' else 'RUNNING',
                    account=dict(owner, epoch=3) if fault == 'wrong_owner' else owner, dependency=dependency)

    window = picker.window([])
    window._picker_account = owner
    window.prepared_session = PreparedSession(tmp_path, call, owner, lambda: profile[0])
    monkeypatch.setattr(picker.module, 'monotonic', lambda: now[0])
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGINFO', 1, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'log', lambda text, level: logs.append(text), raising=False)
    available = picker.module.offline_115_available(window, card, selected=fault != 'context')
    assert available is (expected == 'magnet') and len(budgets) == attempts
    if fault == 'context':
        assert not logs
        return
    assert budgets[0] <= .2
    if fault in ('timeout', 'late'):
        assert budgets[1] <= .150001  # Float subtraction at 10.3 - 10.15.
    assert len(logs) == 1 and 'reason=' + expected in logs[0]
    assert 'private' not in logs[0] and owner['account_id'] not in logs[0] and HASH not in logs[0]


@pytest.mark.parametrize('field', ['session_missing', 'picker_account', 'origin', 'trackers'])
def test_ineligible_click_never_pings_or_discloses_the_source(picker, monkeypatch, field):
    from types import SimpleNamespace
    scope = dict(account_id='115:' + 'a' * 64, epoch=2, authenticated=True)
    window = picker.window([])
    window._picker_account = scope
    window.prepared_session = SimpleNamespace(account=scope, call=lambda *a, **kw: pytest.fail('unexpected ping'))
    link = MAGNET + ('&tr=https%3A%2F%2Fexample.org%2Fprivate%2Fannounce' if field == 'trackers' else '')
    card = source(type='Torrent', indexer='Jackett', guid='', url=link,
                  publicBtOrigin=source_origin('knaben', link), infoHash=HASH)
    if field == 'session_missing':
        window.prepared_session = None
    if field == 'picker_account':
        window._picker_account = dict(scope, epoch=1)
    if field == 'origin':
        card.url += '&dn=private'
    logs = []
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGINFO', 1, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'log', lambda text, level: logs.append(text), raising=False)
    assert not picker.module.offline_115_available(window, card, selected=True)
    assert logs == ['[BOBBI-115-PICK] available=0 reason=' + field + ' retry=0']


def test_local_opening_receipt_accepts_only_known_offline_outcomes():
    for state in ('not_requested', 'unverified_download', 'manual_file', 'offline_timeout', 'offline_unavailable',
                  'https://secret.invalid'):
        record = failure_log(BackendError('TORRENT_STAGE_OBSERVED', diagnostic=dict(
            stage='final_selection', offline_115=state)))
        value = json.loads(record.split(' detail=')[1])
        assert value.get('offline_115') == (None if 'secret' in state else state)
