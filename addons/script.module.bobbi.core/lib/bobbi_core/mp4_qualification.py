"""Ordinary, self-contained MP4/M4V movie headers for cloud qualification.

Walk declared box boundaries, including a tail moov after a 64-bit mdat.
Check the timed video and its first sample reference without walking large
sample tables or claiming decoder, HDR, subtitle or release-profile facts.
"""
from struct import unpack

from bobbi_core.media_probe import ProbeError

_VIDEO = {b'avc1': 'h264', b'avc3': 'h264', b'dva1': 'h264', b'dvav': 'h264',
          b'hev1': 'hevc', b'hvc1': 'hevc', b'dvhe': 'hevc', b'dvh1': 'hevc',
          b'av01': 'av1', b'vp09': 'vp9', b'mp4v': 'mpeg4'}
_AUDIO = {b'mp4a', b'ac-3', b'ec-3', b'ac-4', b'Opus', b'fLaC', b'alac', b'dtsc', b'dtsh'}
_BRANDS = {b'isom', b'mp41', b'mp42', b'M4V ', b'M4VH', b'M4VP', b'avc1', b'hvc1',
           b'iso2', b'iso3', b'iso4', b'iso5', b'iso6', b'iso7', b'iso8', b'iso9'}


def _require(ok):
    if not ok:
        raise ProbeError('MP4_HEADER_UNSUPPORTED')


class _Box:
    def __init__(self, ranges, start, end):
        self.ranges, self.start, self.size = ranges, start, end - start

    def read(self, length, offset=0):
        _require(0 < length <= 4096 and 0 <= offset <= self.size - length)
        start = self.start + offset
        return b''.join(self.ranges.chunks(start, start + length - 1))

    def children(self, offset=0):
        result = {}
        for _ in range(256):
            if offset == self.size:
                return result
            size, kind = unpack('>I4s', self.read(8, offset))
            header = 8
            if size == 1:
                size = int.from_bytes(self.read(8, offset + 8), 'big')
                header = 16
            elif size == 0 and kind == b'mdat':
                size = self.size - offset
            _require(header <= size <= self.size - offset)
            child = _Box(self.ranges, self.start + offset + header, self.start + offset + size)
            result.setdefault(kind, []).append(child)
            offset += size
        raise ProbeError('MP4_BOX_LIMIT')


def _one(boxes, kind):
    _require(len(boxes.get(kind, ())) == 1)
    return boxes[kind][0]


def _clock(box, size):
    version = box.read(4)
    _require(version in (b'\0\0\0\0', b'\1\0\0\0'))
    wide = version[0] == 1
    _require(box.size == size + (12 if wide else 0))
    scale, ticks = (unpack('>IQ', box.read(12, 20)) if wide else unpack('>II', box.read(8, 12)))
    _require(scale and 0 < ticks < (1 << (64 if wide else 32)) - 1)
    return scale, ticks


def _sample(stbl, data, ticks):
    # A sample must have an actual byte location in this file, independent
    # of the duration claimed by the movie or an edit list.
    sizes = _one(stbl, b'stsz')
    flags, common, count = unpack('>III', sizes.read(12))
    _require(not flags and count >= 2 and sizes.size == 12 + (0 if common else 4 * count))
    first = common or int.from_bytes(sizes.read(4, 12), 'big')
    table = _one(stbl, b'stsc')
    flags, entries, chunk, samples, description = unpack('>IIIII', table.read(20))
    _require(not flags and table.size == 8 + 12 * entries and chunk == description == 1
             and 0 < samples <= count)
    _require((b'co64' in stbl) != (b'stco' in stbl))
    width, offsets = (8, _one(stbl, b'co64')) if b'co64' in stbl else (4, _one(stbl, b'stco'))
    flags, chunks = unpack('>II', offsets.read(8))
    _require(not flags and 0 < chunks <= count and offsets.size == 8 + chunks * width)
    start = int.from_bytes(offsets.read(width, 8), 'big')
    minimum = common * samples if common else first
    _require(first and any(box.start <= start and start + minimum <= box.start + box.size for box in data))
    _require(count * (common or 1) <= sum(box.size for box in data))
    timing = _one(stbl, b'stts')
    flags, entries, samples, delta = unpack('>IIII', timing.read(16))
    _require(not flags and timing.size == 8 + entries * 8 and 0 < samples <= count and delta)
    if entries == 1:
        _require(samples == count and samples * delta == ticks)


def _edits(boxes, span, ticks):
    # Ordinary encoders use one edit for decode delay, sometimes after an
    # empty edit. Do not infer duration across splices, repeats or rate changes.
    if b'edts' not in boxes:
        return
    edits = _one(_one(boxes, b'edts').children(), b'elst')
    version, count = unpack('>II', edits.read(8))
    _require(version in (0, 1 << 24) and count in (1, 2))
    width = 20 if version else 12
    _require(edits.size == 8 + count * width)
    total = 0
    for index in range(count):
        length, start, rate = unpack('>QqI' if version else '>IiI', edits.read(width, 8 + width * index))
        _require(length and rate == 65536 and (start == -1 if index < count - 1 else 0 <= start < ticks))
        total += length
    _require(total == span)


def _track(track, data, scale, duration):
    boxes = track.children()
    mdia = _one(boxes, b'mdia').children()
    handler = _one(mdia, b'hdlr').read(12)
    kind = handler[8:]
    if kind not in (b'vide', b'soun'):
        return None
    _require(handler[:4] == bytes(4))
    tkhd = _one(boxes, b'tkhd')
    version = tkhd.read(4)
    _require(version[0] in (0, 1) and tkhd.size == (96 if version[0] else 84))
    if not version[3] & 1:
        _require(kind != b'vide')
        return None
    media_scale, ticks = _clock(_one(mdia, b'mdhd'), 24)
    if kind == b'vide':
        span = int.from_bytes(tkhd.read(8, 28) if version[0] else tkhd.read(4, 20), 'big')
        _require(0 < span and abs(span / scale - duration) <= 2
                 and abs(ticks / media_scale - duration) <= 2)
        _edits(boxes, span, ticks)
    minf = _one(mdia, b'minf').children()
    dref = _one(_one(minf, b'dinf').children(), b'dref')
    _require(dref.read(8) == bytes(7) + b'\1')
    references = dref.children(8)
    _require(len(references) == 1)
    url = _one(references, b'url ')
    _require(url.size == 4 and url.read(4) == b'\0\0\0\1')
    stbl = _one(minf, b'stbl').children()
    stsd = _one(stbl, b'stsd')
    _require(stsd.read(8) == bytes(7) + b'\1')
    descriptions = stsd.children(8)
    _require(len(descriptions) == 1)
    name = next(iter(descriptions))
    entry = _one(descriptions, name)
    _require(entry.read(2, 6) == b'\0\1')
    _sample(stbl, data, ticks)
    if kind == b'soun':
        if name in _AUDIO and entry.size >= 28 and int.from_bytes(entry.read(2, 16), 'big') > 0:
            return dict(codec_type='audio')
        return None
    _require(name in _VIDEO and entry.size >= 78)
    width, height = unpack('>HH', entry.read(4, 24))
    _require(0 < width <= 16384 and 0 < height <= 16384)
    return dict(codec_type='video', codec_name=_VIDEO[name], width=width, height=height)


def inspect_movie(ranges):
    boxes = _Box(ranges, 0, ranges.size).children()
    _require(next(iter(boxes), None) == b'ftyp' and b'moof' not in boxes)
    ftyp = _one(boxes, b'ftyp')
    _require(8 <= ftyp.size <= 4096 and ftyp.size % 4 == 0)
    brands = ftyp.read(ftyp.size)
    _require(any(brands[n:n + 4] in _BRANDS for n in range(0, len(brands), 4) if n != 4))
    data = boxes.get(b'mdat')
    _require(data and all(box.size for box in data))
    movie = _one(boxes, b'moov').children()
    _require(b'mvex' not in movie and 1 <= len(movie.get(b'trak', ())) <= 128)
    scale, ticks = _clock(_one(movie, b'mvhd'), 100)
    duration = ticks / scale
    _require(0 < duration <= 7 * 86400)
    streams = [_track(track, data, scale, duration) for track in movie[b'trak']]
    streams = [stream for stream in streams if stream]
    _require(sum(stream['codec_type'] == 'video' for stream in streams) == 1)
    return dict(duration=duration, streams=streams, method='mp4_container_header', coverage='moov_and_mdat')
