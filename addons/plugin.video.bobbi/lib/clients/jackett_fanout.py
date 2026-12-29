"""Bounded fan-out with explicit outcomes and streamed response ownership."""
import time

from bobbi_core.search_completion import SearchCompletion, SearchResults
from lib.clients.fanout_diagnostics import new_receipt, observe, transport_tasks


class _TransportFailure(RuntimeError):
    """Identify socket/worker failures separately from errors raised by the picker."""


def _events(*args, **kwargs):
    try:
        from lib.clients.portable_http import iter_events
        yield from iter_events(*args, **kwargs)
    except Exception as error:
        raise _TransportFailure(type(error).__name__) from error


def _fetch_batch(session, urls, budget=8.0, *, deadline=None, cancelled=None,
                      mode='rss', max_response_bytes=4 * 1024 * 1024, request_timeout=2.0,
                      on_response=None, slot_factory=None, local_jackett=False):
    deadline = min(deadline if deadline is not None else float('inf'),
                   time.monotonic() + min(30.0, max(0.0, float(budget))))
    receipt = new_receipt(urls)
    if receipt is not None and cancelled is not None:
        receipt.user_cancel_observability = 'caller_callback'
    cancelled = cancelled or (lambda: False)
    tasks = list(transport_tasks(urls, receipt))
    outcomes = [None] * len(tasks)
    started = set()
    station_faults = set()
    refused = 0
    transport_failed = False
    pending_exception = None
    try:
        for ordinal, state, reason, response in _events(
                session, [task[1] for task in tasks], deadline, cancelled, mode, max_response_bytes,
                request_timeout=request_timeout, slot_factory=slot_factory, local_jackett=local_jackett):
            row = tasks[ordinal][2]
            if state == 'started':
                started.add(ordinal)
                observe(receipt, 'start', row)
                continue
            if state == 'exception' and isinstance(response, BaseException):
                observe(receipt, 'terminal', row, state, reason)
                pending_exception = pending_exception or response
                continue
            if state not in ('succeeded', 'failed', 'skipped', 'timed_out') or outcomes[ordinal] is not None:
                raise ValueError('Invalid HTTP terminal event')
            outcomes[ordinal] = state, response if state == 'succeeded' else None
            if reason == 'local_connection_refused':
                refused += 1
            elif ordinal in started and state in ('failed', 'timed_out') and reason != 'shared_deadline':
                station_faults.add(ordinal)
            observe(receipt, 'terminal', row, state, reason, getattr(response, 'status_code', None))
            if state == 'succeeded':
                response._bobbi_query_url = tasks[ordinal][1]
            if state == 'succeeded' and on_response is not None and not cancelled() and time.monotonic() < deadline:
                # Parse a completed sibling while slower requests are still in
                # flight. Rebinding uses actual ordinals, never arrival order.
                observe(receipt, 'bind_responses', [item or (None, None) for item in outcomes])
                index = sum(item is not None and item[1] is not None for item in outcomes[:ordinal])
                observe(receipt, 'parse_start', index)
                try:
                    parsed = on_response(response)
                except BaseException:
                    observe(receipt, 'parse_end', index, exception=True)
                    raise
                observe(receipt, 'parse_end', index, parsed)
    except _TransportFailure as error:
        transport_failed = str(error)
    except BaseException:
        observe(receipt, 'aborted')
        observe(receipt, 'emit', 'transport_exception')
        raise
    if pending_exception is not None:
        observe(receipt, 'aborted')
        observe(receipt, 'emit', 'transport_exception')
        raise pending_exception
    for ordinal, outcome in enumerate(outcomes):
        if outcome is not None:
            continue
        if cancelled():
            state, reason = 'skipped', 'caller_cancelled'
        elif transport_failed:
            state, reason = 'failed', 'worker_' + transport_failed
        elif ordinal in started:
            state, reason = 'timed_out', 'shared_deadline'
        else:
            state, reason = 'skipped', 'budget_before_start'
        outcomes[ordinal] = state, None
        observe(receipt, 'terminal', tasks[ordinal][2], state, reason)
    counts = {state: sum(outcome == state for outcome, _ in outcomes)
              for state in ('succeeded', 'failed', 'skipped', 'timed_out')}
    from urllib.parse import urlsplit
    from bobbi_core.library_labels import PUBLIC_STATIONS
    failed_stations = set()
    for ordinal in station_faults:
        path = urlsplit(tasks[ordinal][1]).path.split('/')
        if len(path) >= 5 and path[-5] == 'indexers' and path[-4] in PUBLIC_STATIONS:
            failed_stations.add(path[-4])
    result = SearchResults([response for _, response in outcomes if response is not None],
                           SearchCompletion(len(outcomes), failed_stations=tuple(sorted(failed_stations)),
                                            local_refused=0 < refused == len(started), **counts))
    observe(receipt, 'bind_responses', outcomes)
    result.fanout_receipt = receipt
    return result


def fetch_independent(session, urls, budget=8.0, *, deadline=None, cancelled=None,
                      mode='rss', max_response_bytes=4 * 1024 * 1024, request_timeout=2.0,
                      on_response=None, slot_factory=None, local_jackett=False):
    return _fetch_batch(session, urls, budget, deadline=deadline, cancelled=cancelled,
                        mode=mode, max_response_bytes=max_response_bytes, request_timeout=request_timeout,
                        on_response=on_response, slot_factory=slot_factory, local_jackett=local_jackett)


def fetch_inventory(session, url, deadline, cancelled, *, slot_factory=None, local_jackett=False):
    return _fetch_batch(session, [url], deadline=deadline, cancelled=cancelled,
                             mode='inventory', max_response_bytes=256 * 1024, slot_factory=slot_factory,
                             local_jackett=local_jackett)
