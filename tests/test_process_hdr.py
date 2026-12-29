"""Player process facts for a prepared CD2 file. No actual media or network."""
from pathlib import Path
from threading import current_thread, Event
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from bobbi_core import matroska_qualification as mkv, media_probe
from bobbi_core.matroska_hdr import from_prefix, StaticHDR
from bobbi_core.ui_properties import OsdProperties as K
from bobbi_platform import osd_media
from test_matroska_qualification import audio_track, dolby_mapping, elem, head, info, integer, track
from test_prepared_track_projection import episode, pad, product, ready, replay, tracks

SIZE = 9_540_000_000
HEVC = b'V_MPEGH/ISO/HEVC'
PRIVATE = bytes([1]) + bytes(20) + b'\x0f\x03'
SEI = bytes.fromhex('00000003 460110 00000009 4e019004 038f00b1 80')
CONFIG = 'Profile 8.1  ·  Level 6'
VALUE = 'MaxCLL 911  ·  MaxFALL 177 nits'


def sample(*, mapping=dolby_mapping(), private=PRIVATE, track_number=1, flags=128, nal=SEI,
           colour=b'', attachments=110309, extra=b'', codec=HEVC):
    video = track(codec, 3840, 1744, elem(0x63a2, private) + mapping, colour)
    ebml = elem(mkv.EBML, elem(0x4282, b'matroska') + integer(0x4285, 4))
    cluster = integer(0xe7, 0) + head(0xa3, 2147) + bytes([128 + track_number, 0, 0, flags]) + nal
    metadata = info(3765.28) + elem(mkv.TRACKS, video + audio_track() + extra)
    return (ebml + mkv.SEGMENT.to_bytes(4, 'big') + b'\xff' + metadata
            + elem(mkv.ATTACHMENTS, bytes(attachments)) + head(mkv.CLUSTER, 2**20) + cluster)


def test_static_values_use_only_the_qualified_windows_without_changing_probe_or_streams():
    prefix = sample()
    reads = []

    def read(start, end):
        reads.append((start, end))
        yield prefix[start:end + 1].ljust(end - start + 1, b'\x00')

    result = media_probe.qualification_probe(None, SIZE, read)
    assert result['static_hdr'] == from_prefix(prefix, SIZE) == StaticHDR(CONFIG, (911, 177))
    assert result['requests'] == len(reads) == 2 and result['read_bytes'] == 32768
    assert result['streams'][0] == dict(codec_type='video', codec_name='hevc', width=3840, height=1744)
    assert result['coverage'] == 'prefix_to_first_cluster'
    assert reads[1][0] == prefix.index(mkv.CLUSTER.to_bytes(4, 'big'))
    assert from_prefix(sample(mapping=b''), SIZE) == StaticHDR('', (911, 177))
    assert from_prefix(sample(mapping=b'', nal=b'', colour=elem(0x55b0, integer(0x55bc, 400)
                       + integer(0x55bd, 80))), SIZE) == StaticHDR('', (400, 80))


@pytest.mark.parametrize('change', [
    dict(nal=SEI[:-1]), dict(nal=b'garbage' + SEI), dict(nal=SEI.replace(b'\x90\x04', b'\x89\x04')),
    dict(nal=SEI.replace(b'\x4e\x01', b'\x26\x01')), dict(nal=SEI.replace(b'\x03\x8f', b'\0\0')),
    dict(nal=SEI.replace(b'\0\xb1', b'\x04\0')), dict(nal=SEI.replace(b'\x09\x4e', b'\x0a\x4e')),
    dict(private=PRIVATE[:21]), dict(private=bytes(23)), dict(track_number=2), dict(flags=0x82),
    dict(colour=elem(0x55b0, integer(0x55bc, 400) * 2)), dict(nal=b''),
])
def test_truncated_false_or_wrong_track_packets_never_set_light_levels(change):
    assert from_prefix(sample(**change), SIZE) == StaticHDR(CONFIG)


@pytest.mark.parametrize('change', [
    dict(mapping=dolby_mapping(length=10)), dict(mapping=dolby_mapping(b'fake')),
    dict(mapping=dolby_mapping() * 2), dict(codec=b'V_MPEG4/ISO/AVC'),
    dict(extra=track(HEVC)), dict(extra=audio_track(1)),
])
def test_rejected_track_structure_cannot_claim_a_format(change):
    assert from_prefix(sample(**change), SIZE) == StaticHDR()


def test_reject_unknown_config_and_never_obtain_light_or_dv_from_metadata_text():
    unknown = dolby_mapping().replace(bytes.fromhex('0100103510'), bytes.fromhex('0100fe3510'))
    assert from_prefix(sample(mapping=unknown, nal=b''), SIZE) == StaticHDR()
    assert from_prefix(sample(mapping=elem(0x536e, b'DV Profile 8.1 MaxCLL 911 ' + SEI), nal=b''),
                       SIZE) == StaticHDR()
    assert from_prefix(b'file.dv.hdr10.mkv' + SEI, SIZE) == StaticHDR()


@pytest.mark.parametrize('status,eotf,expected', [
    ('DolbyVision-Std', 'DV-Std', 'DV-Std'), ('DolbyVision-Lowlatency', 'DV-LL', 'DV-LL'),
    ('HDR10-GAMMA_ST2084', 'HDR10', 'HDR10'), ('SDR', 'SDR', 'SDR'),
    ('DolbyVision-Std', 'HDR10', ''), ('DV-Std', 'DV-Std', ''),
    ('DolbyVision-Std', 'DV-Std\nEOTF: SDR', ''), ('', 'DV-Std', ''),
])
def test_hdmi_is_read_only_and_requires_agreement(tmp_path, monkeypatch, status, eotf, expected):
    import pathlib
    path = tmp_path / 'class/amhdmitx/amhdmitx0'
    path.mkdir(parents=True)
    (path / 'hdmi_hdr_status').write_text(status)
    (path / 'config').write_text(f'Colourspace: RGB\nEOTF: {eotf}\nColourimetry: BT.709\n')
    original = pathlib.Path
    monkeypatch.setattr(pathlib, 'Path', lambda value: tmp_path / original(value).relative_to('/sys'))
    assert osd_media.hdmi_signal() == expected


@pytest.fixture
def process(episode, replay, monkeypatch):
    from lib.services import osd_signal
    p = episode
    data = replay.resolve()
    p.play(data)
    p.actions.clear()
    p.raw = sample().ljust(128 * 1024, b'\0')
    p.after = lambda: None
    p.calls = []
    p.labels = {}
    p.source = replay.lease.playback_subtitles
    monkeypatch.setattr(p.osd.kodi, 'getInfoLabel', lambda key: p.labels.get(key, ''))
    monkeypatch.setattr(osd_signal, 'hdmi_signal', lambda: 'DV-Std')
    provider = p.source.provider_factory

    class Response:
        status_code = 206
        headers = {'Content-Range': f'bytes 0-131071/{SIZE}'}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, length):
            assert length == 65536
            yield p.raw[:length]
            p.after()
            yield p.raw[length:]

    def get(url, **opts):
        p.calls.append((url, opts, current_thread()))
        return Response()

    def client():
        result = provider()
        result.session.get = get
        return result

    p.response = Response
    p.source.provider_factory = client

    def show():
        p.active.add('playerprocessinfo')
        p.notify('Other.BobbiProcessInfo')

    def drain():
        if p.osd.info.worker:
            p.osd.info.worker.join(2)
            assert not p.osd.info.worker.is_alive()
        p.osd.process()

    p.show_info, p.drain_info = show, drain
    return p


def test_explicit_info_only_reads_the_registered_transport_once_and_displays_static_values(process):
    p = process
    p.open()
    p.notify('Other.BobbiProcessInfo')  # window not open
    assert not p.calls and K.HDMI_SIGNAL not in p.props
    p.show_info()
    p.drain_info()
    assert p.props[K.DV_CONFIG] == CONFIG and p.props[K.STATIC_LIGHT] == VALUE
    assert p.props[K.HDMI_SIGNAL] == 'DV-Std'
    [(url, opts, worker)] = p.calls
    assert url == p.state.url and '?' in url and worker is not p.gui
    assert opts['headers'] == {'Range': 'bytes=0-131071', 'Accept-Encoding': 'identity'}
    assert opts['allow_redirects'] is False and opts['stream'] is True
    assert not p.actions and not p.notices
    p.notify('Other.BobbiCloseInfo')
    assert not {K.DV_CONFIG, K.STATIC_LIGHT, K.HDMI_SIGNAL}.intersection(p.props)
    p.show_info()
    p.drain_info()
    assert len(p.calls) == 1 and p.props[K.STATIC_LIGHT] == VALUE
    p.notify('Player.OnStop', 'xbmc')
    assert not {K.DV_CONFIG, K.STATIC_LIGHT, K.HDMI_SIGNAL}.intersection(p.props)


@pytest.mark.parametrize('order', ['loaded', 'opening', 'after', 'monitor_first', 'monitor_then_open'])
def test_av_start_restores_the_current_process_dialog_once(process, monkeypatch, order):
    p = process
    monkeypatch.setattr(p.osd.gui, 'getCurrentWindowDialogId', lambda: 10116, raising=False)
    p.active.add('playerprocessinfo')
    if order == 'loaded':
        p.show_info()
        p.drain_info()
        assert p.props[K.STATIC_LIGHT] == VALUE
    elif order in ('opening', 'monitor_first'):
        p.osd.notify('bobbi.osd', 'Other.BobbiProcessInfo')
    p.reads.clear()
    p.osd.notify('xbmc', 'Player.OnAVStart')
    if order in ('after', 'monitor_then_open'):
        p.osd.notify('bobbi.osd', 'Other.BobbiProcessInfo')
    if order.startswith('monitor_'):
        p.actor.tick()
        p.osd.process()
        assert not p.osd.info.worker and not p.calls
    p.actor.player.onAVStarted()
    p.actor.tick()
    p.osd.process()
    p.drain_info()
    for _ in range(20):
        p.osd.process()
    assert p.props[K.DV_CONFIG] == CONFIG and p.props[K.STATIC_LIGHT] == VALUE
    assert p.props[K.HDMI_SIGNAL] == 'DV-Std' and not p.props.get(K.TAP_SCOPE)
    assert len(p.calls) == 1 and p.reads.count('Player.GetActivePlayers') == 1
    assert not p.osd._pending() and not p.actions and not p.notices


@pytest.mark.parametrize('covered', [False, True])
def test_only_the_current_read_can_finish_across_av_start(process, monkeypatch, covered):
    p = process
    top = [10116]
    monkeypatch.setattr(p.osd.gui, 'getCurrentWindowDialogId', lambda: top[0], raising=False)
    started, release = Event(), Event()

    def wait_for_start():
        started.set()
        release.wait(2)

    p.after = wait_for_start
    p.show_info()
    try:
        assert started.wait(1)
        p.actor.player.onAVStarted()
        p.actor.tick()
        p.notify('Player.OnAVStart', 'xbmc')
        assert len(p.calls) == 1 and K.STATIC_LIGHT not in p.props
        if covered:
            top[0] = 10103  # Window.IsActive(playerprocessinfo) still reports true.
    finally:
        release.set()
    p.drain_info()
    assert K.STATIC_LIGHT not in p.props
    p.drain_info()
    if covered:
        assert len(p.calls) == 1 and K.STATIC_LIGHT not in p.props
    else:
        assert len(p.calls) == 2 and p.props[K.STATIC_LIGHT] == VALUE
    assert not p.actions and not p.notices


@pytest.mark.parametrize('loss', ['covered', 'closing', 'stop', 'changed_file'])
def test_av_start_does_not_read_a_covered_or_retired_process_dialog(process, monkeypatch, loss):
    p = process
    monkeypatch.setattr(p.osd.gui, 'getCurrentWindowDialogId',
                        lambda: 10103 if loss == 'covered' else 10116, raising=False)
    if loss != 'closing':
        p.active.add('playerprocessinfo')
    if loss == 'changed_file':
        p.state.url += '.replacement'
    p.osd.notify('bobbi.osd', 'Other.BobbiProcessInfo')
    p.actor.player.onAVStarted()
    p.actor.tick()
    p.notify('Player.OnStop' if loss == 'stop' else 'Player.OnAVStart', 'xbmc')
    p.drain_info()
    assert not {K.DV_CONFIG, K.STATIC_LIGHT, K.HDMI_SIGNAL}.intersection(p.props)
    assert not p.calls and not p.actions and not p.notices


def test_cached_native_qualification_and_kodi_fields_never_issue_additional_reads(process, monkeypatch):
    from bobbi_core import cloud_qualifier

    p = process
    data = p.row['data']
    torrent = data['_torrent']
    qualifier = p.source.qualifier
    monkeypatch.setattr(qualifier, 'download_url', lambda *_: data['url'])
    monkeypatch.setattr(cloud_qualifier, 'map_torrent_file', lambda *_: dict(
        bytes=SIZE, path='/115open/movie.mkv', file_id='file', torrent_file_id=torrent['file']['id'],
        torrent_path=torrent['file']['path']))
    reads = []

    def reader(*_):
        def read(start, end):
            reads.append((start, end))
            yield p.raw[start:end + 1]
        return read

    monkeypatch.setattr(cloud_qualifier, 'http_range_reader', reader)
    receipt = dict(file_id='root', parent_id='dir', status=2, info_hash=torrent['info_hash'])
    provider = SimpleNamespace(session=None, offline_tasks=lambda *_: [receipt])
    request = dict(source_hash=torrent['info_hash'], account='scope', destination='inbox',
                   observation=dict(receipt, state='finished'), targets=[dict(
                       _selection=torrent, media_id='episode', version_key='edition')])
    assert 'static_hdr' not in qualifier(provider, request)['qualification']
    assert len(reads) == 2
    p.show_info()
    p.drain_info()
    assert not p.calls and len(reads) == 2 and p.props[K.STATIC_LIGHT] == VALUE
    p.labels = {'Player.Process(video.dovi.profile)': '8', 'Player.Process(video.dovi.l6.max.cll)': '911',
                'Player.Process(amlogic.eoft_gamut)': 'DV-Std'}
    p.show_info()
    assert not p.osd.info.worker and not p.calls
    assert not {K.DV_CONFIG, K.STATIC_LIGHT, K.HDMI_SIGNAL}.intersection(p.props)


def test_close_cancels_late_result_without_occupying_the_playback_command_worker(process):
    p = process
    started, release = Event(), Event()

    def wait_for_close():
        started.set()
        release.wait(2)

    p.after = wait_for_close
    p.show_info()
    try:
        assert started.wait(1) and p.osd.worker is None
        p.active.discard('playerprocessinfo')
        p.notify('Other.BobbiCloseInfo')
        assert p.osd.info.visit is None
    finally:
        release.set()
    p.drain_info()
    assert not {K.DV_CONFIG, K.STATIC_LIGHT, K.HDMI_SIGNAL}.intersection(p.props)
    assert not p.actions and not p.notices


@pytest.mark.parametrize('fault', ['no_receipt', 'changed_address', 'episode', 'origin', 'revoked', 'cancelled'])
def test_no_read_for_unverified_or_stale_files(process, replay, fault):
    p = process
    if fault == 'no_receipt':
        p.row.pop('prepared_binding')
    elif fault == 'episode':
        p.row['data']['tv_data']['episode'] = 1
    elif fault == 'changed_address':
        p.row['data']['url'] = 'http://127.0.0.1:19798/unverified'
    elif fault == 'origin':
        p.source.qualifier.endpoint = 'http://127.0.0.1:19799'
    elif fault == 'revoked':
        replay.lease.revoked.set()
    else:
        p.row['cancel'].set()
    p.show_info()
    p.drain_info()
    assert not p.calls and not p.actions and not p.notices
    assert K.DV_CONFIG not in p.props and K.STATIC_LIGHT not in p.props


@pytest.mark.parametrize('fault', ['redirect', 'truncated', 'bad_range', 'cancelled', 'stop', 'hidden', 'new_video'])
def test_incomplete_or_retired_read_never_leaks_to_another_visit(process, fault):
    p = process
    if fault == 'redirect':
        p.response.status_code = 302
    elif fault == 'truncated':
        p.raw = p.raw[:-1]
    elif fault == 'bad_range':
        p.response.headers = {}
    elif fault == 'cancelled':
        p.after = p.row['cancel'].set
    p.show_info()
    if fault == 'stop':
        p.notify('Player.OnStop', 'xbmc')
    elif fault == 'new_video':
        p.actor.av_generation += 1
    elif fault == 'hidden':
        p.active.remove('playerprocessinfo')
    p.drain_info()
    assert K.DV_CONFIG not in p.props and K.STATIC_LIGHT not in p.props
    assert not p.actions and not p.notices


def test_information_dialog_preserves_native_priority_and_never_fills_l1_with_file_values():
    skin = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    dialog = ET.parse(skin / 'DialogPlayerProcessInfo.xml')
    variables = ET.parse(skin / 'Variables.xml')
    assert dialog.find("onload[.='NotifyAll(bobbi.osd,BobbiProcessInfo)']").get('condition') == 'Player.HasVideo + $EXP[StockOSD]'
    rows = [{v.get('name'): v.text for v in row.findall('param')}
            for row in dialog.findall(".//include[@content='OSDTelemetryRow']")]
    for field, cond in ((K.DV_CONFIG, '!$EXP[ProcessNativeDV]'), (K.STATIC_LIGHT, '!$EXP[ProcessL6Light]'),
                        (K.HDMI_SIGNAL, 'String.IsEmpty(Player.Process(amlogic.eoft_gamut))')):
        [row] = [it for it in rows if field in it['value']]
        assert cond in row['visible']
        assert 'l1.' not in repr(row)
    [row] = [it for it in rows if 'l1.max.nits' in it['value']]
    assert 'l1.max.nits' in row['visible'] and 'Window(' not in row['value']
    assert variables.find("expression[@name='ProcessL6Light']") is not None
