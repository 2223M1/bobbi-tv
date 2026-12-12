"""A compact filename is a ranking clue, not a file identity assertion."""

from types import SimpleNamespace

import pytest

from bobbi_core.movie_years import MovieYears
from lib.utils.general.cinema_source_rank import rank_sources, source_preference


def row(title, **fields):
    return SimpleNamespace(title=title, type="Stremio", **fields)


@pytest.mark.parametrize("context, filenames", [
    ({"title": "The Grand Budapest Hotel"}, ["TheGrandBudapestHotel.mp4"]),
    ({"title": "Big Buck Bunny", "genre_ids": [16]}, ["BigBuckBunny.avi", "BigBuckBunny.ogv"]),
    ({"title": "千与千寻", "media_kind": "anime_movie", "catalog_aliases": ["Spirited Away"]},
     ["SpiritedAway.OGV"]),
    ({"catalog_aliases": ("Big Buck Bunny",)}, ["bigBuckBunny.avi"]),
    ({"title": "大雄兔", "original_title": "Big Buck Bunny"}, ["BigBuckBunny.avi"]),
    ({"title": "大雄兔", "query": "Big Buck Bunny"}, ["BigBuckBunny.avi"]),
])
def test_compact_name_beats_unlabelled_segment(context, filenames):
    context = {"mode": "movies", **context}
    segment = row("VTS_02_1.ogv")
    candidates = [row(name) for name in filenames]
    assert rank_sources([segment, *candidates], context) == [*candidates, segment]
    assert source_preference(segment, context)["caution"]
    for candidate in candidates:
        preference = source_preference(candidate, context)
        assert not preference["caution"]
        assert preference["key"][1] == 2


@pytest.mark.parametrize("with_catalog", [False, True])
@pytest.mark.parametrize("title, filename", [
    ("Big Buck Bunny", "bigbuckbunny.avi"),
    ("Big Buck Bunny", "BIGBUCKBUNNY.OGV"),
    ("Big Buck Bunny", "BigBuckBunny2.avi"),
    ("Big Buck Bunny", "BigBuckBunny.2.2160p.mkv"),
    ("Big Buck Bunny", "BigBuckBunnyReturns.avi"),
    ("Big Buck Bunny", "NotBigBuckBunny.avi"),
    ("Big Buck Bunny", "BigBuckBunny.srt"),
    ("Big Buck Bunny", "BigBuckBunny.001"),
    ("Big Buck Bunny", "Other/BigBuckBunny.avi"),
    ("Big Buck Bunny", "BigBuckBunny.avi.bak"),
    ("The Healer", "TheHealEr.avi"),
    ("Water Fall", "Waterfall.avi"),
    ("Waterfall Town", "WaterFallTown.ogv"),
])
def test_wrong_or_unmarked_word_boundaries_add_no_title_evidence(with_catalog, title, filename):
    ctx = {"mode": "movies", "title": title}
    if with_catalog:
        ctx["catalog_aliases"] = [title]
    result = source_preference(row(filename), ctx)
    assert result["key"][1] == 1
    assert result["caution"] and not result["reason"]


@pytest.mark.parametrize("title, filename", [
    ("Example 2", "Example.2.mp4"),
    ("1917", "1917.webm"),
    ("Spring Dawn", "SpringDawn4k60fps.mp4"),
    ("Big Buck Bunny", "Big_Buck_Bunny.1080p.ogv"),
])
def test_existing_title_and_release_tag_parsing_stays_positive(title, filename):
    ctx = {"mode": "movies", "title": title}
    assert source_preference(row(filename), ctx)["key"][1] == 2


def test_existing_catalogue_rules_and_tv_stay_separate():
    assert source_preference(
        row("bigbuckbunny.1080p.mkv"),
        {"mode": "movies", "title": "Big Buck Bunny", "catalog_aliases": ["Big Buck Bunny"]},
    )["key"][1] == 2  # Existing catalogue rule, not new compact filename grammar.
    assert source_preference(
        row("BigBuckBunny.avi"), {"mode": "tv", "title": "Big Buck Bunny"},
    )["key"][1] == 1


@pytest.mark.parametrize("with_catalog", [False, True])
def test_declared_namesake_year_stays_quarantined(with_catalog):
    ctx = {"mode": "movies", "title": "The Namesake", "ids": {"tmdb_id": 23}}
    if with_catalog:
        ctx["catalog_aliases"] = ["The Namesake"]
    movie_years = MovieYears(23, 2024, (2024,))
    remake = row("The.Namesake.1980.2160p.mkv")
    compact = row("TheNamesake.avi")
    conflict = source_preference(remake, ctx, movie_years=movie_years)
    assert conflict["key"][:2] == (0, 0)
    assert "片源年份与所选影片不符" in conflict["reason"]
    assert rank_sources([remake, compact], ctx, movie_years=movie_years) == [compact, remake]


def test_compact_name_plus_a_year_is_not_new_filename_evidence():
    ctx = {"mode": "movies", "title": "The Namesake"}
    assert source_preference(row("TheNamesake.1980.mkv"), ctx)["key"][1] == 1


def test_positive_name_does_not_override_conflicting_catalog_identity():
    ctx = {"mode": "movies", "title": "Big Buck Bunny", "ids": {"tmdb_id": 23}}
    wrong = row("BigBuckBunny.avi", catalogIdentity={"mode": "movies", "tmdb_id": 42})
    preference = source_preference(wrong, ctx)
    assert preference["caution"]
    assert preference["key"][0] == 0
    assert "目录身份/季集不匹配" in preference["reason"]
