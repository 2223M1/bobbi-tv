"""Bounded ordinary header qualification, not decoded/media-profile proof."""
import hashlib
from pathlib import Path
import struct
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'addons/script.module.bobbi.core/lib'))
from bobbi_core import matroska_qualification as mkv, media_probe as media


def vint(value):
    width=next(n for n in range(1,9) if value<(1<<(7*n))-1)
    return ((1<<(7*width))|value).to_bytes(width,'big')


def head(ident,size):
    return ident.to_bytes((ident.bit_length()+7)//8,'big')+vint(size)


def elem(ident,data=b''):
    return head(ident,len(data))+data


def integer(ident,value):
    return elem(ident,value.to_bytes(max(1,(value.bit_length()+7)//8),'big'))


def info(duration=1500.0,scale=1000000):
    return elem(mkv.INFO,integer(0x2ad7b1,scale)+elem(0x4489,struct.pack('>d',duration*1000)))


def track(codec=b'V_MPEG4/ISO/AVC',width=1920,height=1080,extra=b'',video_extra=b''):
    return elem(0xae,integer(0xd7,1)+integer(0x83,1)+elem(0x86,codec)
        +elem(0xe0,integer(0xb0,width)+integer(0xba,height)+video_extra)+extra)


def audio_track(number=2, codec=b'A_EAC3', enabled=1, channels=6, rate=48000):
    audio = integer(0x9f, channels) + elem(0xb5, struct.pack('>d', rate))
    return elem(0xae, integer(0xd7, number) + integer(0x83, 2) + integer(0xb9, enabled)
                + elem(0x86, codec) + elem(0xe1, audio))


def dolby_mapping(fourcc=b'dvvC', extra=b'', length=24):
    record = bytes.fromhex('0100103510') + bytes(19)
    return elem(0x41e4, elem(0x41a4, b'Dolby Vision configuration') + elem(0x41e7, fourcc)
                + elem(0x41ed, record[:length]) + extra)


@pytest.mark.parametrize('mapping', [b'', dolby_mapping(), dolby_mapping(b'dvcC', integer(0x41f0, 0))])
def test_native_4k_hevc_multilingual_tracks_need_one_range_and_no_external_process(mapping, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Native probe called the ffprobe bridge')

    monkeypatch.setattr(media, '_probe', forbidden)
    video = track(b'V_MPEGH/ISO/HEVC', 3840, 2160, integer(0x55ee, 0) + mapping)
    subtitles = b''.join(elem(0xae, integer(0xd7, n) + integer(0x73c5, n)
                              + integer(0x83, 17) + elem(0x86, b'S_TEXT/ASS')
                              + elem(0x22b59c, b'eng') + integer(0x88, 0) + integer(0x55aa, 0)
                              + elem(0x6d80, elem(0x6240, elem(0x5034)))) for n in range(4, 50))
    tracks = video + audio_track() + audio_track(3, b'A_AAC', channels=2) + subtitles
    ebml = elem(mkv.EBML, elem(0x4282, b'matroska') + integer(0x4285, 4))
    metadata = info() + elem(mkv.TRACKS, tracks) + chapters()
    cluster_size = 4 * 1024**2
    body = metadata + head(mkv.CLUSTER, cluster_size)
    prefix = ebml + head(mkv.SEGMENT, len(body) + cluster_size) + body
    calls = []

    def read(start, end):
        calls.append((start, end))
        yield prefix.ljust(end + 1, b'\x00')[start:end + 1]

    result = media.qualification_probe(None, len(prefix) + cluster_size, read)
    assert result['method'] == 'matroska_container_header'
    assert result['coverage'] == 'prefix_to_first_cluster' and result['duration'] == 1500
    assert result['chapters_checked'] and result['attachments_bytes'] == 0
    assert result['requests'] == len(calls) == 1 and result['read_bytes'] <= 65536
    assert result['streams'] == [
        dict(codec_type='video', codec_name='hevc', width=3840, height=2160),
        dict(codec_type='audio', codec_name='eac3', channels=6, sample_rate='48000'),
        dict(codec_type='audio', codec_name='aac', channels=2, sample_rate='48000')]


@pytest.mark.parametrize('audio', [
    audio_track(codec=b'A_UNKNOWN'), audio_track(enabled=0), audio_track(channels=0),
    audio_track(rate=100), elem(0xae, integer(0xd7, 2) + integer(0x83, 2) + elem(0x86, b'A_EAC3'))])
def test_native_ambiguous_or_disabled_audio_cannot_grant_audio_evidence(audio):
    source = Sparse(metadata=info() + elem(mkv.TRACKS, track() + audio), attachments=0)
    result = mkv.inspect_headers(source.budget(), 0, native=True)
    assert [s['codec_type'] for s in result['streams']] == ['video']


@pytest.mark.parametrize('mapping', [
    dolby_mapping(b'abcd'), dolby_mapping(length=10), dolby_mapping(extra=integer(0x41f0, 3)),
    dolby_mapping(extra=elem(0x41e7, b'dvcC')), dolby_mapping() + dolby_mapping(),
    dolby_mapping() + integer(0x55ee, 2), integer(0x55ee, 1), elem(0x41e4)])
def test_native_rejects_unknown_duplicate_or_per_block_data(mapping):
    video = track(codec=b'V_MPEGH/ISO/HEVC', extra=mapping)
    source = Sparse(metadata=info() + elem(mkv.TRACKS, video), attachments=0)
    with pytest.raises(mkv.UnsupportedLayout):
        mkv.inspect_headers(source.budget(), 0, native=True)


def test_native_dolby_configuration_requires_hevc_and_leaves_legacy_parser_unchanged():
    for codec, native in [(b'V_MPEG4/ISO/AVC', True), (b'V_MPEGH/ISO/HEVC', False)]:
        video = track(codec=codec, extra=dolby_mapping())
        source = Sparse(metadata=info() + elem(mkv.TRACKS, video))
        with pytest.raises(mkv.UnsupportedLayout):
            mkv.inspect_headers(source.budget(), 0, native=native)


def chapters(ordered=None,extra=b'',atom_extra=b'',start=0,end=None,nested=b''):
    atom=integer(0x73c4,1)+integer(0x91,start)+atom_extra+nested
    if end is not None:atom+=integer(0x92,end)
    edition=integer(0x45bc,1)+(integer(0x45dd,ordered) if ordered is not None else b'')+extra+elem(0xb6,atom)
    return elem(mkv.CHAPTERS,elem(0x45b9,edition))


class Sparse:
    def __init__(self,metadata=None,chapters_data=None,attachments=15*1024*1024,tail=b'',unknown=False,cluster_bytes=2*1024*1024,
                 cluster_window=0):
        ebml=elem(mkv.EBML,elem(0x4282,b'matroska')+integer(0x4285,4))
        metadata=info()+elem(mkv.TRACKS,track()) if metadata is None else metadata
        after=(chapters() if chapters_data is None else chapters_data)+tail+head(mkv.CLUSTER,cluster_bytes)
        payload=len(metadata)+len(head(mkv.ATTACHMENTS,attachments))+attachments+len(after)+cluster_bytes
        segment=(mkv.SEGMENT.to_bytes(4,'big')+b'\xff') if unknown else head(mkv.SEGMENT,payload)
        prefix=ebml+segment+metadata+head(mkv.ATTACHMENTS,attachments)
        self.font=(len(prefix),len(prefix)+attachments)
        self.pieces=[(0,prefix),(self.font[1],after + bytes(cluster_window))]
        self.size=self.font[1]+len(after)+cluster_bytes
        self.calls=[]
    def read(self,start,end):
        self.calls.append((start,end))
        for offset,data in self.pieces:
            if offset<=start<=end<offset+len(data):
                yield data[start-offset:end-offset+1]
                return
        pytest.fail('Attachment or Cluster payload was read')
    def budget(self,cancelled=lambda:False):
        return media.RangeBudget(self.size,self.read,cancelled)


def ass_entry(number=7, size=190082, codec=b'S_TEXT/ASS', kind=17, extra=b''):
    # Deliberately put the type and codec after the private data.
    return elem(0xae, integer(0xd7, number) + elem(0x63a2, bytes(size))
                + integer(0x83, kind) + elem(0x86, codec) + extra)


@pytest.mark.parametrize('binary', [None, 'configured'])
@pytest.mark.parametrize('medium,voids', [(1926, 0), (1926, 3), (56000, 1)])
def test_large_ass_private_headers_leave_only_bounded_qualification_reads(monkeypatch, binary, medium, voids):
    # Synthetic eight-track layout with the observed Tracks, ASS private and
    # attachment sizes. No real scripts, audio, pictures or attachment data.
    monkeypatch.setattr(media, '_probe', lambda *a, **kw: pytest.fail('unexpected demux'))
    tracks = (track() + audio_track(codec=b'A_FLAC') + audio_track(3, b'A_AAC')
              + audio_track(4, b'A_AAC') + ass_entry(5, medium) + ass_entry(6, 1309)
              + ass_entry() + ass_entry(8, 217856))
    if medium == 1926:
        tracks += elem(0xec, bytes(412073 - len(tracks) - 3))
        assert len(tracks) == 412073
    metadata = (elem(mkv.SEEKHEAD, elem(0xec, bytes(97))) + elem(0xec, bytes(3992))
                + info() + elem(mkv.TRACKS, tracks) + elem(0xec, bytes(1262)) + elem(0xec)*voids)
    chapter = chapters(atom_extra=elem(0x80, elem(0x85, bytes(120))))
    source = Sparse(metadata=metadata, attachments=25362841, cluster_bytes=4744329824,
                    chapters_data=chapter, tail=elem(0xec, bytes(101)))
    calls = []

    def read(start, end):
        calls.append((start, end))
        for offset, data in source.pieces:
            if offset <= start < offset + len(data):
                if binary and offset == 0:
                    assert end < offset + len(data)
                yield data[start-offset:end-offset+1].ljust(end-start+1, b'\0')
                return
        pytest.fail('Downloaded attachment or cluster')

    result = media.qualification_probe(binary, source.size, read)
    assert result['method'] == 'matroska_container_header' and result['duration'] == 1500
    assert result['attachments_bytes'] == 25362841 and result['chapters_checked']
    assert result['streams'][0]['codec_name'] == 'h264'
    assert all(s['codec_type'] in ('video', 'audio') for s in result['streams'])
    assert result['requests'] == len(calls) < 24
    assert result['read_bytes'] == sum(end-start+1 for start, end in calls) < 128 * 1024
    if binary:
        assert all(end < source.font[0] or start >= source.font[1] for start, end in calls)
        assert len([start for start, _ in calls if start >= source.font[1]]) == 1


@pytest.mark.parametrize('entry', [
    ass_entry(kind=2), ass_entry(codec=b'S_TEXT/UTF8'), ass_entry(codec=b''),
    ass_entry(extra=elem(0x63a2)), ass_entry(extra=integer(0x83, 17)),
    ass_entry(extra=elem(0x6d80, elem(0x6240, elem(0x5035)))),
    ass_entry(extra=elem(0x23314f)), ass_entry(extra=elem(0xec, bytes(65536))),
    ass_entry(extra=head(0x536e, 100)), ass_entry(number=1),
    elem(0xae, integer(0xd7, 7) + elem(0x63a2, bytes(90000))),
    elem(0xae, integer(0xd7, 7) + integer(0x83, 17) + elem(0x86, b'S_TEXT/ASS')
         + head(0x63a2, 100000) + bytes(90000)),
], ids=lambda entry: 'bytes-' + str(len(entry)))
def test_sparse_tracks_still_reject_ambiguous_or_oversized_fields(entry):
    source = Sparse(metadata=info() + elem(mkv.TRACKS, track() + entry), cluster_window=16384)
    with pytest.raises(mkv.UnsupportedLayout) as raised:
        mkv.inspect_headers(source.budget(), 1)
    assert raised.value.stage == 'tracks'


def test_sparse_tracks_provider_failure_is_terminal(monkeypatch):
    source = Sparse(metadata=info() + elem(mkv.TRACKS, track() + ass_entry()), cluster_window=16384)
    monkeypatch.setattr(media, '_probe', lambda *a, **kw: pytest.fail('retried provider fault'))

    def read(start, end):
        if 190000 < start < source.font[0]:
            raise media.ProbeError('EXACT_RANGE_UNAVAILABLE')
        yield from source.read(start, end)

    with pytest.raises(media.ProbeError, match='EXACT_RANGE_UNAVAILABLE'):
        media.qualification_probe('configured', source.size, read)


def test_sparse_tracks_prefetch_respects_original_soft_scan_limit(monkeypatch):
    scripts = b''.join(ass_entry(number) for number in range(2, 10))
    source = Sparse(metadata=info() + elem(mkv.TRACKS, track() + scripts), cluster_window=16384)

    def fallback(*args, **kwargs):
        budget = kwargs['budget']
        assert 0 < budget.count == sum(end-start+1 for start, end in source.calls) <= 128 * 1024
        assert budget.requests == len(source.calls) <= 24
        return {'fallback': True}

    monkeypatch.setattr(media, '_probe', fallback)
    assert media.qualification_probe('configured', source.size, source.read) == {'fallback': True}


@pytest.mark.parametrize('unknown',[False,True])
def test_complete_prefix_actual_chapters_skips_large_attachment_and_emits_only_real_facts(unknown):
    source=Sparse(unknown=unknown)
    result=media.qualification_probe('not-invoked',source.size,source.read)
    assert result['duration']==1500 and result['streams']==[dict(codec_type='video',codec_name='h264',width=1920,height=1080)]
    assert result['method']=='matroska_container_header' and result['chapters_checked']
    assert result['attachments_bytes']==15*1024*1024 and result['read_bytes']<1024
    assert result['requests']<=32 and len(result['probe_sha256'])==64
    assert all(end<source.font[0] or start>=source.font[1] for start,end in source.calls)
    assert all(key not in result['streams'][0] for key in ('index','pix_fmt','avg_frame_rate','channel_layout'))


@pytest.mark.parametrize('metadata',[info()+elem(mkv.TRACKS,track(codec=b'V_UNKNOWN')),
    info()+elem(mkv.TRACKS,track(width=0)),info()+elem(mkv.TRACKS,track(height=16385)),
    info(float('nan'))+elem(mkv.TRACKS,track()),info(float('inf'))+elem(mkv.TRACKS,track()),
    info(-1)+elem(mkv.TRACKS,track()),info(scale=0)+elem(mkv.TRACKS,track()),
    elem(mkv.INFO,b'')+elem(mkv.TRACKS,track()),info()+info()+elem(mkv.TRACKS,track()),
    info()+elem(mkv.TRACKS,track())+elem(mkv.TRACKS,track()),
    info()+elem(mkv.TRACKS,track()+track()),info()+elem(mkv.TRACKS,track(extra=elem(0x6d80))),
    info()+elem(mkv.TRACKS,track(extra=integer(0x23314f,1))),
    elem(mkv.INFO,elem(0x4489,struct.pack('>d',1500))+elem(0x3cb923,b'external'))+elem(mkv.TRACKS,track())])
def test_missing_ambiguous_external_encoded_or_unsupported_facts_never_qualify(metadata):
    source=Sparse(metadata=metadata)
    with pytest.raises(mkv.UnsupportedLayout):mkv.inspect_headers(source.budget(),media.BYTE_BUDGET-media.ANALYSIS_BYTES)


@pytest.mark.parametrize('chapters_data',[chapters(ordered=1),chapters(ordered=2),
    chapters(extra=integer(0x45dd,0)+integer(0x45dd,0)),chapters(atom_extra=elem(0x6e67,b'external')),
    chapters(atom_extra=integer(0x6ebc,1)),chapters(atom_extra=elem(0x6944,b'')),
    chapters(atom_extra=elem(0x8f,b'')),chapters(start=2,end=1),
    chapters(atom_extra=integer(0x91,0)),chapters(atom_extra=elem(0x99,b'unknown'))])
def test_ordered_external_process_conflicting_or_unknown_chapters_are_unsupported(chapters_data):
    source=Sparse(chapters_data=chapters_data)
    with pytest.raises(mkv.UnsupportedLayout):mkv.inspect_headers(source.budget(),1)


def test_known_nondefault_nested_display_chapters_are_safe_without_duration_guess():
    display=elem(0x80,elem(0x85,b'private chapter title')+elem(0x437c,b'eng'))
    nested=elem(0xb6,integer(0x91,2000000000000)+display)
    source=Sparse(chapters_data=chapters(ordered=0,extra=integer(0x45db,0),nested=nested))
    result=mkv.inspect_headers(source.budget(),1)
    assert result['duration']==1500 and result['chapters_checked']  # Do not invent timeline from chapter labels.


def test_unsupported_fallback_reuses_same_budget_and_single_lane(monkeypatch):
    source=Sparse(attachments=1,cluster_bytes=17*1024*1024)
    observed=[]
    def fallback(binary,size,read,cancelled,transferred,**kwargs):
        budget=kwargs['budget']
        assert budget.count>0 and budget.requests>0
        assert not media._LANE.acquire(blocking=False)
        observed.append((budget.count,budget.requests,budget.started))
        return {'fallback':True}
    monkeypatch.setattr(media,'_probe',fallback)
    assert media.qualification_probe('binary',source.size,source.read)=={'fallback':True}
    assert len(observed)==1 and media._LANE.acquire(blocking=False)
    media._LANE.release()


def test_many_small_voids_use_soft_scan_cap_then_same_remaining_budget(monkeypatch):
    source=Sparse(metadata=info()+elem(mkv.TRACKS,track())+elem(0xec)*60,attachments=1,cluster_bytes=17*1024*1024)
    seen=[]
    def fallback(*args,**kwargs):
        budget=kwargs['budget'];seen.append(budget.requests)
        assert budget.requests==24 and budget.count<128*1024
        return {'fallback':True}
    monkeypatch.setattr(media,'_probe',fallback)
    assert media.qualification_probe('binary',source.size,source.read)=={'fallback':True}
    assert seen==[24]


@pytest.mark.parametrize('delay', [9, 20])
def test_native_probe_uses_its_remaining_time_without_hiding_a_timeout(delay):
    clock = [0]
    source = Sparse()
    def read(start, end):
        clock[0] = delay
        yield from source.read(start, end)
    budget = media.RangeBudget(source.size, read, lambda: False, clock=lambda: clock[0])
    if delay == 20:
        with pytest.raises(media.ProbeError, match='TIME_BUDGET'):
            mkv.inspect_headers(budget, 0, native=True)
    else:
        assert mkv.inspect_headers(budget, 0, native=True)['duration'] == 1500


def test_soft_time_cap_reserves_same_total_budget_without_sleep(monkeypatch):
    clock=[0.0]
    source=Sparse(metadata=info()+elem(mkv.TRACKS,track())+elem(0xec)*20,attachments=1,cluster_bytes=17*1024*1024)
    def slow_read(start,end):
        clock[0]+=1.0
        yield from source.read(start,end)
    original=media.RangeBudget
    monkeypatch.setattr(media,'RangeBudget',lambda size,read,cancelled:original(size,read,cancelled,clock=lambda:clock[0]))
    def fallback(*args,**kwargs):
        budget=kwargs['budget']
        assert 8<=clock[0]<10 and budget.started==0 and budget.requests<24
        return {'fallback':True}
    monkeypatch.setattr(media,'_probe',fallback)
    assert media.qualification_probe('binary',source.size,slow_read)=={'fallback':True}


@pytest.mark.parametrize('size',[1024,14*1024*1024,15*1024*1024,16*1024*1024])
def test_small_file_bypasses_prefix_entirely_and_keeps_original_byte_accounting(monkeypatch,size):
    source=Sparse(attachments=1)
    source.size=size
    def fallback(*args,**kwargs):
        budget=kwargs['budget']
        assert budget.count==0 and budget.requests==0 and source.calls==[]
        return {'original':True}
    monkeypatch.setattr(media,'_probe',fallback)
    assert media.qualification_probe('binary',source.size,source.read)=={'original':True}


def test_ordinary_large_file_never_reads_tracks_or_chapters_bodies_before_fallback(monkeypatch):
    metadata=info()+elem(mkv.TRACKS,track(extra=elem(0x63a2,b'private codec data'*2000)))
    source=Sparse(metadata=metadata,attachments=1,cluster_bytes=17*1024*1024)
    def fallback(*args,**kwargs):
        assert kwargs['budget'].count<256 and all(end-start+1<100 for start,end in source.calls)
        return {'fallback':True}
    monkeypatch.setattr(media,'_probe',fallback)
    assert media.qualification_probe('binary',source.size,source.read)=={'fallback':True}


@pytest.mark.parametrize('explicit',[False,True])
def test_only_plain_subtitle_packet_zlib_is_supported_without_decoding(explicit):
    encoding=(integer(0x5031,0)+integer(0x5032,1)+integer(0x5033,0) if explicit else b'')
    encoding+=elem(0x5034,integer(0x4254,0)+elem(0x4255) if explicit else b'')
    subtitle=elem(0xae,integer(0xd7,2)+elem(0x6d80,elem(0x6240,encoding))+integer(0x83,17)+elem(0x86,b'S_TEXT/ASS'))
    source=Sparse(metadata=info()+elem(mkv.TRACKS,track()+subtitle))
    result=media.qualification_probe('unused',source.size,source.read)
    assert result['method']=='matroska_container_header' and len(result['streams'])==1
    assert result['streams'][0]['codec_type']=='video'


@pytest.mark.parametrize('kind,encoding',[(1,elem(0x5034)),(2,elem(0x5034)),
    (17,integer(0x5032,0)+elem(0x5034)),(17,integer(0x5032,2)+elem(0x5034)),
    (17,integer(0x5032,4)+elem(0x5034)),(17,integer(0x5033,1)+elem(0x5034)),
    (17,elem(0x5034,integer(0x4254,3))),(17,elem(0x5034,integer(0x4254,1))),
    (17,elem(0x5034,elem(0x4255,b'x'))),(17,elem(0x5034)+elem(0x5035)),
    (17,b''),(17,elem(0x5034)+integer(0x5031,0)+integer(0x5031,0)),
    (17,elem(0x5034,elem(0x4256)))])
def test_other_content_encoding_combinations_remain_unsupported(kind,encoding):
    encoded=elem(0xae,integer(0xd7,2)+integer(0x83,kind)+elem(0x6d80,elem(0x6240,encoding)))
    source=Sparse(metadata=info()+elem(mkv.TRACKS,track()+encoded))
    with pytest.raises(mkv.UnsupportedLayout) as raised:mkv.inspect_headers(source.budget(),1)
    assert raised.value.element_id==0x6d80


@pytest.mark.parametrize('fault',['cancel','io','deadline','bytes','requests'])
def test_terminal_failures_never_fallback_or_leave_lane_owned(monkeypatch,fault):
    source=Sparse()
    def forbidden(*args,**kwargs):pytest.fail('Terminal failure attempted ffprobe fallback')
    monkeypatch.setattr(media,'_probe',forbidden)
    cancelled=lambda: fault=='cancel'
    if fault=='io':
        def read(*args):raise media.ProbeError('EXACT_RANGE_UNAVAILABLE')
    else:read=source.read
    original=media.RangeBudget
    if fault in ('deadline','bytes','requests'):
        def budget(*args):
            value=original(*args)
            if fault=='deadline':value.started-=21
            if fault=='bytes':value.count=media.BYTE_BUDGET
            if fault=='requests':value.requests=32
            return value
        monkeypatch.setattr(media,'RangeBudget',budget)
    with pytest.raises(media.ProbeError):media.qualification_probe('binary',source.size,read,cancelled)
    assert media._LANE.acquire(blocking=False)
    media._LANE.release()


def test_advertised_uncovered_chapters_or_conflicting_info_never_qualify():
    for identifier in (mkv.INFO,mkv.TRACKS,mkv.CHAPTERS):
        seek=elem(mkv.SEEKHEAD,elem(0x4dbb,elem(0x53ab,identifier.to_bytes(4,'big'))+integer(0x53ac,999)))
        source=Sparse(metadata=seek+info()+elem(mkv.TRACKS,track()))
        with pytest.raises(mkv.UnsupportedLayout):mkv.inspect_headers(source.budget(),1)


def test_real_large_attachment_fixture_header_facts_match_actual_ffprobe(tmp_path):
    import json, shutil, subprocess

    ffmpeg, binary = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not binary:
        pytest.skip('FFmpeg and ffprobe are needed for the independent container comparison')
    payload = b'Bobbi attachment fixture' * (20 * 1024 * 1024 // 24)
    attachment = tmp_path / 'attachment.bin'
    attachment.write_bytes(payload)
    path = tmp_path / 'large_attachment.mkv'
    subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-f', 'lavfi',
                    '-i', 'color=size=128x72:rate=24:duration=3', '-c:v', 'mpeg2video',
                    '-attach', str(attachment), '-metadata:s:t', 'mimetype=application/octet-stream',
                    str(path)], check=True, timeout=20)
    # Muxer versions place the attachment at different offsets.
    start_of_data = path.read_bytes().index(payload)
    called=[]
    with path.open('rb') as stream:
        def read(start,end):
            called.append((start,end));stream.seek(start)
            remaining=end-start+1
            while remaining:
                chunk=stream.read(min(remaining,65536))
                if not chunk:return
                remaining-=len(chunk)
                yield chunk
        result=media.qualification_probe(binary,path.stat().st_size,read)
    actual=json.loads(subprocess.check_output([binary,'-v','error','-show_entries',
        'format=duration:stream=codec_type,codec_name,width,height','-of','json',str(path)],timeout=20))
    video=next(row for row in actual['streams'] if row['codec_type']=='video')
    assert result['method']=='matroska_container_header' and result['duration']==pytest.approx(float(actual['format']['duration']))
    assert result['streams'][0] == {k: video[k] for k in ('codec_type', 'codec_name', 'width', 'height')}
    assert result['read_bytes'] < 65536
    assert all(end < start_of_data or start >= start_of_data + len(payload) for start, end in called)


def test_worker_injection_preserves_profile_and_direct_subtitle_paths():
    text=(ROOT/'addons/script.module.bobbi.core/lib/bobbi_core/preparation_host.py').read_text(encoding='utf-8')
    assert 'inspect=qualification_probe' in text
    from bobbi_core.cloud_qualifier import CloudQualifier
    assert CloudQualifier.__init__.__defaults__[-1] is media.probe
    direct=(ROOT/'addons/script.module.bobbi.core/lib/bobbi_core/direct_cloud_io.py').read_text(encoding='utf-8')
    assert 'result = probe(self.qualifier.binary' in direct and 'qualification_probe' not in direct


def chapter_prefix(*, edition_flags=b'', extra=b'', copies=1, start=10_500_000_000):
    first = elem(0xb6, integer(0x73c4, 1) + integer(0x91, 0))
    second = elem(0xb6, integer(0x73c4, 2) + integer(0x91, start) + extra)
    edition = elem(0x45b9, integer(0x45bc, 1) + edition_flags + first + second)
    source = Sparse(chapters_data=elem(mkv.CHAPTERS, edition * copies), attachments=0)
    return b''.join(block for _, block in source.pieces), source.size


def test_only_recover_subsecond_chapter_time_when_all_kodi_marks_agree():
    prefix, size = chapter_prefix()
    assert mkv.refine_chapters(prefix, size, 1500., (10000,)) == (10500,)
    assert mkv.refine_chapters(prefix, size, 1500., (10001,)) == (10500,)
    for data, duration, marks in [(prefix[:-5], 1500., (10000,)), (prefix, 1498., (10000,)),
                                  (prefix, 1500., (11000,)), (prefix, 1500., (10000, 20000))]:
        assert mkv.refine_chapters(data, size, duration, marks) == ()


@pytest.mark.parametrize('options', [
    dict(edition_flags=integer(0x45bd, 1)), dict(edition_flags=integer(0x45dd, 1)),
    dict(extra=integer(0x98, 1)), dict(extra=integer(0x4598, 0)),
    dict(extra=elem(0xb6, integer(0x91, 11_000_000_000))), dict(copies=2), dict(start=0),
])
def test_do_not_project_an_ambiguous_edition_onto_kodi(options):
    prefix, size = chapter_prefix(**options)
    assert mkv.refine_chapters(prefix, size, 1500., (10000,)) == ()


def test_native_dv_uses_codec_defined_maximum_even_without_mapping_name():
    # S01E02 9.54 GiB HEVC, mapping present with no per-block ID.
    record = bytes.fromhex('0100103510') + bytes(19)
    mapping = elem(0x41e4, elem(0x41e7, b'dvvC') + elem(0x41ed, record))
    video = track(b'V_MPEGH/ISO/HEVC', 3840, 1744, integer(0x55ee, 1) + mapping)
    source = Sparse(metadata=info() + elem(mkv.TRACKS, video + audio_track()), attachments=0)
    facts = mkv.inspect_headers(source.budget(), 0, native=True)
    assert facts['streams'][0]['codec_name'] == 'hevc'
    assert facts['streams'][1]['channels'] == 6
