"""An ordinary movie Info row must pass its own playable trailer to Kodi."""
from urllib.parse import parse_qsl, urlsplit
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
    from lib.clients.tmdb.trailers import card_trailer_url
    item = AsObj({"id": 92, "title":"Test", "videos":{"results":[
        {"type":"Trailer", "site":"YouTube", "key":"abcdefgh123"}]}})
    monkeypatch.setattr(cache, "get", lambda *_: {"title":"Cached title", "videos":[]})
    data = TmdbClient._get_cached_tmdb_item_metadata(item, "movies")
    assert data["title"] == "Cached title"
    assert dict(parse_qsl(urlsplit(card_trailer_url(data, {}, "movie")).query))["yt_id"] == "abcdefgh123"
