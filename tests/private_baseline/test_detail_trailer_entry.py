"""An ordinary movie Info row must pass its own playable trailer to Kodi."""
from urllib.parse import parse_qsl, urlsplit
import os
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("mode, source, cached, expected", [
    ("movie", {"ytId": "0123456789A"}, {}, "0123456789A"),
    ("tv", {"trailer_url": "https://youtube.com.invalid/watch?v=0123456789A"},
     {"videos": {"results": [
         {"site":"YouTube","type":False,"key":"ignored0000"},
         {"site":"Vimeo","type":"Trailer","key":"ignored0000"},
         {"site":"YouTube","type":"Teaser","key":"1234567890A"},
         {"site":"YouTube","type":"Trailer","official":True,"key":"ABCDEFGHIJK"}]}}, "ABCDEFGHIJK"),
    ("movie", {"youtube_url":"https://unrelated.invalid/?v=0123456789A"}, {}, None),
    ("episode", {}, {"yt_id":"ABCDEFGHIJK"}, None),
    ("season", {}, {"yt_id":"ABCDEFGHIJK"}, None),
])
def test_card_only_advertises_a_known_trailer_for_this_work(monkeypatch, mode, source, cached, expected):
    from lib.clients.tmdb import frontend_metadata as front
    from lib.db.cached import cache
    monkeypatch.setattr(front, "_cached", lambda *_, **__: cached)
    monkeypatch.setattr(cache, "get", lambda *_: None)
    item = Mock()
    front.apply(item, 77, mode, source)
    setter = item.getVideoInfoTag().setTrailer
    if expected is None:
        setter.assert_not_called()
    else:
        setter.assert_called_once()
        url = urlsplit(setter.call_args.args[0])
        assert (url.scheme, url.netloc) == ("plugin", "plugin.video.bobbi")
        assert dict(parse_qsl(url.query)) == dict(action="play_trailer", yt_id=expected,
            media_type=mode, resolve="1")


def test_catalogue_result_with_api_wrapped_videos_survives_a_cache_hit(monkeypatch):
    from lib.api.tmdbv3api.as_obj import AsObj
    from lib.clients.tmdb.tmdb import TmdbClient, cache
    from lib.clients.tmdb.trailers import card_trailer_id
    from lib.catalog_cards import trailer_target
    item = AsObj({"id": 92, "title":"Test", "videos":{"results":[
        {"type":"Trailer", "site":"YouTube", "key":"abcdefgh123"}]}})
    monkeypatch.setattr(cache, "get", lambda *_: {"title":"Cached title", "videos":[]})
    data = TmdbClient._get_cached_tmdb_item_metadata(item, "movies")
    assert data["title"] == "Cached title"
    assert dict(parse_qsl(urlsplit(trailer_target(card_trailer_id(data, {}), "movie")).query))["yt_id"] == "abcdefgh123"


@pytest.mark.parametrize('kind', ['movie','tv'])
def test_english_trailer_lookup_cannot_change_another_requests_language(monkeypatch, kind):
    from lib.api.tmdbv3api.as_obj import AsObj
    from lib.api.tmdbv3api.tmdb import TMDb
    from lib.clients.tmdb.trailers import resolve_tmdb_trailer
    monkeypatch.setenv('TMDB_LANGUAGE','zh-CN')
    calls = []
    def reply(client, path, params='', add_lang=True, **kwargs):
        assert path == '/' + kind + '/42/videos' and not add_lang
        # Read the language exactly when the second lookup is in flight.
        assert TMDb().language == 'zh-CN'
        fields = dict(parse_qsl(params))
        calls.append(fields['language'])
        return AsObj({'id':42,'results':[] if fields['language']=='zh-CN' else [
            {'type':'Trailer','site':'YouTube','key':'ABCDEFGHIJK','official':True}]})
    monkeypatch.setattr(TMDb,'_request_obj',reply)
    assert resolve_tmdb_trailer(42,kind)['yt_id']=='ABCDEFGHIJK'
    assert calls==['zh-CN','en-US'] and os.environ['TMDB_LANGUAGE']=='zh-CN'


@pytest.mark.parametrize('locale,expected', [('en-US',['en-US']),('zh-CN',['zh-CN','en-US'])])
def test_no_duplicate_movie_requests_after_all_languages_miss(monkeypatch, locale, expected):
    from lib.api.tmdbv3api.tmdb import TMDb
    from lib.clients.tmdb.trailers import resolve_tmdb_trailer
    monkeypatch.setenv('TMDB_LANGUAGE',locale)
    calls=[]
    def miss(client,path,params,**kwargs):
        calls.append(dict(parse_qsl(params))['language'])
        return {'id':42,'results':[]}
    monkeypatch.setattr(TMDb,'_request_obj',miss)
    assert resolve_tmdb_trailer('42','movie') is None and calls==expected


def test_video_response_for_another_movie_is_not_offered(monkeypatch):
    from lib.api.tmdbv3api.tmdb import TMDb
    from lib.clients.tmdb.trailers import resolve_tmdb_trailer
    monkeypatch.setenv('TMDB_LANGUAGE','en-US')
    monkeypatch.setattr(TMDb,'_request_obj',lambda *a,**kw: {'id':43,'results':[
        {'type':'Trailer','site':'YouTube','key':'ABCDEFGHIJK'}]})
    assert resolve_tmdb_trailer(42,'movie') is None


def test_invalid_supplied_trailer_does_not_hide_known_good_url_or_metadata(monkeypatch):
    from lib.clients import youtube_resolver as resolver
    lookup=Mock(return_value={'yt_id':'0123456789A'})
    monkeypatch.setattr(resolver,'resolve_tmdb_trailer',lookup)
    assert resolver.resolve_item_trailer_metadata(yt_id='broken',youtube_url='https://youtu.be/ABCDEFGHIJK',
        tmdb_id=42,media_type='movie')['yt_id']=='ABCDEFGHIJK'
    lookup.assert_not_called()
    assert resolver.resolve_item_trailer_metadata(youtube_url='https://invalid.test/trailer',
        tmdb_id=42,media_type='movie')['yt_id']=='0123456789A'
    lookup.assert_called_once_with(42,'movie')


@pytest.mark.parametrize("explicit,item", [
    ({"yt_id":"bad"}, {"yt_id":"ABCDEFGHIJK"}),
    ({"youtube_url":"https://invalid.test/"}, {"youtube_url":"https://youtu.be/ABCDEFGHIJK"}),
    ({}, {"yt_id":"bad", "ytId":"ABCDEFGHIJK"}),
    ({}, {"youtube_url":None, "youtubeUrl":"https://youtu.be/ABCDEFGHIJK"}),
])
def test_a_valid_direct_alias_prevents_an_unnecessary_remote_lookup(monkeypatch, explicit, item):
    from lib.clients import youtube_resolver as resolver
    lookup = Mock()
    monkeypatch.setattr(resolver, "resolve_tmdb_trailer", lookup)
    assert resolver.resolve_item_trailer_metadata(item, **explicit)["yt_id"] == "ABCDEFGHIJK"
    lookup.assert_not_called()


@pytest.mark.parametrize('title,wide', [
    ('夜航', False), ('Screen Test 01', False), ('海'*18, False), ('海'*19, True),
    ('The Long Journey to the Coast and the Last Island', True),
    ('一段很长的电影标题，用来核对中文与 English Name 的末尾位置', True),
])
def test_title_layout_never_replaces_the_original_name(title, wide):
    from lib.catalog_cards import paint
    item = Mock()
    paint(item, dict(kind='movie', dbtype='movie', id=77, trailer='', original='',
        work=title, title=title, zh=title, en='', year=2026, genres=[], plot='', score=None))
    item.getVideoInfoTag().setTitle.assert_called_once_with(title)
    item.setLabel.assert_called_once_with(title)
    flags = [v.args[1] for v in item.setProperty.call_args_list if v.args[0]=='Bobbi.Title.Wide']
    assert flags == (['true'] if wide else [])
