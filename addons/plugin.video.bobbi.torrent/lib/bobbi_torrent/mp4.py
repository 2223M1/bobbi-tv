"""Bounded ISO BMFF movie timing from already verified opening ranges."""
from struct import error as StructError, unpack_from


def _box(data, at, limit):
    size, kind = unpack_from('>I4s', data, at)
    header = 8
    if size == 1:
        size, = unpack_from('>Q', data, at + 8)
        header = 16
    # Do not infer another box after an open-ended or overflowing size.
    if size < header or size > limit - at:
        raise ValueError
    return kind, at + header, at + size


def _movie(data, at, limit):
    seconds = None
    for _ in range(64):
        if at == limit or (at >= len(data) and limit - at >= 8):
            return seconds
        kind, start, at = _box(data, at, limit)
        if kind != b'mvhd':
            continue
        # The fixed-size FullBox must be complete, including its trailing
        # fields. A large sibling track table need not fit in our sample.
        if seconds is not None or at > len(data):
            return None
        version, = unpack_from('>I', data, start)
        if version == 0 and at - start == 100:
            scale, duration = unpack_from('>II', data, start + 12)
            unknown = 0xffffffff
        elif version == 0x01000000 and at - start == 112:
            scale, duration = unpack_from('>IQ', data, start + 20)
            unknown = 0xffffffffffffffff
        else:
            return None
        if not scale or duration == unknown or not scale <= duration <= 7 * 86400 * scale:
            return None
        seconds = duration / scale
    return None


def movie_header(data, length, offset=0):
    """Return (seconds, next top-level offset) without searching payloads.

    The initial sample starts at file byte zero. Only its computed next
    offset may be used to continue in an already scheduled tail read.
    """
    if (type(length) is not int or type(offset) is not int
            or not 0 <= offset < length <= 2**63 - 1 or len(data) > length - offset):
        return None, None
    limit, at = length - offset, 0
    try:
        for _ in range(64):
            if at >= len(data):
                if at and limit - at >= 8:
                    return None, offset + at
                break
            kind, start, end = _box(data, at, limit)
            if not offset and not at:
                if (kind != b'ftyp' or end > len(data) or end - start < 8
                        or (end - start) % 4):
                    break
            elif kind == b'moov':
                return _movie(data, start, end), None
            elif kind == b'ftyp':
                break
            at = end
    except (ValueError, StructError):
        pass
    return None, None
