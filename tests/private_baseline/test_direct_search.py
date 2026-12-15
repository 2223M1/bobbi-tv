"""Direct search must not leak a private query or dispatch an unselected source."""
from contextlib import closing
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core import t4
from bobbi_platform import paths, t4_ui
from bobbi_platform.emby_dynamic import _profile_tag
from bobbi_platform.libraries import LibraryError, Registry, Source, import_catalog
from lib.cinema import search_groups as groups
from lib.cinema.video_addons import Preferences, PreferencesBusy
from lib.clients import cinema_ui


TERM = '私藏 "Twin" &q=别名, (2024) #1'
PUBLIC = 'bobbitv.search.last.multi'
ADDON = 'org.example.archive'


@pytest.fixture
def ui(tmp_path, monkeypatch):
    state = SimpleNamespace(root=tmp_path / 'A', history={PUBLIC: 'Online title'}, home={},
                            commands=[], prompts=[], inventory=[], confirmed=True, videos=False,
                            term=TERM, enabled=True, dialog=Mock(), folder='')
    real_binding = paths.ProfileBinding
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: real_binding(lambda key: state.root / key))
    state.binding = paths.ProfileBinding()
    state.prefs = Preferences(state.binding)
    state.db = state.binding.root() / 'libraries.sqlite3'
    state.dialog.select.return_value = -1
    state.modal = Mock()

    class Keyboard:
        def __init__(self, initial, title):
            state.prompts.append((initial, title))

        def doModal(self):
            state.modal()

        def isConfirmed(self):
            return state.confirmed

        def getText(self):
            assert state.confirmed, 'Cancelled keyboard contents must not be consumed'
            return state.term

    def inventory(method, params):
        assert method == 'Addons.GetAddons'
        assert params['enabled'] is True and params['type'] == 'xbmc.addon.video'
        assert TERM not in str(params) and 'query' not in params
        state.inventory.append(params)
        return {'addons': [
            dict(addonid=ADDON, name='Archive', enabled=state.enabled),
            dict(addonid='plugin.video.unmapped', name='Unmapped', enabled=True),
        ]}

    monkeypatch.setattr(groups, '_rpc', inventory)
    monkeypatch.setattr(groups, '_text', str)
    monkeypatch.setattr(cinema_ui, '_tr', lambda key, zh, en: zh)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        get_property=state.history.get, set_property=state.history.__setitem__))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getInfoLabel=lambda key: state.folder if key == 'Container.FolderPath' else '',
        Keyboard=Keyboard, executebuiltin=state.commands.append, getCondVisibility=lambda _: state.videos))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Dialog=lambda: state.dialog, Window=lambda _: SimpleNamespace(setProperty=state.home.__setitem__)))
    return state


def opened(ui, *, replace=False):
    command, = ui.commands
    prefix, suffix = ('Container.Update("', '")') if ui.videos else ('ActivateWindow(Videos,"', '",return)')
    if replace:
        suffix = '",replace)'
    assert command.startswith(prefix) and command.endswith(suffix)
    assert command.count('"') == 2 and TERM not in command
    assert ui.home == {'BobbiSection': 'search'}
    url = urlsplit(command[len(prefix):-len(suffix)])
    params = parse_qs(url.query, strict_parsing=True)
    assert all(len(values) == 1 for values in params.values())
    return url, {key: values[0] for key, values in params.items()}


@pytest.mark.parametrize('section', ['multi', 'movie', 'tv', 'anime_tv', 'anime_movie'])
@pytest.mark.parametrize('videos', [False, True])
def test_online_keyboard_goes_straight_to_the_requested_catalog(ui, section, videos):
    ui.videos = videos
    cinema_ui.search_prompt({'section': section})
    url, params = opened(ui)
    assert (url.scheme, url.netloc) == ('plugin', 'plugin.video.bobbi')
    assert params == dict(action='am6b_streaming_search', section=section, page='1', query=TERM)
    assert ui.history['bobbitv.search.last.' + section] == TERM
    assert not ui.inventory
    ui.dialog.select.assert_not_called()


@pytest.mark.parametrize('section', ['multi', 'personal', 'other'])
@pytest.mark.parametrize('confirmed,term', [(False, TERM), (True, '   '), (True, 'a\nb'), (True, '片' * 121)])
def test_cancel_empty_or_invalid_query_does_not_change_history_or_open_sources(ui, section, confirmed, term):
    ui.prefs.save(ADDON, search='/?q={title}')
    ui.confirmed, ui.term = confirmed, term
    cinema_ui.search_prompt({'section': section})
    assert not ui.commands and not ui.home and not ui.inventory
    assert ui.history == {PUBLIC: 'Online title'}
    ui.dialog.select.assert_not_called()


def test_personal_search_bound_to_current_profile_never_replaces_public_term(ui):
    from lib.utils.views.personal_catalog import _search_indexes

    cinema_ui.search_prompt({'section': 'personal'})
    url, params = opened(ui)
    assert url.netloc == 'plugin.video.bobbi'
    assert params == dict(action='personal_catalog', mode='search_scopes', text=TERM,
                          view='works', profile=_profile_tag(ui.binding.root()))
    assert not ui.inventory and ui.history == {PUBLIC: 'Online title'}
    ui.dialog.select.assert_not_called()
    ui.confirmed = False
    cinema_ui.search_prompt({'section': 'multi'})
    assert ui.prompts[-1][0] == 'Online title' and len(ui.commands) == 1

    ui.root = ui.root.parent / 'B'
    never = Mock(side_effect=AssertionError('A stale profile may not query the new indexes'))
    with pytest.raises(ValueError, match='CATALOG_QUERY_INVALID'):
        _search_indexes(params, 5, paths.ProfileBinding(), never, never, [])
    never.assert_not_called()


@pytest.mark.parametrize('section', ['personal', 'other'])
def test_private_prompt_accepts_120_printable_characters_and_does_not_update_history(ui, section):
    ui.term = '藏' * 120
    ui.dialog.select.return_value = 0
    cinema_ui.search_prompt({'section': section})
    url, params = opened(ui)
    if section == 'personal':
        assert params['text'] == ui.term
    else:
        assert url.scheme == 'videodb'
        assert json.loads(params['xsp'])['rules']['and'][0]['value'] == [ui.term]
    assert not ui.inventory and ui.history == {PUBLIC: 'Online title'}


@pytest.mark.parametrize('section', ['personal', 'other'])
def test_switching_profiles_in_keyboard_blocks_dispatch(ui, section):
    ui.modal.side_effect = lambda: setattr(ui, 'root', ui.root.parent / 'B')
    cinema_ui.search_prompt({'section': section})
    assert not ui.commands and not ui.home and not ui.inventory
    assert ui.history == {PUBLIC: 'Online title'}
    ui.dialog.select.assert_not_called()


def private_folder(ui, **fields):
    params = dict(mode='search_scopes', view='works', text=TERM, profile=_profile_tag(ui.binding.root()))
    params.update(fields)
    return groups.route('personal_catalog', **params)


@pytest.mark.parametrize('again', ['edit', 'retry'])
def test_library_edit_or_retry_uses_visible_term_and_replaces_only_current_directory(ui, again):
    ui.videos = True
    ui.folder = private_folder(ui, offset='8')
    ui.term = '新词 & 下一部'
    cinema_ui.search_prompt({'section': 'personal', 'again': again, 'query': 'Unrelated public term'})
    url, params = opened(ui, replace=True)
    assert url.netloc == 'plugin.video.bobbi'
    assert params == dict(action='personal_catalog', mode='search_scopes', view='works',
                          text=ui.term if again == 'edit' else TERM, profile=_profile_tag(ui.binding.root()))
    assert [initial for initial, _ in ui.prompts] == ([TERM] if again == 'edit' else [])
    assert not ui.inventory and ui.history == {PUBLIC: 'Online title'}
    ui.dialog.select.assert_not_called()


def test_cross_category_edit_uses_current_online_query_instead_of_unrelated_history(ui):
    ui.videos = True
    ui.folder = groups.route('am6b_streaming_search', section='multi', query=TERM, page=2)
    ui.term = 'New name'
    cinema_ui.search_prompt({'section':'multi', 'again':'edit'})
    assert ui.prompts[0][0] == TERM
    _, params = opened(ui, replace=True)
    assert params == dict(action='am6b_streaming_search', section='multi', query=ui.term, page='1')
    assert ui.history == {PUBLIC: ui.term}


def test_again_edit_never_copies_private_text_into_online_prompt(ui):
    ui.folder = private_folder(ui)
    cinema_ui.search_prompt({'section':'multi', 'again':'edit'})
    assert not ui.prompts and not ui.commands and ui.history == {PUBLIC: 'Online title'}


def test_cancelling_private_edit_does_not_navigate_or_overwrite_public_term(ui):
    ui.folder = private_folder(ui)
    ui.confirmed = False
    cinema_ui.search_prompt({'section': 'personal', 'again': 'edit'})
    assert ui.prompts[0][0] == TERM
    assert not ui.home and not ui.commands and ui.history == {PUBLIC: 'Online title'}


@pytest.mark.parametrize('again', ['edit', 'retry'])
@pytest.mark.parametrize('invalid', ['profile', 'foreign', 'action', 'mode', 'duplicate_profile', 'too_long'])
def test_private_repeat_does_not_reveal_another_profile_or_directory_query(ui, again, invalid):
    ui.videos = True
    ui.folder = private_folder(ui)
    if invalid == 'profile':
        ui.root = ui.root.parent / 'B'
    elif invalid == 'foreign':
        ui.folder = ui.folder.replace('plugin.video.bobbi', 'org.example.other')
    elif invalid == 'action':
        ui.folder = ui.folder.replace('personal_catalog', 'am6b_streaming_search')
    elif invalid == 'mode':
        ui.folder = private_folder(ui, mode='views')
    elif invalid == 'duplicate_profile':
        ui.folder += '&profile=someone-else'
    else:
        ui.folder = private_folder(ui, text='长' * 121)
    cinema_ui.search_prompt({'section': 'personal', 'again': again, 'query': 'No fallback'})
    assert not ui.commands and not ui.prompts and not ui.home and not ui.inventory
    assert ui.history == {PUBLIC: 'Online title'}


@pytest.mark.parametrize('choice,media', [(-1, None), (99, None), (0, 'movies'), (1, 'tvshows')])
def test_cancel_or_kodi_selection_never_resolves_third_party_title(ui, monkeypatch, choice, media):
    ui.prefs.save(ADDON, search='/lookup?q={title}')
    ui.dialog.select.return_value = choice
    ui.videos = True
    never = Mock(side_effect=AssertionError('unselected plugin'))
    monkeypatch.setattr(groups, 'destination', never)
    cinema_ui.search_prompt({'section': 'other'})
    never.assert_not_called()
    assert len(ui.inventory) == 1 and ui.history == {PUBLIC: 'Online title'}
    ui.dialog.select.assert_called_once()
    labels = ui.dialog.select.call_args.args[1]
    assert len(labels) == 3 and labels[-1] == 'Archive'
    assert TERM not in str(labels)
    if media:
        url, params = opened(ui)
        assert (url.scheme, url.netloc) == ('videodb', media)
        assert json.loads(params['xsp']) == dict(type=media, rules={'and': [
            {'field': 'title', 'operator': 'contains', 'value': [TERM]}]})
    else:
        assert not ui.commands and not ui.home


def test_selected_mapping_is_resolved_once_after_selection_and_encoded_as_one_value(ui):
    ui.prefs.save(ADDON, search='/lookup?title={title}&type=film')

    def select(_, rows):
        assert not ui.commands and len(ui.inventory) == 1
        assert 'Unmapped' not in rows
        return rows.index('Archive')

    ui.dialog.select.side_effect = select
    cinema_ui.search_prompt({'section': 'other'})
    url, params = opened(ui)
    assert (url.scheme, url.netloc, url.path) == ('plugin', ADDON, '/lookup')
    assert params == dict(title=TERM, type='film')
    assert len(ui.inventory) == 2 and ui.history == {PUBLIC: 'Online title'}


@pytest.mark.parametrize('change', ['profile', 'disabled', 'unmapped'])
def test_change_while_chooser_is_open_does_not_send_title(ui, change):
    ui.prefs.save(ADDON, search='/?q={title}')

    def select(_, rows):
        if change == 'profile':
            ui.root = ui.root.parent / 'B'
        elif 'Archive' not in rows:
            return -1
        elif change == 'disabled':
            ui.enabled = False
        else:
            ui.prefs.save(ADDON, search='')
        return rows.index('Archive')

    ui.dialog.select.side_effect = select
    cinema_ui.search_prompt({'section': 'other'})
    assert ui.history == {PUBLIC: 'Online title'} and not ui.commands and not ui.home
    if change == 'profile':
        assert len(ui.inventory) == 1
        ui.dialog.notification.assert_not_called()
    else:
        ui.dialog.notification.assert_called_once()


def test_busy_registry_and_plugin_preferences_keep_native_rows_and_retry(ui, monkeypatch):
    monkeypatch.setattr(groups, '_registered_rows', Mock(side_effect=[LibraryError('INVALID_DOCUMENT'), []]))
    monkeypatch.setattr(groups, 'available', Mock(side_effect=[PreferencesBusy(), []]))
    ui.dialog.select.side_effect = [2, 0]
    url = groups.choose_destination(TERM, ui.binding, ui.dialog)
    first, retried = ui.dialog.select.call_args_list
    assert first.args[1][2:] == ['91938', '91991']
    assert retried.args[1] == first.args[1][:2]
    assert url == groups.local_query('movies', TERM)
    assert not ui.commands and not ui.inventory


def test_busy_mapping_at_selection_returns_to_chooser_without_disclosure(ui, monkeypatch):
    ui.prefs.save(ADDON, search='/?q={title}')
    ui.dialog.select.side_effect = [2, -1]
    monkeypatch.setattr(groups, 'destination', Mock(side_effect=PreferencesBusy()))
    cinema_ui.search_prompt({'section': 'other'})
    ui.dialog.notification.assert_called_once_with('92002', '91991')
    assert ui.dialog.select.call_count == 2
    assert not ui.home and not ui.commands and ui.history == {PUBLIC: 'Online title'}


def test_profile_switch_after_local_selection_still_prevents_navigation(ui, monkeypatch):
    def choose(term, binding, dialog):
        target = groups.local_query('movies', term)
        ui.root = ui.root.parent / 'B'
        return target

    monkeypatch.setattr(groups, 'choose_destination', choose)
    cinema_ui.search_prompt({'section': 'other'})
    assert not ui.home and not ui.commands and ui.history == {PUBLIC: 'Online title'}


def test_registry_picker_preserves_emby_profile_and_catalog_revision_without_endpoints(ui):
    server = Source('b'*32, 'My Emby', 'media_server', 'https://emby.example.invalid', password='fixture-token',
                    metadata={'schema': 1, 'provider': 'emby', 'server_id': 's', 'user_id': 'u'})
    catalog = import_catalog(json.dumps(dict(schema='bobbi-library-v1', name='Family', items=[
        dict(title=TERM, id='a', year=1964, url='https://film.example.invalid/private-file')])))
    with closing(Registry(ui.db)) as reg:
        for source in (server, catalog):
            reg.save(source)
        for source in (server, catalog):
            ui.dialog.select.side_effect = lambda _, rows: rows.index(source.name)
            link = groups.choose_destination(TERM, ui.binding, ui.dialog)
            assert '.invalid' not in link and 'fixture-token' not in link and 'private-file' not in link
            parsed = urlsplit(link)
            assert parsed.netloc == 'plugin.video.bobbi.library'
            params = parse_qs(parsed.query)
            revision = reg.source_snapshot(source.id)[1]
            assert params['source'] == [source.id]
            if source == server:
                assert params['revision'] == [revision] and params['term'] == [TERM]
                assert params['profile'] == [_profile_tag(ui.binding.root())] and params['parent'] == ['search']
            else:
                assert params['action'] == ['catalog_search'] and params['q'] == [TERM]
                assert params['rev'] == [revision]
    assert not ui.inventory and not ui.commands


@pytest.fixture
def tvbox(ui):
    base = 'https://tvbox.example.invalid/config'
    config = dict(sites=[dict(type=4, key=key, name=key, searchable=int(key != 'Hidden'),
                              api=f'https://tvbox.example.invalid/{key}') for key in ('A', 'Hidden', 'B')])
    source = t4.preview(json.dumps(config).encode(), base).source(base)
    with closing(Registry(ui.db)) as reg:
        reg.save(source)
        yield reg, source, config, base


@pytest.mark.parametrize('index,site', [(2, 'all'), (3, '0'), (4, '2')])
def test_tvbox_only_opens_the_selected_group_or_searchable_site(ui, tvbox, index, site):
    reg, source, _, _ = tvbox
    ui.dialog.select.return_value = index
    cinema_ui.search_prompt({'section': 'other'})
    url, params = opened(ui)
    assert url.netloc == 'plugin.video.bobbi.library' and '.invalid' not in url.geturl()
    assert params == dict(action='t4_search', source=source.id, rev=reg.source_snapshot(source.id)[1],
                          site=site, q=TERM)
    assert not ui.inventory and ui.history == {PUBLIC: 'Online title'}


def test_tvbox_replacement_while_selecting_cannot_redirect_an_old_term(ui, tvbox, monkeypatch):
    reg, source, config, base = tvbox
    with monkeypatch.context() as patch:
        previous = reg.source_snapshot(source.id)[1]

        def replace(_, rows):
            assert len(rows) == 5 and not any('Hidden' in label for label in rows)
            config['sites'][2]['api'] = 'https://replacement.example.invalid/new'
            updated = t4.preview(json.dumps(config).encode(), base).source(base, previous=source)
            assert updated.id == source.id
            reg.save(updated)
            return next(i for i, label in enumerate(rows) if label.endswith(' · B'))

        ui.dialog.select.side_effect = replace
        url = groups.choose_destination(TERM, ui.binding, ui.dialog)
        assert reg.source_snapshot(source.id)[1] != previous
        assert url and '.invalid' not in url
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert params == dict(action='t4_search', source=source.id, site='2', rev=previous, q=TERM)
        finished = Mock()
        patch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(endOfDirectory=finished))
        patch.setattr(t4_ui, 'is_english', lambda: False)
        patch.setattr(t4_ui, 'read', lambda *_: pytest.fail('changed subscription contacted'))
        with pytest.raises(LibraryError, match='T4_CHANGED'):
            t4_ui.execute_directory(5, params, reg, lambda *_: pytest.fail('rendered stale item'))
        finished.assert_called_once_with(5, succeeded=False, cacheToDisc=False)
