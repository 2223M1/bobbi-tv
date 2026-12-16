"""Real catalogue/Stremio conversion must survive the whole picker projection."""
from types import SimpleNamespace

import pytest

from bobbi_core import sharelib_catalog
from bobbi_core.source_list_session import SourceListSession
from lib.clients.stremio.addon_client import StremioAddonClient
from lib.domain.torrent import TorrentStream
from lib.utils.general.cinema_source_rank import rank_sources
from lib.utils.general.processors import PreProcessBuilder
from test_ce2015_list_binding import QueuedControl
from test_source_incremental_ui import window


def stremio_rows():
    client = object.__new__(StremioAddonClient)
    client.addon = SimpleNamespace(transport_name='stremio', key=lambda: 'fixture',
        manifest=SimpleNamespace(name='Fixture', id='org.fixture'))
    client.display_name, client.instance_label, client.indexer_name = 'Fixture', '', 'Stremio'
    common = dict(infoHash='a' * 40, fileIdx=0, title='Sintel.2010.1080p.mkv',
                  behaviorHints=dict(filename='Sintel.2010.1080p.mkv', videoSize=1000000000))
    return client.parse_response(dict(streams=[dict(common, subtitles=[dict(id=lang, lang=lang,
        url='https://fixture.invalid/' + lang + '.srt')]) for lang in ('eng', 'zho')]))


def test_filter_keeps_parsed_http_rows_ready_without_rebuilding_unchanged_badges(window, monkeypatch):
    from lib.api.stremio.addon_manager import Addon
    from lib.gui import source_select as ui
    addon = Addon('https://fixture.invalid/manifest.json', 'stremio',
                  SimpleNamespace(name='Example catalogue', id='org.example.catalogue'))
    client = StremioAddonClient(addon, cache_backend={})
    rows = client.parse_response({'streams': [
        dict(url='https://fixture.invalid/' + str(i) + '.mp4',
             behaviorHints={'filename':'Movie.1080p.' + str(i) + '.mp4'}) for i in range(4)]})
    assert len(rows) == 4 and all(r.indexer == 'Example' and r.type == 'Stremio' for r in rows)
    window.source_session = SourceListSession({'mode':'movie'}, lambda entries: entries)
    window.sources, window.item_information = rows, {'mode':'movie', 'title':'Movie'}
    window._recommended_key = window.source_session.key(rows[0])
    window.populate_sources_list()
    old = list(window.display_list.items)
    parsed = []
    original = ui.parse_release_badges
    def count(title, **kwargs):
        parsed.append(title)
        return original(title, **kwargs)
    monkeypatch.setattr(ui, 'parse_release_badges', count)
    window.filter_applied, window.filtered_sources = True, rows[1:]
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items == old[1:]
    assert len(parsed) == 1  # Only the newly promoted recommendation changed.
    assert old[1].getProperty('recommendation_status') == '推荐'
    assert not old[2].getProperty('recommendation_status')
    assert all(not card.getProperty('recommendation_reason') for card in old[1:])


@pytest.mark.parametrize('eager', [False, True])
def test_late_same_file_with_different_subtitle_attachment_keeps_both_choices(window, eager):
    english, chinese = stremio_rows()
    english.seeders = chinese.seeders = 5
    assert english.title == chinese.title and english.infoHash == chinese.infoHash
    assert english.streamSubtitles != chinese.streamSubtitles
    # Admission previously discarded the second choice before rank_sources,
    # despite the final ranking projection preserving differing attachments.
    assert len(PreProcessBuilder([english, chinese]).remove_duplicates().get_results()) == 2
    context = window.item_information = dict(mode='movies', title='Sintel')
    control = window.display_list = QueuedControl(eager)
    session = window.source_session = SourceListSession(context, lambda rows: rank_sources(rows, context))
    def refresh():
        window.sources = [source for _, source in session.snapshot(full=True, pin_focus=False)['entries']]
        window.populate_sources_list(incremental=bool(getattr(window, '_rendered_keys', [])))
        control.dispatch()
    session.publish(session.epoch, 'first-addon', [english])
    refresh()
    selected = control.getSelectedItem()
    session.focus(selected.getProperty('source_key'), 0)
    session.publish(session.epoch, 'later-addon', [chinese])
    refresh()
    assert len(control.gui_items) == 2
    assert session.key(chinese) == control.gui_items[0].getProperty('source_key')
    assert control.getSelectedItem() is selected
    captured = session.capture(session.epoch, selected.getProperty('source_key'))
    assert captured.streamSubtitles == english.streamSubtitles
    assert captured.stremioMetadata == english.stremioMetadata


def test_same_stremio_choice_still_coalesces_after_copy_and_key_order_change():
    from copy import deepcopy
    first = stremio_rows()[0]
    second = deepcopy(first)
    second.stremioMetadata = dict(reversed(list(second.stremioMetadata.items())))
    session = SourceListSession({}, lambda rows: rows)
    assert session.key(first) == session.key(second)
    session.publish(session.epoch, 'a', [first])
    session.publish(session.epoch, 'b', [second])
    assert len(session.snapshot()['entries']) == 1


def test_partial_provider_cache_refresh_keeps_different_subtitle_choices():
    from bobbi_core.provider_cache import ProviderResultCache
    from bobbi_core.search_completion import SearchCompletion, SearchResults
    values = {}
    backend = SimpleNamespace(get=values.get, set=lambda key, value, ttl: values.__setitem__(key, value))
    cache = ProviderResultCache(backend, 'same-film', hours=1)
    english, chinese = stremio_rows()
    partial = SearchCompletion(planned=2, succeeded=1, timed_out=1)
    cache.put('stremio', 'title', SearchResults([english], partial))
    cache.put('stremio', 'title', SearchResults([chinese], partial))
    rows = cache.get('stremio', 'title')
    assert len(rows) == 2
    assert [row.streamSubtitles for row in rows] == [english.streamSubtitles, chinese.streamSubtitles]


@pytest.mark.parametrize('field,value', [
    ('stremioMetadata', {'fileIdx': 0, 'filename': 'same.mkv',
                         'behaviorHints': {'proxyHeaders': {'request': {'User-Agent': 'other'}}}}),
    ('streamSubtitles', [{'lang': 'zho', 'url': 'https://fixture.invalid/other.srt'}]),
    ('localSubtitles', ['/fixture/other.ass']),
    ('preparedSubtitle', {'artifact': 'other-local-subtitle'}),
])
def test_playback_attachment_and_nested_hint_variants_keep_separate_stable_keys(field, value):
    from copy import deepcopy
    first = stremio_rows()[0]
    second = deepcopy(first)
    setattr(second, field, value)
    session = SourceListSession({}, lambda rows: rows)
    assert session.key(first) != session.key(second)
    assert session.key(second) == session.key(deepcopy(second))


@pytest.mark.parametrize('field,value', [('name', 'Renamed provider'), ('title', 'Updated card'),
    ('description', 'Updated seed count and note'), ('size', 1000000001),
    ('meta', {'indexer': 'New display label'}), ('url', 'https://fixture.invalid/rotating?token=two')])
def test_torrent_display_metadata_and_unused_url_do_not_create_another_choice(field, value):
    from copy import deepcopy
    first = stremio_rows()[0]
    second = deepcopy(first)
    second.stremioMetadata[field] = value
    session = SourceListSession({}, lambda rows: rows)
    assert session.key(first) == session.key(second)
    session.publish(session.epoch, 'first', [first])
    key = session.key(first); session.focus(key, 0)
    session.publish(session.epoch, 'later', [second])
    assert len(session.snapshot()['entries']) == 1 and session.focus_key == key


@pytest.mark.parametrize('verified,failure,same_bytes,same_edition,expected', [
    (True, '', True, True, 1), (False, '', True, True, 2),
    (True, 'share_revoked', True, True, 2), (True, '', False, True, 2),
    (True, '', True, False, 2),
])
def test_current_catalogue_converter_hides_only_verified_exact_bt_copy(
        verified, failure, same_bytes, same_edition, expected):
    name = 'Movie.2020.1080p.WEB-DL.x264.mkv'
    row = dict(key='b' * 64, name=name, size=1000000000)
    cloud = TorrentStream(**sharelib_catalog.fields(row))
    cloud.catalogIdentity = dict(mode='movies', tmdb_id='1')
    cloud.verifiedShareFile, cloud.shareFailure = verified, failure
    bt = TorrentStream(title=name if same_edition else name.replace('1080p', '1080p.Directors.Cut'),
        type='Torrent', infoHash='a' * 40, size=row['size'] if same_bytes else row['size'] + 1,
        seeders=5)
    context = dict(mode='movies', title='Movie', ids=dict(tmdb_id='1'))
    ranked = rank_sources([bt, cloud], context)
    assert len(ranked) == expected
    if expected == 1:
        assert ranked == [cloud]


@pytest.mark.parametrize('strict_first', [False, True])
def test_partial_cache_and_session_keep_the_stricter_episode_requirement(strict_first):
    from copy import deepcopy
    from bobbi_core.provider_cache import ProviderResultCache
    from bobbi_core.search_completion import SearchCompletion, SearchResults

    first, later = [TorrentStream(type='Torrent', infoHash='d' * 40, title=name,
                                 sourceStations={name: name}, requiresCatalogEpisodeProof=strict)
                    for name, strict in [('first', strict_first), ('later', not strict_first)]]
    values = {}
    store = SimpleNamespace(get=values.get, set=lambda key, value, ttl: values.__setitem__(key, value))
    cache = ProviderResultCache(store, 'account-a', hours=1)
    cache.put('provider', 'query', [first])
    partial = SearchCompletion(planned=2, succeeded=1, timed_out=1)
    cache.put('provider', 'query', SearchResults([later], partial))
    cached = cache.get('provider', 'query')
    assert not cached.completion.complete and ProviderResultCache(store, 'account-b', hours=1).get('provider', 'query') is None
    filtered = PreProcessBuilder(deepcopy([first, later])).remove_duplicates().get_results()
    session = SourceListSession({}, lambda rows: rows)
    session.publish(session.epoch, 'a', [first])
    key = session.key(first)
    session.focus(key, 0)
    old = session.snapshot()
    session.publish(session.epoch, 'b', [later])
    assert session.content_revision > old['content_revision'] and session.focus_key == key
    for rows in [cached, filtered, [row for _, row in session.snapshot()['entries']]]:
        assert len(rows) == 1 and rows[0].title == 'first'
        assert rows[0].sourceStations == {'first': 'first', 'later': 'later'}
        assert rows[0].requiresCatalogEpisodeProof is True
    assert first.requiresCatalogEpisodeProof is strict_first and first.sourceStations == {'first': 'first'}


def test_missing_candidate_keys_do_not_erase_unidentified_rows():
    from bobbi_core.provider_cache import ProviderResultCache
    a, b = TorrentStream(title='first'), TorrentStream(title='second')
    assert PreProcessBuilder([a, b]).remove_duplicates().get_results() == [a, b]
    assert ProviderResultCache._merge([a], [b]) == [a, b]


@pytest.mark.parametrize('by_hash', [False, True])
def test_late_cloud_copy_cannot_replace_a_specific_file_or_subtitle(by_hash):
    from copy import deepcopy
    context = dict(mode='movies', title='Fixture', ids=dict(tmdb_id='1'))
    title = 'Fixture.2020.1080p.WEB-DL.x264.mkv'
    cloud = TorrentStream(**sharelib_catalog.fields(dict(key='b' * 64, name=title, size=1000000000)))
    cloud.catalogIdentity = dict(mode='movies', tmdb_id='1')
    cloud.verifiedShareFile = True
    if by_hash:
        cloud.preparedInfoHash, cloud.preparedVersionKey, cloud.preparedResourceId = 'a' * 40, 'b' * 64, 'file'
        cloud.size += 1
    base = TorrentStream(type='Torrent', title=title, infoHash='a' * 40, seeders=5, size=1000000000)
    choices = []
    for field, value in [('stremioMetadata', {'fileIdx': 0}), ('stremioMetadata', {'fileIdx': 1}),
                         ('stremioMetadata', {'filename': 'part.mkv'}),
                         ('stremioMetadata', {'behaviorHints': {'filename': 'part.mkv'}}),
                         ('streamSubtitles', [{'lang': 'eng'}]), ('streamSubtitles', [{'lang': 'zho'}]),
                         ('preparedSubtitle', {'artifact': 'one'}), ('localSubtitles', ['one.ass'])]:
        row = deepcopy(base)
        setattr(row, field, value)
        choices.append(row)
    session = SourceListSession(context, lambda rows: rank_sources(rows, context))
    session.publish(session.epoch, 'first', [base, *choices])
    session.focus(session.key(choices[0]), 0)
    session.publish(session.epoch, 'later', [cloud])
    assert session.inspect(session.epoch, session.key(base)) is None
    assert session.inspect(session.epoch, session.key(cloud)) is not None
    assert all(session.inspect(session.epoch, session.key(row)) == row for row in choices)
    assert session.capture(session.epoch, session.focus_key) == choices[0]


def test_rank_parses_each_raw_magnet_once_and_keeps_contradictions(monkeypatch):
    from lib.utils.general import cinema_source_dedupe as dedupe
    seen, parse = [], dedupe.parse_qsl
    def counted(*args, **kwargs):
        seen.append(args[0])
        return parse(*args, **kwargs)
    monkeypatch.setattr(dedupe, 'parse_qsl', counted)
    rows = [TorrentStream(type='Torrent', title='Fixture', infoHash='a' * 40,
                          url='magnet:?xt=urn:btih:' + token * 40) for token in ('a', 'a', 'b')]
    assert rank_sources(rows) == [rows[0], rows[2]]
    assert len(seen) == len(rows)
