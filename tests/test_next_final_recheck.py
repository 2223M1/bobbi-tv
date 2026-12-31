"""Continuation candidates remain provisional until the final owned EOF check."""
from copy import deepcopy
from threading import Event

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from test_standard_session import actor, begin, preview
from test_standard_product import product, selected, handoff


@pytest.mark.parametrize('transport,recheck', [('bt', True), ('115', True), ('bt', False)])
def test_cached_next_is_rechecked_at_eof_and_only_final_result_opens_once(actor, transport, recheck):
    data = begin(actor)
    expected = dict(url='https://media.example/verified-115')
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    preview(actor.owner, dict(url='magnet:?cached'), proof=EpisodeProof(transport, recheck=recheck))
    calls = []
    def load(current, cancelled):
        calls.append(deepcopy(current))
        assert current.intent.final and not cancelled()
        return expected
    actor.owner.next_loader = load
    assert actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    actor.owner.tick(False)
    assert actor.opened == []
    actor.owner.worker.join(1)
    actor.owner.tick(False)
    actor.owner.tick(False)
    assert actor.opened == [expected]
    assert len(calls) == 1


@pytest.mark.parametrize('replacement', ['selection', 'account', 'stop', 'deadline'])
def test_final_recheck_cannot_publish_after_new_intent_account_or_deadline(actor, replacement):
    release = Event()
    data = begin(actor)
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    preview(actor.owner, dict(url='magnet:?cached'), proof=EpisodeProof('bt', recheck=True))
    def load(current, cancelled):
        release.wait(1)
        return dict(url='https://media.example/late')
    actor.owner.next_loader = load
    actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    actor.owner.tick(False)
    if replacement == 'selection': begin(actor, 'b' * 32)
    elif replacement == 'account': actor.account['epoch'] += 1
    elif replacement == 'stop': actor.owner.terminal(data['request_id'], 'STOPPED')
    else:
        actor.clock[0] += 20
        actor.owner.tick(False)
    release.set()
    actor.owner.worker.join(1)
    actor.owner.tick(False)
    assert actor.opened == []


def test_optional_subtitle_lookup_never_delays_final_verified_next(product, monkeypatch):
    data = selected(product)
    expected = dict(data, url='https://media.example/next', request_id='b' * 32)
    monkeypatch.setattr(product.module, 'next_data', lambda *args, **kwargs: expected)
    monkeypatch.setattr(product.module, 'discover', lambda *args: pytest.fail('optional subtitles must be background'))
    assert product.actor.next_with_subtitle(EpisodeHandoff.start(data, final=True), lambda: False) == expected


def test_provisional_bt_can_yield_to_cloud_only_after_resident_retry(actor):
    session = actor.owner
    data = begin(actor)
    assert session.observe(data['request_id'], data['url'], 40, 100)
    preview(session, dict(url='magnet:?cached'), proof=EpisodeProof('bt', recheck=True))
    ready = dict(url='https://media.example/cloud')
    calls = []

    def load(current, cancelled):
        calls.append(current.intent.final)
        return ready

    session.next_loader = load
    actor.clock[0] += 4
    session.tick(True)
    assert not calls and session.worker is None
    actor.clock[0] += 1
    session.tick(True)
    session.worker.join(1)
    session.tick(True)
    actor.clock[0] += 54
    assert session.observe(data['request_id'], data['url'], 99, 100)
    session.tick(True)
    assert session.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    session.tick(False)
    assert calls == [False] and actor.opened == [ready]


def test_same_request_id_cannot_import_the_previous_generations_preview(actor):
    session = actor.owner
    old = begin(actor)
    release = Event()
    checks = []

    def late(current, cancelled):
        release.wait(2)
        checks.append(cancelled())
        current.reply.order = []
        return dict(url='https://media.example/stale')

    session.next_loader = late
    assert session.observe(old['request_id'], old['url'], 99, 100)
    session.tick(True)
    new = begin(actor, url='https://media.example/other')
    assert session.observe(new['request_id'], new['url'], 99, 100)
    release.set()
    session.worker.join(1)
    fresh = dict(url='https://media.example/new')
    preview(session, fresh)
    assert session.terminal(new['request_id'], 'ENDED')
    actor.clock[0] += .3
    session.tick(False)
    assert checks == [True] and actor.opened == [fresh]
