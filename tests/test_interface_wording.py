"""Visible labels that identify the same action across TV, phone and Kodi menus."""
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET

import pytest


ADDONS = Path(__file__).resolve().parents[1] / 'addons'
SKIN = ADDONS / 'skin.bobbi.cinema'
VIDEO = ADDONS / 'plugin.video.bobbi'
LIBRARY = ADDONS / 'plugin.video.bobbi.library'
PLATFORM = ADDONS / 'script.module.bobbi.platform'


def labels(component):
    root = component if component == SKIN else component / 'resources'
    text = (root / 'language/resource.language.zh_cn/strings.po').read_text(encoding='utf-8')
    return {int(key): json.loads(value) for key, value in
            re.findall(r'(?m)^msgctxt "#(\d+)"\nmsgid ".*"\nmsgstr (".*")$', text)}


@pytest.mark.parametrize('word,items', [
    ('资料库', [(SKIN, 31525), (SKIN, 31557), (PLATFORM, 32081), (VIDEO, 91580)]),
    ('我的网盘', [(LIBRARY, 32003), (SKIN, 31701)]),
    ('电视直播', [(VIDEO, 90010), (SKIN, 31786)]),
    ('合集', [(VIDEO, 90067), (VIDEO, 91051), (SKIN, 31712)]),
    ('播放速度', [(SKIN, 31746), (SKIN, 31801)]),
    ('继续观看', [(SKIN, 31550), (VIDEO, 91306)]),
    ('停止', [(SKIN, 31741), (VIDEO, 91467)]),
    ('暂停', [(SKIN, 31808), (VIDEO, 91465)]),
    ('BT 播放', [(PLATFORM, 32060), (VIDEO, 91875)]),
])
def test_same_action_has_one_tv_and_phone_name(word, items):
    assert {labels(component)[key] for component, key in items} == {word}


def test_actions_and_status_are_distinct_and_service_name_is_preserved():
    ui = labels(VIDEO)
    assert ui[90558] == '扫码登录'
    assert labels(PLATFORM)[32006] == '等待手机确认'
    assert labels(PLATFORM)[32011] == '已取消'
    assert ui[90694] % 'Test' == '已提交到 Test，正在离线下载。'
    assert '下载' in ui[90695] and '未完成' in ui[90695]
    assert ui[90633] == '影评'  # A movie review is not a confirmation prompt.


def test_player_metadata_has_a_seasonless_path_and_shows_composed_titles_once():
    doc = ET.parse(SKIN / '1080p/Variables.xml')
    for name in ('PlayerTitle', 'PlayerSubtitle'):
        node = doc.find(f"variable[@name='{name}']/value")
        assert node.get('condition') == '$EXP[PlayerComposedEpisode]'
        assert ('VideoPlayer.Title' in node.text) == (name == 'PlayerTitle')
    numbers = doc.findall("variable[@name='PlayerEpisodeNumber']/value")
    assert len(numbers) == 4
    for node in numbers:
        if 'VideoPlayer.Season' in node.text:
            assert '!String.IsEmpty(VideoPlayer.Season)' in node.get('condition')
            assert '!String.IsEqual(VideoPlayer.Season,-1)' in node.get('condition')
    assert [numbers[i].text for i in (1, 3)] == [
        'Episode $INFO[VideoPlayer.Episode]', '第$INFO[VideoPlayer.Episode]集']


def test_resolution_is_a_class_not_the_padded_decoder_surface():
    values = ET.parse(SKIN / '1080p/Variables.xml').findall("variable[@name='ResolutionLabel']/value")
    by_input = {key: node.text for node in values
                for key in re.findall(r'VideoPlayer\.VideoResolution,([0-9K]+)\)', node.get('condition'))}
    assert by_input == {'480': 'SD', '540': 'SD', '576': 'SD', '720': 'HD', '1080': 'Full HD',
                        '4K': '$INFO[VideoPlayer.VideoResolution]', '8K': '$INFO[VideoPlayer.VideoResolution]'}


def test_track_hints_omit_the_separator_when_there_is_no_stream():
    osd = ET.parse(SKIN / '1080p/VideoOSD.xml')
    hints = [p.text for p in osd.findall(".//property[@name='hint']")]
    assert '$LOCALIZE[31731]$VAR[AudioLangLabel, · ]' in hints
    assert '$LOCALIZE[31730]$VAR[SubtitleLabel, · ]' in hints
    values = ET.parse(SKIN / '1080p/Variables.xml').find("variable[@name='AudioLangLabel']")
    assert all(' · $VAR[AudioCodecLabel]' not in v.text for v in values)


def test_home_and_library_navigation_use_the_same_visible_destinations():
    skin = labels(SKIN)
    assert [skin[n] for n in (31532, 31521, 31522, 31523, 31525)] == [
        '搜索', '主页', '剧集', '电影', '资料库']
    assert skin[31470] == skin[31526] == skin[31550] == '继续观看'
    assert skin[31563] == '添加来源'
    assert skin[31525] in skin[31565]
    assert all(skin[31680] in skin[n] and '清除' not in skin[n] for n in (31858, 31859))



def test_phone_import_autoplay_and_back_hints_match_the_controls():
    app, skin = labels(VIDEO), labels(SKIN)
    assert all('核对' not in app[i] for i in range(91957, 91963))
    assert '手机上传' in app[91962] and '导入' in app[91959]
    assert '2.5 秒' in app[30838] and '3 次' in app[92088]
    assert '8 集' in app[30773] and '0' in app[30773]
    assert '停止播放前询问' == skin[31639]
    assert '默认按返回停止播放' in skin[31648]
    assert (skin[31029],skin[31046],skin[31961],skin[31309]) == ('背景图','定位中','时移','已用内存：')
    settings = ET.parse(VIDEO / 'resources/settings.xml')
    none = settings.find(".//setting[@id='deepl_target_language']/constraints/options/option")
    assert none.text == 'None' and app[int(none.attrib['label'])] == '无'


@pytest.mark.parametrize('component', [VIDEO, LIBRARY, SKIN, ADDONS/'plugin.video.bobbi.torrent'])
def test_visible_media_catalogs_share_ids_english_text_and_placeholders(component):
    base = (component if component == SKIN else component / 'resources') / 'language'
    def read(locale):
        source = (base / locale / 'strings.po').read_text(encoding='utf-8')
        rows = re.findall(r'(?m)^msgctxt "#(\d+)"\nmsgid (".*")\nmsgstr (".*")$', source)
        result = {int(i):(json.loads(x),json.loads(y)) for i,x,y in rows}
        assert len(rows) == len(result) == len(re.findall(r'(?m)^msgctxt "#\d+"',source))
        return result
    en = read('English' if component == VIDEO else 'resource.language.en_gb')
    zh = read('resource.language.zh_cn')
    assert en and en.keys() == zh.keys()
    marks = re.compile(r'%[-+0-9.]*[sdif%]|\{[^{}]*\}')
    for key,(english,chinese) in zh.items():
        assert en[key][0] == english and chinese.strip(), key
        assert marks.findall(english) == marks.findall(chinese), key
\n\ndef test_script_catalogs_agree_on_language_fields_and_placeholders():
    from bobbi_platform import bootstrap_i18n
    from string import Formatter

    def slots(text):
        return (sorted(re.findall(r'%[.0-9]*[dsf]', text)), text.count('[CR]'),
                sorted((name, fmt) for _, name, fmt, _ in Formatter().parse(text) if name is not None))

    for folder in ADDONS.iterdir():
        if not folder.name.startswith(('script.', 'repository.')):
            continue
        base = folder / 'resources/language'
        if not base.exists():
            continue
        def read(lang):
            return bootstrap_i18n.parse_po((base / ('resource.language.' + lang) / 'strings.po').read_text('utf-8'))
        zh, en = read('zh_cn'), read('en_gb')
        assert zh.keys() == en.keys() and zh
        for code, (original, translated) in zh.items():
            assert original and translated and en[code] == (original, ''), (folder, code)
            assert slots(translated) == slots(original), (folder, code)
    for key, (_, zh, en) in bootstrap_i18n.STRINGS.items():
        assert slots(zh) == slots(en) and zh and en, key


def test_runtime_error_tables_are_bilingual_and_do_not_echo_server_responses():
    from bobbi_platform import library_ui, source_media_http
    for a, b in ((library_ui.ERRORS, library_ui.ERRORS_EN),
                 (source_media_http.MESSAGES, source_media_http.MESSAGES_EN)):
        assert set(a) == set(b) and a
        for key in a:
            assert re.search('[一-龥]', a[key]) and not re.search('[一-龥]', b[key]), key
            assert not any(word in a[key] + b[key] for word in ('{error}', '{url}', '{address}', '{password}'))
