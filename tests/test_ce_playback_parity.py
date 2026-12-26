"""Real standard session, opt-in local intake and file-level handoff."""
from types import SimpleNamespace

import pytest

from bobbi_core.account_readiness import AccountReadiness
from bobbi_core.ledger import Ledger
from bobbi_core.preparation_intake import Intake
from bobbi_core.preparation_host import Session, Lease
from test_accounts import logged_in
from test_standard_product import product, selected, handoff


@pytest.fixture
def parity(tmp_path, monkeypatch):
    clock = [1000.0]
    accounts, scope = logged_in(tmp_path)
    ledger = Ledger(tmp_path / 'resources.sqlite')
    session = object.__new__(Session)
    session.lease = Lease(accounts, scope)
    session.readiness = AccountReadiness('fixture', clock=lambda: clock[0])
    session.intake = Intake(ledger)
    session.next_work = 0
    intent = dict(request_id='a' * 32, purpose='current',
        media=dict(tmdb_id=1, kind='movie', season=0, episode=0, anime=False,
                   title='Fixture', release_title='Fixture.2025'),
        selected=dict(source_info_hash='b' * 40, torrent_file_id=1,
                      torrent_path='Fixture.2025.mkv', torrent_file_bytes=1000))
    try:
        yield SimpleNamespace(ledger=ledger, session=session, scope=scope, accounts=accounts, intent=intent)
    finally:
        ledger.close()


@pytest.mark.parametrize('change', ['none', 'manual', 'single', 'disabled', 'missing_id', 'file_mismatch', 'direct'])
def test_only_verified_matching_stock_video_can_submit_once(product, parity, change):
    p = parity
    product.account.update(p.scope)
    data = selected(product)
    file = dict(id=1, path='Fixture.2025.mkv', length=1000)
    data.update(mode='movies', ids={'tmdb_id':1}, title='Fixture', source_title='Fixture.2025',
                resolved_backend='local_torrserver', info_hash='b'*40, file_id=1, torrent_path=file['path'],
                _torrent=dict(info_hash='b'*40, file=file))
    if change in ('manual', 'single'):
        data['file_evidence'] = 'SOLE_ELIGIBLE_FILE' if change == 'single' else 'USER_CONFIRMED_FILE'
    elif change == 'missing_id':
        data['ids'] = {}
    elif change == 'file_mismatch':
        data['file_id'] = 2
    elif change == 'direct':
        data['resolved_backend'] = 'direct'
    owner = product.actor
    owner.host.preparation = p.session if change != 'disabled' else None
    calls = []
    def call(method, body):
        calls.append(method)
        # Each thread opens its own connection, as in the actual preparation host.
        assert body == p.intent
        with Ledger(p.ledger.path) as ledger:
            return Intake(ledger).accept(body)
    owner.prepared_session = SimpleNamespace(call=call)
    assert not calls
    handoff(product, data)
    if owner.prepare_worker:
        owner.prepare_worker.join(2)
        assert not owner.prepare_worker.is_alive()
    for _ in range(100):
        owner.tick()
    assert calls == (['prepare'] if change == 'none' else [])
    if calls:
        assert p.session.intake.status(data['request_id'])['state'] == 'queued'
        assert p.ledger.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 0
        assert not p.session.readiness.ready


def test_cached_font_lane_survives_cd2_outage(parity):
    p, calls = parity, []
    p.session.font_cache = True
    p.session.font_preflight = SimpleNamespace(request=lambda body: calls.append(body) or {'state':'pending'})
    assert p.session.dispatch('font_preflight', {'fixture':True})['state'] == 'pending'
    p.accounts.logout(p.scope)
    with pytest.raises(RuntimeError, match='REVOKED'):
        p.session.dispatch('font_preflight', {'fixture':True})
    assert calls == [{'fixture': True}]


def test_cloud_resolution_remains_blocked_while_dependency_unverified(parity):
    for operation in ('resolve', 'catalog_resolve'):
        assert parity.session.dispatch(operation, {})['reason'] == 'cloud_dependency_not_ready'


@pytest.mark.parametrize('playing', [False, True])
def test_local_font_warming_remains_idle_only_and_independent_of_cd2(parity, playing):
    session, calls = parity.session, []
    session.playing_probe = lambda:playing
    session.protection_lane = SimpleNamespace(tick=lambda:None)
    session.font_preflight = SimpleNamespace(tick=lambda:None)
    def resolve_tick(**kwargs):
        assert kwargs == dict(allow_submit=False)
    session.resolve_lane = session.direct_resolve = SimpleNamespace(tick=resolve_tick)
    session.future = None
    session.readiness = SimpleNamespace(begin=lambda:False, ready=False)
    session.next_fonts = 0
    session.font_cache = SimpleNamespace(next_byte_action=lambda:'local-font', warm_bytes=lambda *a:None)
    session._submit = lambda *args:calls.append(args)
    session.tick()
    assert len(calls) == (0 if playing else 1)
    if not playing:
        assert calls[0][0:2] == ('font_bytes', 'local-font')
        assert calls[0][-1]() is True
        parity.accounts.logout(parity.scope)
        assert calls[0][-1]() is False
