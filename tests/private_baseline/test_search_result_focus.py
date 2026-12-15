"""Only a newly delivered foreground result can move focus past Kodi's parent."""
import sys
from types import SimpleNamespace

import pytest
from lib.utils.kodi.directory_focus import finish_results


@pytest.mark.parametrize('state,guard,command', [
    ('', 'ready', 'SetFocus(50,1,absolute)'),
    ('', 'from_retry', 'SetFocus(50,1,absolute)'),
    ('', 'retry_no_parent', 'SetFocus(50,0,absolute)'),
    ('online', 'ready', 'SetFocus(9080)'),
    ('empty', 'ready', 'SetFocus(9080)'),
    ('unindexed', 'ready', 'SetFocus(9080)'),
    ('error', 'ready', 'SetFocus(9080)'),
    ('unavailable', 'ready', 'SetFocus(9080)'),
    ('empty', 'hidden', None), ('', 'focused_result', None),
    ('', 'other_skin', None), ('', 'updating', None), ('online', 'dialog', None),
    ('', 'stale', None), ('error', 'stale', None), ('', 'abort', None),
])
def test_first_search_focus_is_scoped_to_the_directory(monkeypatch, state, guard, command):
    delivered, current, calls, turns = {}, {}, [], []

    def visible(expr):
        if 'Window.IsVisible(busydialog)' in expr:
            return guard != 'dialog'
        if expr == 'Control.IsVisible(9080)':
            return guard != 'hidden'
        if expr == 'Integer.IsGreater(Container(50).NumItems,0)':
            return True
        if expr == 'ListItem.IsParentFolder':
            return guard not in ('focused_result', 'retry_no_parent')
        if expr == 'Control.HasFocus(9080)':
            return guard == 'retry_no_parent'
        assert '[Control.HasFocus(50) | Control.HasFocus(9080)]' in expr
        assert 'Window.IsActive(videos)' in expr and 'Control.HasFocus(50)' in expr
        assert '!System.HasModalDialog' in expr and '!Container.IsUpdating' in expr
        assert 'String.IsEqual(Container.Property(Bobbi.FirstCard),' + current['Bobbi.FirstCard'] + ')' in expr
        return guard not in ('updating', 'dialog')

    def builtin(action, wait=False):
        if action != 'noop':
            calls.append(action)
            return
        assert wait is True
        turns.append(1)
        current.update(delivered)
        if guard == 'stale':
            current['Bobbi.FirstCard'] = 'another-directory'

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.other' if guard == 'other_skin' else 'skin.bobbi.cinema',
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: guard == 'abort', waitForAbort=lambda _: False),
        executebuiltin=builtin, getCondVisibility=visible,
        getInfoLabel=lambda _: current.get('Bobbi.FirstCard', '')))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setProperty=lambda h, k, v: delivered.__setitem__(k, v),
        endOfDirectory=lambda h, **kw: calls.append((h, kw))))
    finish_results(17, empty_state=state)
    assert delivered.get('Bobbi.Search.State', '') == state
    assert ('Bobbi.FirstCard' in delivered) == (guard != 'other_skin')
    assert calls == [(17, {'cacheToDisc': False})] + ([command] if command else [])
    assert len(turns) <= 2


@pytest.mark.parametrize('transition,expected_waits,focus', [
    ('busy', 2, True), ('layout', 2, True), ('late_ticket', 2, True),
    ('user_dialog', 0, False), ('user_moved', 0, False),
    ('replaced', 1, False), ('shutdown', 1, False), ('never_ready', 10, False),
])
def test_retry_waits_only_for_its_own_pending_view(monkeypatch, transition, expected_waits, focus):
    delivered, waits, actions = {}, [], []

    def visible(expr):
        if 'Window.IsVisible(busydialog)' in expr:
            return transition not in ('user_dialog', 'user_moved')
        if expr == 'Control.IsVisible(9080)':
            return transition != 'layout' or len(waits) >= 2
        assert 'String.IsEqual(Container.Property(Bobbi.FirstCard),' in expr
        return transition == 'layout' or (transition != 'never_ready' and len(waits) >= 2)

    def current(_):
        if transition == 'late_ticket' and len(waits) < 2:
            return ''
        if transition == 'replaced' and waits:
            return 'another-directory'
        return delivered['Bobbi.FirstCard']

    def pause(seconds):
        waits.append(seconds)
        return transition == 'shutdown'

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.bobbi.cinema',
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=pause),
        executebuiltin=lambda cmd, *a: actions.append(cmd),
        getInfoLabel=current, getCondVisibility=visible))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setProperty=lambda h, k, v: delivered.__setitem__(k, v),
        endOfDirectory=lambda h, **kw: None))
    finish_results(17, empty_state='error')
    assert waits == [.025] * expected_waits
    assert actions.count('noop') <= 2
    assert [a for a in actions if a != 'noop'] == (['SetFocus(9080)'] if focus else [])


@pytest.mark.parametrize('skin,prompted,inline', [
    ('skin.bobbi.cinema', False, True),
    ('skin.bobbi.cinema', True, False),
    ('skin.estuary', False, False),
])
def test_failed_search_retries_in_place_only_with_a_repeatable_query(monkeypatch, skin, prompted, inline):
    from unittest.mock import Mock
    from urllib.parse import parse_qs, urlsplit
    from lib.clients.tmdb import anime_fast_catalog as catalog
    listing = Mock()
    finish = Mock()
    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 17)
    monkeypatch.setattr(catalog, 'xbmcplugin', listing)
    monkeypatch.setattr(catalog, 'xbmcgui', Mock())
    monkeypatch.setattr(catalog, 'kodilog', Mock())
    monkeypatch.setattr(catalog, 'xbmc', SimpleNamespace(getSkinDir=lambda: skin, LOGWARNING=2))
    monkeypatch.setattr('lib.utils.kodi.directory_focus.finish_results', finish)
    assert catalog._render_directory(None, None, 'Search', 'videos', next_action='am6b_streaming_search',
                                     page=3, next_params={'section':'multi', 'query':'Twin & Twin'},
                                     prompted=prompted)
    if inline:
        listing.addDirectoryItems.assert_not_called()
        finish.assert_called_once_with(17, empty_state='unavailable')
    else:
        finish.assert_called_once_with(17)
        url, _, folder = listing.addDirectoryItems.call_args.args[1][0]
        assert folder
        assert parse_qs(urlsplit(url).query) == dict(action=['am6b_streaming_search'], section=['multi'],
                                                    query=['Twin & Twin'], page=['3'])
