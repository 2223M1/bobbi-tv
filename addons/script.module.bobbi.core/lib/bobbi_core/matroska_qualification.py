"""Bounded Matroska headers for media qualification and local chapter times.

Not a demuxer, whole-file validator, release profile, or subtitle/font reader.
Only the continuous Segment prefix through its first Cluster is covered. All
I/O belongs to the caller. Local refinement sees only a byte prefix in memory.
"""
import math
import struct


class UnsupportedLayout(ValueError):
    def __init__(self,reason='LAYOUT_UNSUPPORTED'):
        super().__init__('MATROSKA_HEADER_UNSUPPORTED')
        self.reason=reason


EBML, SEGMENT, CLUSTER = 0x1a45dfa3, 0x18538067, 0x1f43b675
INFO, TRACKS, ATTACHMENTS, CHAPTERS = 0x1549a966, 0x1654ae6b, 0x1941a469, 0x1043a770
SEEKHEAD, CUES, TAGS = 0x114d9b74, 0x1c53bb6b, 0x1254c367
SKIP = {0xec, 0xbf}  # Void / CRC, not timing or track declarations.
SCAN_BYTES = 128 * 1024
TRACK_BYTES = 64 * 1024
CODECS = {'V_MPEG4/ISO/AVC':'h264', 'V_MPEGH/ISO/HEVC':'hevc', 'V_AV1':'av1',
          'V_VP9':'vp9', 'V_VP8':'vp8', 'V_MPEG2':'mpeg2video', 'V_FFV1':'ffv1'}
AUDIO_CODECS = {b'A_AAC': 'aac', b'A_AC3': 'ac3', b'A_EAC3': 'eac3', b'A_DTS': 'dts',
                b'A_TRUEHD': 'truehd', b'A_FLAC': 'flac', b'A_OPUS': 'opus',
                b'A_VORBIS': 'vorbis', b'A_MPEG/L3': 'mp3', b'A_MPEG/L2': 'mp2'}
TRACK_FIELDS = {0xd7,0x73c5,0x83,0xb9,0x88,0x55aa,0x55ab,0x55ac,0x55ad,0x55ae,0x55af,
                0x9c,0x6de7,0x6df8,0x23e383,0x234e7a,0x536e,0x22b59c,0x22b59d,
                0x86,0x63a2,0x258688,0x7446,0x3a9697,0x3b4040,0x26b240,0xaa,
                0x56aa,0x56bb,0x55ee,0xe0,0xe1}
VIDEO_FIELDS = {0x9a,0x9d,0x53b8,0x53c0,0xb0,0xba,0x54aa,0x54bb,0x54cc,0x54dd,
                0x54b0,0x54ba,0x54b2,0x54b3,0x2eb524,0x55b0}


def unsupported(reason='LAYOUT_UNSUPPORTED'):
    raise UnsupportedLayout(reason)


def vint(data, offset, maximum, identifier=False):
    if offset >= len(data) or not data[offset]:
        unsupported()
    width, marker = 1, 0x80
    while not data[offset] & marker:
        width, marker = width+1, marker >> 1
    if width > maximum or offset+width > len(data):
        unsupported()
    raw = int.from_bytes(data[offset:offset+width], 'big')
    value = raw if identifier else raw & ((1 << (7*width))-1)
    if identifier and raw == (1 << (7*width+1))-1:
        unsupported()
    return value, width, not identifier and value == (1 << (7*width))-1


def uint(data):
    if not 1 <= len(data) <= 8:
        unsupported()
    return int.from_bytes(data, 'big')


def floating(data):
    if len(data) not in (4,8):
        unsupported()
    value = struct.unpack('>f' if len(data)==4 else '>d', data)[0]
    if not math.isfinite(value) or value <= 0:
        unsupported()
    return value


class Headers:
    def __init__(self, budget, minimum_attachments, native=False):
        self.budget, self.minimum_attachments = budget, minimum_attachments
        self.native = native
        # Multi-language releases can have dozens of TrackEntry records. The
        # track count, byte limits and per-element cancellation checks still apply.
        self.element_limit = 4096 if native else 512
        self.elements = self.metadata_bytes = self.atoms = 0
        self.chapter_times = ()
        self.hevc = self.first_cluster = None
        self.native_tracks = []
        self.initial_requests,self.initial_bytes=budget.requests,budget.count
        self.initial_time=budget.clock()
        self.stage,self.last_element='prefix',None

    def read(self, start, size):
        self.budget.guard()  # Real cancellation/deadline is terminal, not soft fallback.
        # Reserve demux time only when there is an external demuxer. A slow
        # native range must not be reported as an unsupported file layout.
        if (self.budget.requests-self.initial_requests>=24
                or (not self.native and self.budget.clock()-self.initial_time>=8)
                or self.budget.count-self.initial_bytes+size>SCAN_BYTES):
            unsupported('PREFIX_SCAN_LIMIT')
        if size <= 0 or start < 0 or start+size > self.budget.size:
            unsupported()
        # RangeBudget counts actual bytes/digest/requests; no guessed skipped bytes.
        data = b''.join(self.budget.chunks(start,start+size-1))
        if len(data) != size:
            from bobbi_core.media_probe import ProbeError
            raise ProbeError('TRUNCATED_RANGE')
        return data

    def header(self, offset, bound, segment=False):
        self.budget.guard()
        if offset < 0 or offset >= bound or bound > self.budget.size:
            unsupported()
        prefix = self.read(offset,min(5,bound-offset))
        ident, width, _ = vint(prefix,0,4,True)
        self.last_element=ident
        if width >= len(prefix):
            unsupported()
        first = prefix[width]
        if not first:
            unsupported()
        size_width, marker = 1, 0x80
        while not first & marker:
            size_width, marker = size_width+1, marker >> 1
        if size_width > 8 or offset+width+size_width > bound:
            unsupported()
        needed = width+size_width
        if needed > len(prefix):
            prefix += self.read(offset+len(prefix),needed-len(prefix))
        size, _, unknown = vint(prefix,width,8)
        payload = offset+needed
        if unknown and not (segment and ident==SEGMENT):
            unsupported()
        end = bound if unknown else payload+size
        if end > bound:
            unsupported()
        return ident,payload,end

    def body(self, payload, end, limit):
        size=end-payload
        if size > limit or self.metadata_bytes+size > 192*1024:
            unsupported()
        self.metadata_bytes+=size
        return self.read(payload,size) if size else b''

    def count_element(self):
        self.budget.guard()
        self.elements += 1
        if self.elements > self.element_limit:
            unsupported()

    def children(self, data, depth=0):
        if depth > 8:
            unsupported()
        offset=0
        while offset<len(data):
            self.count_element()
            ident,width,_=vint(data,offset,4,True)
            self.last_element=ident
            size,size_width,unknown=vint(data,offset+width,8)
            payload=offset+width+size_width
            end=payload+size
            if unknown or end>len(data):
                unsupported()
            yield ident,data[payload:end]
            offset=end

    def ebml(self,data):
        values={}
        for ident,value in self.children(data):
            if ident in SKIP: continue
            if ident not in {0x4286,0x42f7,0x42f2,0x42f3,0x4282,0x4287,0x4285} or ident in values:
                unsupported()
            values[ident]=value
        if values.get(0x4282)!=b'matroska':
            unsupported()
        for ident,default,maximum in ((0x42f7,1,1),(0x42f2,4,4),(0x42f3,8,8),(0x4285,1,4)):
            value=uint(values[ident]) if ident in values else default
            if not 1<=value<=maximum:
                unsupported()

    def info(self,data):
        values={}
        allowed={0x2ad7b1,0x4489,0x4d80,0x5741,0x7ba9,0x4461,0x73a4,0x7384}
        for ident,value in self.children(data):
            if ident in SKIP: continue
            if ident not in allowed or ident in values:
                unsupported()  # Includes external/linked segments and ChapterTranslate.
            values[ident]=value
        if 0x4489 not in values:
            unsupported()
        scale=uint(values[0x2ad7b1]) if 0x2ad7b1 in values else 1000000
        if not 0<scale<=1000000000:
            unsupported()
        duration=floating(values[0x4489])*scale/1000000000
        if not math.isfinite(duration) or duration<=0:
            unsupported()
        return duration

    def dolby_configuration(self, data):
        # dvcC/dvvC describe the existing HEVC track. Accept only the static
        # configuration, never a mapping for per-packet BlockAdditional data.
        fields = {}
        for key, value in self.children(data, 2):
            if key in SKIP:
                continue
            if key not in {0x41f0, 0x41a4, 0x41e7, 0x41ed} or key in fields:
                unsupported('BLOCK_ADDITION_UNSUPPORTED')
            fields[key] = value
        record = fields.get(0x41ed, b'')
        if (fields.get(0x41e7) not in (b'dvcC', b'dvvC')
                or uint(fields.get(0x41f0, b'\x00')) != 0
                or len(record) != 24 or record[0] != 1):
            unsupported('BLOCK_ADDITION_UNSUPPORTED')
        return record

    def audio_track(self, values):
        # Direct cloud playback needs an enabled audio stream. Do not infer
        # one from a track label or from Matroska's default channel count.
        codec = AUDIO_CODECS.get(values.get(0x86))
        if not codec or 0xe1 not in values or uint(values.get(0xb9, b'\x01')) != 1:
            return None
        fields = {}
        for key, value in self.children(values[0xe1], 2):
            if key in SKIP:
                continue
            if key not in {0xb5, 0x78b5, 0x9f, 0x6264, 0x52f1} or key in fields:
                return None
            fields[key] = value
        if 0x9f not in fields or 0xb5 not in fields:
            return None
        channels, rate = uint(fields[0x9f]), floating(fields[0xb5])
        if 1 <= channels <= 64 and 8000 <= rate <= 768000 and rate.is_integer():
            stream = dict(codec_type='audio', codec_name=codec, channels=channels, sample_rate=str(int(rate)))
            return stream, fields
        return None

    def sparse_tracks(self, start, end):
        # Large ASS scripts can dominate Tracks. Walk only the two outer
        # levels by offset. Keep the usual 64 KiB limit on everything except
        # the opaque private bytes of a confirmed ASS subtitle.
        initial = self.metadata_bytes

        def items(at, bound, entry=False):
            while at < bound:
                self.count_element()
                key, payload, upper = self.header(at, bound)
                nested = not entry and key == 0xae
                omitted = entry and key == 0x63a2 and upper - payload > TRACK_BYTES
                self.metadata_bytes += (payload if nested or omitted else upper) - at
                if self.metadata_bytes - initial > TRACK_BYTES or self.metadata_bytes > 192 * 1024:
                    unsupported()
                if nested:
                    yield key, items(payload, upper, True)
                elif omitted:
                    yield key, None
                else:
                    yield key, self.read(payload, upper - payload) if upper > payload else b''
                at = upper

        return self.track_entries(items(start, end))

    def tracks(self,data):
        return self.track_entries((ident, self.children(entry, 1)) for ident, entry in self.children(data))

    def track_entries(self, entries):
        videos, audio, numbers=[],[],set()
        count=0
        for ident,fields in entries:
            if ident in SKIP: continue
            if ident!=0xae:
                unsupported()
            count+=1
            if count>128:
                unsupported()
            values={}
            for key,value in fields:
                if key in SKIP: continue
                if key not in TRACK_FIELDS and key!=0x6d80 and not (self.native and key==0x41e4):
                    unsupported('TRACK_FIELD_UNSUPPORTED')
                if key in values:
                    unsupported('TRACK_FIELD_DUPLICATE')
                values[key]=value
            if 0x6d80 in values:
                # Collect the whole entry first; TrackType has no subtitle default.
                summary=self.encoding_diagnostic(values.get(0x83),values[0x6d80])
                encodings=summary['encodings']
                plain_subtitle_zlib=(summary['complete'] and summary['track_type']==17 and len(encodings)==1
                    and all(encodings[0][key]==value for key,value in
                        (('order',0),('scope',1),('type',0),('algorithm',0),('settings_bytes',0),('encryption_present',False))))
                if not plain_subtitle_zlib:
                    self.last_element=0x6d80
                    error=UnsupportedLayout('TRACK_FIELD_UNSUPPORTED')
                    error.encoding=summary
                    raise error
                # This encodes subtitle packets only. No decompression, subtitle
                # readiness, font proof, video fact or media profile is inferred.
            if 0xd7 not in values or 0x83 not in values:
                self.last_element=0xae
                unsupported('TRACK_FIELD_REQUIRED')
            number,kind=uint(values[0xd7]),uint(values[0x83])
            # CodecID and TrackType may follow CodecPrivate. Check them only
            # after duplicate fields and the rest of this entry were parsed.
            if values.get(0x63a2, b'') is None and (kind != 17 or values.get(0x86) != b'S_TEXT/ASS'):
                self.last_element = 0x63a2
                unsupported('TRACK_FIELD_UNSUPPORTED')
            if not 0<number<2**63 or number in numbers or not 1<=kind<=254:
                unsupported()
            numbers.add(number)
            # MaxBlockAdditionID=1 is used by muxers with a Dolby Vision
            # configuration. Accept only this codec-defined maximum with an
            # independently checked HEVC mapping. Never infer DV playback.
            maximum = uint(values.get(0x55ee, b'\x00'))
            if maximum and not (self.native and maximum == 1 and 0x41e4 in values):
                self.last_element=0x55ee
                unsupported('BLOCK_ADDITION_UNSUPPORTED')
            configuration = None
            if 0x41e4 in values:
                if kind != 1 or values.get(0x86) != b'V_MPEGH/ISO/HEVC':
                    unsupported('BLOCK_ADDITION_UNSUPPORTED')
                configuration = self.dolby_configuration(values[0x41e4])
            if self.native and kind == 2:
                parsed = self.audio_track(values)
                if parsed:
                    audio.append(parsed[0])
                # Keep even an unrecognised or disabled audio declaration for
                # the stricter same-pack check. Never reparse or reread Tracks.
                self.native_tracks.append((count - 1, kind, values, parsed[1] if parsed else None))
            if kind!=1: continue
            if uint(values.get(0xb9,b'\x01'))!=1 or 0x86 not in values or 0xe0 not in values:
                unsupported()
            self.last_element=0x86
            try: codec=CODECS[values[0x86].decode('ascii')]
            except (UnicodeError,KeyError): unsupported('CODEC_UNSUPPORTED')
            dimensions={}
            for key,value in self.children(values[0xe0],2):
                if key in SKIP: continue
                if key not in VIDEO_FIELDS: unsupported('VIDEO_FIELD_UNSUPPORTED')
                if key in dimensions: unsupported('VIDEO_FIELD_DUPLICATE')
                dimensions[key]=value
            if 0xb0 not in dimensions or 0xba not in dimensions:
                unsupported()
            width,height=uint(dimensions[0xb0]),uint(dimensions[0xba])
            if not 1<=width<=16384 or not 1<=height<=16384:
                unsupported()
            if self.native and codec == 'hevc':
                self.hevc = (number, configuration, values.get(0x63a2, b''), dimensions.get(0x55b0, b''))
                self.native_tracks.append((count - 1, kind, values, dimensions))
            videos.append(dict(codec_type='video',codec_name=codec,width=width,height=height))
        if len(videos)!=1:
            unsupported()
        return videos + audio

    def encoding_diagnostic(self,kind_data,data):
        result=dict(complete=False,track_type=None,container_ids=[],encodings=[])
        try:
            kind=uint(kind_data) if kind_data is not None else None
            if kind is None or not 1<=kind<=254:return result
            result['track_type']=kind
            child_count=0
            orders=set()
            for ident,body in self.children(data,2):
                if ident in SKIP:continue
                child_count+=1
                if child_count>32 or len(result['encodings'])>=4:return result
                result['container_ids'].append(ident)
                if ident!=0x6240:return result
                fields={}
                row=dict(order=0,scope=1,type=0,algorithm=None,settings_bytes=0,encryption_present=False,
                    defaulted=['order','scope','type'],child_ids=[])
                result['encodings'].append(row)
                for key,value in self.children(body,3):
                    if key in SKIP:continue
                    child_count+=1
                    if child_count>32:return result
                    row['child_ids'].append(key)
                    if key in fields:return result
                    fields[key]=value
                    if key==0x5035:row['encryption_present']=True
                if set(fields)-{0x5031,0x5032,0x5033,0x5034,0x5035}:return result
                for key,name in ((0x5031,'order'),(0x5032,'scope'),(0x5033,'type')):
                    if key in fields:
                        row[name]=uint(fields[key]);row['defaulted'].remove(name)
                    if not 0<=row[name]<=255:return result
                if row['order'] in orders:return result
                orders.add(row['order'])
                if 0x5034 in fields:
                    row['algorithm']=0
                    row['defaulted'].append('algorithm')
                    compression={}
                    for key,value in self.children(fields[0x5034],4):
                        if key in SKIP:continue
                        child_count+=1
                        if child_count>32:return result
                        row['child_ids'].append(key)
                        if key in compression or key not in {0x4254,0x4255}:return result
                        compression[key]=value
                    if 0x4254 in compression:
                        row['algorithm']=uint(compression[0x4254]);row['defaulted'].remove('algorithm')
                    if not 0<=row['algorithm']<=255:return result
                    row['settings_bytes']=len(compression.get(0x4255,b''))
            result['complete']=bool(result['encodings'])
        except UnsupportedLayout:
            pass
        return result

    def chapters(self,data):
        editions=0
        visible = []
        hidden = False
        def atom(value,depth):
            self.atoms+=1
            if self.atoms>256: unsupported()
            seen={}
            for ident,body in self.children(value,depth):
                if ident in SKIP: continue
                if ident==0xb6:
                    atom(body,depth+1)
                    continue
                if ident==0x80:
                    # Display strings/languages cannot change the timeline.
                    for key,_ in self.children(body,depth+1):
                        if key not in SKIP|{0x85,0x437c,0x437d,0x437e}: unsupported()
                    continue
                if ident not in {0x73c4,0x5654,0x91,0x92,0x98,0x4598} or ident in seen:
                    unsupported()  # External segment IDs, processes, tracks, unknown semantics.
                seen[ident]=body
                if ident in {0x98,0x4598} and uint(body) not in (0,1): unsupported()
                if ident==0x73c4: uint(body)
            if 0x91 not in seen: unsupported()
            start=uint(seen[0x91])
            if 0x92 in seen and uint(seen[0x92])<start: unsupported()
            # ChapterTimeStart is in nanoseconds, independent of TimestampScale.
            if depth == 2 and not uint(seen.get(0x98, b'\x00')) and uint(seen.get(0x4598, b'\x01')):
                visible.append(start // 1_000_000)
        for ident,body in self.children(data):
            if ident in SKIP: continue
            if ident!=0x45b9: unsupported()
            editions+=1
            if editions>16: unsupported()
            seen=set()
            for key,value in self.children(body,1):
                if key in SKIP: continue
                if key==0xb6:
                    atom(value,2)
                    continue
                if key not in {0x45bc,0x45bd,0x45db,0x45dd} or key in seen: unsupported()
                seen.add(key)
                parsed=uint(value)
                if key==0x45dd and parsed!=0: unsupported()
                if key == 0x45bd and parsed:
                    hidden = True
                if key in {0x45bd,0x45db} and parsed not in (0,1): unsupported()
        if not editions: unsupported()
        if editions == 1 and not hidden and len(visible) == self.atoms:
            self.chapter_times = tuple(visible)

    def seeks(self,data):
        result=[]
        for ident,body in self.children(data):
            if ident in SKIP: continue
            if ident!=0x4dbb: unsupported()
            values={}
            for key,value in self.children(body,1):
                if key in SKIP: continue
                if key not in {0x53ab,0x53ac} or key in values: unsupported()
                values[key]=value
            if set(values)!={0x53ab,0x53ac}: unsupported()
            target,width,unknown=vint(values[0x53ab],0,4,True)
            if width!=len(values[0x53ab]) or unknown: unsupported()
            result.append((target,uint(values[0x53ac])))
            if len(result)>32: unsupported()
        return result

    def inspect(self):
        from bobbi_core.media_probe import _HeaderRanges

        ident,payload,end=self.header(0,self.budget.size)
        if ident!=EBML: unsupported()
        self.stage='ebml'
        self.ebml(self.body(payload,end,4096))
        self.stage='prefix'
        ident,segment,end=self.header(end,self.budget.size,segment=True)
        if ident!=SEGMENT: unsupported()
        offset,covered,advertised,attachments=segment,{},[],0
        metadata,seekheads={},[]
        sparse = False
        for _ in range(64):
            ident,payload,upper=self.header(offset,end)
            if ident in {INFO,TRACKS,CHAPTERS} and ident in covered:
                unsupported()
            covered.setdefault(ident,set()).add(offset)
            if ident==CLUSTER:
                self.first_cluster = (payload, upper)
                break
            if ident in {INFO,TRACKS,CHAPTERS}:
                metadata[ident]=(payload,upper)
                if ident == TRACKS:
                    sparse = upper - payload > TRACK_BYTES
            elif ident==ATTACHMENTS: attachments+=upper-payload
            elif ident==SEEKHEAD:
                seekheads.append((payload,upper))
            elif ident not in SKIP|{CUES,TAGS}: unsupported()
            if sparse and attachments >= self.minimum_attachments and not isinstance(self.budget, _HeaderRanges):
                # Once both sizes are confirmed, coalesce fields before the
                # attachment and the chapter/cluster headers after it. Neither
                # window crosses the attachment we just skipped.
                track_start, track_end = metadata[TRACKS]
                prior = any(at < track_start for at in covered.get(ATTACHMENTS, ()))
                regions = [(track_start if prior else segment, track_end)]
                if ident == ATTACHMENTS:
                    regions.append((upper, end))
                self.budget = _HeaderRanges(self.budget, regions=regions,
                                            prefetch_limit=self.initial_bytes + SCAN_BYTES)
            self.stage='prefix'
            offset=upper
            if offset>=end: unsupported()  # Need the actual first Cluster boundary.
        else: unsupported()
        # Ordinary large MKVs do not pay for complete Tracks/Chapters bodies.
        # First collect only bounded layout headers, and enter the richer
        # narrow grammar only after its large-attachment benefit is proved.
        if INFO not in metadata or TRACKS not in metadata or attachments<self.minimum_attachments:
            self.stage='required_headers'
            unsupported()
        track_start, track_end = metadata[TRACKS]
        self.stage='seekhead'
        for start,upper in seekheads:
            advertised.extend(self.seeks(self.body(start,upper,8192)))
            if len(advertised)>32:unsupported()
        self.stage='seek_coverage'
        for target,relative in advertised:
            self.last_element=target
            absolute=segment+relative
            if not segment<=absolute<end or target not in {INFO,TRACKS,CHAPTERS,ATTACHMENTS,CUES,TAGS,CLUSTER,SEEKHEAD}:
                unsupported()
            if target not in {CUES,TAGS} and absolute not in covered.get(target,set()):
                unsupported()
        self.stage='info'
        duration=self.info(self.body(*metadata[INFO],8192))
        self.stage='tracks'
        if sparse:
            streams = self.sparse_tracks(track_start, track_end)
        else:
            streams = self.tracks(self.body(track_start, track_end, TRACK_BYTES))
        if CHAPTERS in metadata:
            self.stage='chapters'
            self.chapters(self.body(*metadata[CHAPTERS],65536))
        self.budget.guard()
        return dict(duration=duration,streams=streams,method='matroska_container_header',
                    coverage='prefix_to_first_cluster',attachments_bytes=attachments,
                    chapters_checked=CHAPTERS in covered)


def inspect_headers(budget,minimum_attachments,native=False):
    headers=Headers(budget,minimum_attachments,native=native)
    try:
        return headers.inspect()
    except UnsupportedLayout as error:
        error.stage,error.element_id=headers.stage,headers.last_element
        raise


def refine_chapters(prefix, size, seconds, markers):
    """Refine a complete native timeline only when all timestamps agree.

    No seeking outside the supplied in-memory prefix. Only one flat edition
    starting at zero is eligible. Return an empty tuple on any uncertainty.
    """
    from .media_probe import ProbeError, RangeBudget

    def read(start, end):
        if end >= len(prefix):
            unsupported()
        yield prefix[start:end+1]

    try:
        headers = Headers(RangeBudget(size, read, lambda: False), 0)
        facts = headers.inspect()
    except (ProbeError, ValueError, OverflowError):
        return ()
    times = headers.chapter_times
    if (abs(facts['duration'] - seconds) > .05 or len(times) != len(markers) + 1
            or not times or times[0] != 0 or times[-1] >= seconds * 1000):
        return ()
    # Omega publishes whole-second chapter positions as percentage pairs.
    # Allow a few milliseconds for their floating-point round trip.
    for previous, stamp, shown in zip(times, times[1:], markers):
        if stamp <= previous or abs((stamp // 1000) * 1000 - shown) > 4:
            return ()
    return times[1:]
