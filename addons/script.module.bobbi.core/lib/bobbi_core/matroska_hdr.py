"""Presentation only. Never seek for a packet, decode pictures or infer a live RPU."""
from typing import NamedTuple

from .matroska_qualification import Headers, SKIP, uint, vint, unsupported


class StaticHDR(NamedTuple):
    profile: str = ''
    light: tuple = ()


def _configuration(record):
    # Dolby configuration v1, HEVC base layer and RPU declared. The five-bit
    # low portion of dv_level shares the flags byte. It is not the BL ID.
    if not record or record[:2] != b'\x01\x00':
        return ''
    profile, compatibility = record[2] >> 1, record[4] >> 4
    level = (record[2] & 1) << 5 | record[3] >> 3
    if (profile, compatibility) not in {(5, 0), (7, 6), (8, 1), (8, 2), (8, 4)} or not 1 <= level <= 13:
        return ''
    if record[3] & 7 != (7 if profile == 7 else 5):
        return ''
    name = f'8.{compatibility}' if profile == 8 else str(profile)
    return f'Profile {name}  ·  Level {level}'


def _light(cll, fall):
    if not 0 < fall <= cll <= 10000:
        unsupported()
    return cll, fall


def _colour(headers, data):
    fields = {}
    for key, value in headers.children(data, 3):
        if key in (0x55bc, 0x55bd):
            if key in fields:
                unsupported()
            fields[key] = uint(value)
    if fields:
        return _light(fields.get(0x55bc, 0), fields.get(0x55bd, 0))
    return ()


def _prefix_sei(block, declared):
    # Deliberately accept only a complete, standalone HEVC prefix SEI for
    # content_light_level_info (type 144, 4 bytes). Never search VCL bytes.
    offset = 0
    for _ in range(12):
        if offset + 6 > len(block):
            return ()
        length = int.from_bytes(block[offset:offset + 4], 'big')
        offset += 4
        end = offset + length
        if length < 3 or end > min(declared, len(block)):
            return ()
        nal = block[offset:end]
        if nal.startswith(b'\x4e\x01\x90\x04') and length == 9 and nal[-1] == 0x80:
            return _light(int.from_bytes(nal[4:6], 'big'), int.from_bytes(nal[6:8], 'big'))
        if nal[:2] not in (b'\x40\x01', b'\x42\x01', b'\x44\x01', b'\x46\x01', b'\x4e\x01'):
            return ()
        offset = end
    return ()


def _cluster_light(headers, windows, track, private):
    if len(private) < 23 or private[0] != 1 or private[21] & 3 != 3:
        return ()
    start, end = headers.first_cluster
    for base, data in windows:
        if base <= start < base + len(data):
            part = data[start - base:min(end, start + 4096) - base]
            break
    else:
        return ()
    offset = 0
    for _ in range(24):
        key, width, _ = vint(part, offset, 4, True)
        size, extra, unknown = vint(part, offset + width, 8)
        offset += width + extra
        if unknown or start + offset + size > end:
            return ()
        if key == 0xa3:  # SimpleBlock, with track number, timestamp and flags
            block = part[offset:offset + size]
            number, length, _ = vint(block, 0, 8)
            if number == track:
                if len(block) < length + 3 or block[length + 2] & 0xf6 != 0x80:
                    return ()
                return _prefix_sei(block[length + 3:], size - length - 3)
        elif key not in SKIP and key not in (0xe7, 0xa7, 0xab):
            return ()
        offset += size
    return ()


def static_hdr(headers, windows):
    """Project facts only after the parser accepted a single video track."""
    if not headers.hevc:
        return StaticHDR()
    number, record, private, colour = headers.hevc
    profile = _configuration(record)
    try:
        # Reuse cached ranges only. A truncated block may still contain a
        # complete prefix message. Missing bytes never trigger another read.
        light = _colour(headers, colour)
        if not light:
            light = _cluster_light(headers, windows, number, private)
    except ValueError:
        light = ()
    return StaticHDR(profile, light)


class _VideoHeaders(Headers):
    """For already qualified playback, ignore unrelated audio and chapter bodies."""
    def audio_track(self, values):
        return None

    def chapters(self, data):
        pass


def from_prefix(prefix, size):
    """The in-memory equivalent for an older receipt with no cached facts."""
    from .media_probe import RangeBudget, ProbeError

    def read(start, end):
        if end >= len(prefix):
            unsupported()
        yield prefix[start:end + 1]

    try:
        headers = _VideoHeaders(RangeBudget(size, read, lambda: False), 0, native=True)
        headers.inspect()
        return static_hdr(headers, [(0, prefix)])
    except (ValueError, ProbeError, OverflowError):
        return StaticHDR()
