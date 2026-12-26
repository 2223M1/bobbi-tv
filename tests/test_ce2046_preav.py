"""No AV event may be inferred from a submitted stock-Kodi item."""
from types import SimpleNamespace

import pytest

from bobbi_platform.standard_session import StandardSession
from test_standard_session import actor, begin
from test_standard_product import product


@pytest.mark.parametrize('playing', [False, True])
def test_start_budget_retires_only_the_unconfirmed_request(actor, playing):
    data = begin(actor)
    actor.clock[0] += StandardSession.START_TIMEOUT - .01
    actor.owner.tick(playing)
    assert actor.owner.current_request(data['request_id'])
    actor.clock[0] += .02
    actor.owner.tick(playing)
    assert not actor.owner.current_request(data['request_id'])
    assert actor.owner.current['startup_expired'] is not playing
    assert not actor.owner.observe(data['request_id'], data['url'], 100, 100)
    assert not actor.saved and not actor.opened


@pytest.mark.parametrize('change', ['av', 'other_item', 'account', 'new_request', 'cancel'])
def test_before_start_stale_work_never_claims_a_new_playback_or_offers_old_ui(actor, change):
    data = begin(actor)
    actor.clock[0] += StandardSession.START_TIMEOUT - .01
    if change == 'av':
        assert actor.owner.observe(data['request_id'], data['url'], 0, 100)
    elif change == 'other_item':
        assert not actor.owner.observe('c'*32, data['url'], 0, 100)
    elif change == 'account':
        actor.account['epoch'] += 1
    elif change == 'new_request':
        begin(actor, 'b'*32)
    else:
        actor.owner.dispatch(dict(operation='cancel', request_id=data['request_id']))
    actor.clock[0] += 1
    actor.owner.tick(playing=change in ('av', 'other_item'))
    assert not actor.owner.current.get('startup_expired')
    assert actor.owner.current_request(data['request_id']) is (change == 'av')
    assert actor.owner.current_request('b'*32) is (change == 'new_request')
    assert len(actor.saved) == int(change == 'av') and not actor.opened


@pytest.mark.parametrize('prefetch,autoplay', [(False, False), (False, True), (True, False), (True, True)])
def test_prefetch_and_auto_continue_are_separate_choices(actor, prefetch, autoplay):
    data = begin(actor)
    calls = []
    def load(parent, cancelled):
        calls.append(parent.get('_continuation_final', False))
        return {'url': 'https://fixture.invalid/next'}
    actor.owner.next_loader = load
    actor.owner.next_policy = lambda early: prefetch if early else autoplay
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    actor.owner.tick(True)
    if prefetch:
        actor.owner.worker.join(1)
        actor.owner.tick(True)
    assert calls == ([False] if prefetch else [])
    assert actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    actor.owner.tick(False)
    if autoplay and not prefetch:
        actor.owner.worker.join(1)
        actor.owner.tick(False)
        assert calls == [True]
    assert len(actor.opened) == int(autoplay)


def test_off_after_prefetch_prevents_the_prepared_item_from_opening(actor):
    data = begin(actor)
    actor.owner.next_loader = lambda *_: {'url': 'https://fixture.invalid/next'}
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    actor.owner.tick(True)
    actor.owner.worker.join(1)
    actor.owner.tick(True)
    assert actor.owner.current['next_data']
    actor.owner.next_policy = lambda early: False
    assert actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .4
    actor.owner.tick(False)
    assert actor.opened == [] and actor.owner.current['state'] == 'retired'


def test_service_reads_both_distinct_preferences(product, monkeypatch):
    import sys
    values = {'cinema_continuity_enabled': True, 'autoscrape_next_episode': False}
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=values.get))
    assert product.module._next_enabled(True) is False
    assert product.module._next_enabled(False) is True
    values.update(cinema_continuity_enabled=False, autoscrape_next_episode=True)
    assert product.module._next_enabled(True) is True
    assert product.module._next_enabled(False) is False
