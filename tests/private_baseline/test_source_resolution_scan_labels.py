"""Display labels preserve scan claims without changing resolution ranking."""
from types import SimpleNamespace

import pytest

from lib.gui.source_select import SourceSelect, _quality_key, _quality_tabs, _source_quality
from lib.utils.general import source_resolution as resolution
from lib.utils.general.cinema_source_rank import source_preference
from lib.domain.torrent import TorrentStream
from test_source_incremental_ui import window
from bobbi_core.ledger import encode


def source(title, quality=''):
    return SimpleNamespace(title=title,quality=quality,type='Direct',size=1024,indexer='115 · CD2',
        url='/storage/file.mkv',guid='bobi:test',preparedResourceId='resource',preparedVersionKey='version',
        preparedInfoHash='hash',catalogIdentity=None)


@pytest.mark.parametrize('title,label', [
    ('Galactic.Heroes.S01E01.1080i.mkv','1080i'),('Film.1080p.mkv','1080p'),
    ('Film.[1080I].mkv','1080i'),('Film.1920x1080.mkv','1080'),
    ('Film.1440×1080.mkv','1080'),('Film.3840x2160.mkv','4K'),
    ('Film.1080i.1080p.mkv','1080'),('Film.1080i.720p.mkv','未知'),
    ('Film.1080i.1280x720.mkv','未知'),('Film.x1080i2.mkv','未知')])
def test_card_and_picker_share_one_scan_preserving_label(window,title,label):
    item=TorrentStream(**vars(source(title)))
    assert resolution.source_resolution_label(item)==label
    assert _source_quality(item)==label
    window.item_information = {'mode': 'movies', 'title': 'Film'}
    window.sources = [item]
    window._recommended_key = item.guid
    window.populate_sources_list()
    card = window.display_list.items[0]
    assert card.getProperty('quality_plain') == label
    assert not any(card.getProperty(f) for f in ('recommendation_reason', 'version_hint'))


@pytest.mark.parametrize('title,label', [('Film.1080i.mkv','1080i'),('Film.1920x1080.mkv','1080'),
    ('Film.1080i.1080p.mkv','1080'),('Film.1080i.720p.mkv','未知'),('opaque.mkv','未知')])
def test_precomputed_progressive_quality_does_not_override_filename_or_unknown_scan(title,label):
    assert _source_quality(source(title,'[B][COLOR blue]1080p[/COLOR][/B]'))==label


def prepared(title,width=1920,height=1080):
    item=source(title)
    item.catalogIdentity={'mode':'movies','tmdb_id':1}
    profile=dict(schema=1,video=dict(codec='h264',width=width,height=height,pixel_format='yuv420p',
        transfer='not_reported',primaries='not_reported',frame_rate=[25,1]),
        main_audio=dict(codec='aac',sample_rate=48000,channels=2,layout='stereo',bits=0,language='ja'),
        commentary_count=0,streams_sha256='a'*64)
    item.preparedMediaProfile=resolution._PreparedMediaProfile(resolution._source_binding(item),encode(profile))
    return item


@pytest.mark.parametrize('title,label', [('Film.mkv','1080'),('Film.1080i.mkv','1080i'),
    ('Film.1080p.mkv','1080p'),('Film.720p.mkv','1080'),('Film.1080p.1080i.mkv','1080')])
def test_exact_prepared_dimensions_do_not_prove_progressive_scan(title,label):
    item=prepared(title)
    facts=resolution.source_resolution(item)
    assert facts.resolution==1080 and facts.measured=='已备探测1920×1080'
    assert resolution.source_resolution_label(item,facts)==_source_quality(item)==label
    if title=='Film.720p.mkv':assert facts.caution=='分辨率标记冲突'


def test_scan_labels_do_not_modify_the_numeric_sort_key_or_source_metadata():
    keys=[]
    for title in ('Film.1080i.mkv','Film.1080p.mkv','Film.1920x1080.mkv'):
        item=source(title);before=dict(vars(item))
        result=source_preference(item);_source_quality(item)
        keys.append(result['key'])
        assert vars(item)==before
    assert keys[0]==keys[1]==keys[2]
    assert keys[0][4]==1080


@pytest.mark.parametrize('label,key', [
    ('1080i','1080p'),('1080p','1080p'),('1080','1080p'),
    ('[B]1080I[/B]','1080p'),('720i','720p'),('720p','720p'),('720','720p'),
    ('2160i','4k'),('2160p','4k'),('2160','4k'),('4K','4k'),
    ('未知','n/a'),('1080i 1080p','n/a'),('x1080i2','n/a')])
def test_resolution_buckets_keep_stable_keys_independent_of_scan_display(label,key):
    assert _quality_key(label)==key


def test_neutral_bucket_labels_counts_and_filter_preserve_source_order():
    sources=[source('Film.'+title+'.mkv','1080p') for title in (
        '1080i','1080p','1920x1080','1080i.1080p','720p','1280x720','3840x2160','opaque')]
    assert _quality_tabs(sources)==[
        ('全部','__all__',8),('4K','4k',1),('1080','1080p',4),('720','720p',2),('其他','n/a',1)]
    window=SourceSelect.__new__(SourceSelect)
    window.sources=sources
    assert window._apply_source_filter('quality_tab','1080p')==sources[:4]
    assert window._apply_source_filter('quality_tab','720p')==sources[4:6]
    assert window._apply_source_filter('quality_tab','4k')==sources[6:7]
    assert window._apply_source_filter('quality_tab','n/a')==sources[7:]


@pytest.mark.parametrize('name', ['The 4K Heist', '1080p Witness'])
def test_exact_catalogue_name_is_not_a_quality_claim(name):
    ctx = {'mode': 'movies', 'title': '本地片名', 'catalog_aliases': [name]}
    items = [source(name.replace(' ', '.') + suffix) for suffix in ('.mkv', '.720p.mkv', '.2160p.mkv')]
    assert [source_preference(s, ctx)['key'][4] for s in items] == [0, 720, 2160]
    assert [_source_quality(s, ctx) for s in items] == ['未知', '720p', '2160p']
    window = SourceSelect.__new__(SourceSelect)
    window.sources, window.item_information = items, ctx
    assert window._apply_source_filter('quality_tab', '4k') == [items[2]]
    assert window._apply_source_filter('quality', '720p') == [items[1]]
    assert [count for _, _, count in _quality_tabs(items, context=ctx)] == [3, 1, 1, 1]
    anime = dict(ctx, genre_ids=[16])
    assert _source_quality(items[0], anime) == _source_quality(items[0]) != '未知'


def test_removed_catalogue_name_changes_claims_but_never_the_file_binding(window):
    item = TorrentStream(**vars(prepared('The.4K.Heist.720p.mkv', 1280, 720)))
    ctx = window.item_information = {'mode': 'movies', 'title': 'The 4K Heist', 'ids': {'tmdb_id': 1}}
    window.sources, window._recommended_key = [item], item.guid
    window.populate_sources_list()
    card = window.display_list.items[0]
    assert card.getProperty('version_hint') == '文件探测：1280×720'
    assert not card.getProperty('recommendation_reason')
    item.title = 'The.4K.Heist.1080p.mkv'
    window.populate_sources_list(incremental=True)
    assert window.display_list.items[0] is card and not card.getProperty('version_hint')
    assert card.getProperty('quality_plain') == '1080p'
    assert _source_quality(item, ctx) == '1080p'


@pytest.mark.parametrize(('name', 'catalog', 'label'), [
    ('Big Buck Bunny - FULL HD 60FPS.mp4', 'Big Buck Bunny', '1080'),
    ('BigBuckBunny4k60fps.ia.mp4', 'Big Buck Bunny', '4K'),
    ('Big.Buck.Bunny.4K60fps.mp4', 'Big Buck Bunny', '4K'),
    ('Film.FHD.720p.mp4', 'Film', '未知'),
    ('Film.1080i.FHD.ts', 'Film', '1080i'),
    ('Full.HD.mkv', 'Full HD', '未知'),
    ('BigBuckBunny4k60fps.mkv', 'BigBuckBunny4k60fps', '未知'),
    ('unrelated4k60fps.mp4', 'Big Buck Bunny', '未知'),
    ('big_buck_bunny_720_stereo.mp4', 'Big Buck Bunny', '未知'),
])
def test_public_release_names_report_only_unambiguous_filename_claims(name, catalog, label):
    item = source(name)
    assert _source_quality(item, {'mode': 'movies', 'title': catalog}) == label


def test_full_hd_bluray_encode_is_not_promoted_to_complete_disc():
    from lib.utils.general.release_quality import release_quality
    assert release_quality('BluRay.Full.HD.x264.mkv').origin_label == '蓝光发行'
    assert release_quality('Complete.BluRay.BDMV').origin_label == '原盘'
    assert release_quality('BluRay.Full.Disc.ISO').origin_label == '原盘'


def test_anime_joined_filename_preserves_bt_group_and_its_separate_order():
    ctx = {'mode': 'movies', 'title': 'Big Buck Bunny', 'genre_ids': [16]}
    item = source('BigBuckBunny4k60fps-[VCB-Studio].mkv')
    item.type, item.seeders = 'Torrent', 10
    before = vars(item).copy()
    pref = source_preference(item, ctx)
    assert pref['key'][3:5] == (2, 2160)
    assert _source_quality(item, ctx) == '4K'
    assert pref['caution'] and pref['key'][0] == 0 and vars(item) == before
