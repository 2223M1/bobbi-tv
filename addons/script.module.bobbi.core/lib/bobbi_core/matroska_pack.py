"""Optional same-pack facts from the native probe's already-read Tracks body.

Only the progressive HEVC / FLAC subset whose codec headers independently
agree with Matroska is eligible. Unknown fields or extra programs withhold
the profile without changing ordinary qualification. No file or network IO.
"""
from hashlib import sha256

from .matroska_qualification import floating, uint
from .release_media_profile import media_profile


def _require(condition):
    if not condition:
        raise ValueError('Unsupported pack metadata')


class _Bits:
    """Bounded HEVC bit reader for a single short sequence parameter set."""
    def __init__(self, data):
        self.value, self.remaining = int.from_bytes(data, 'big'), len(data) * 8

    def take(self, count):
        _require(count <= self.remaining)
        self.remaining -= count
        return (self.value >> self.remaining) & ((1 << count) - 1)

    def ue(self):
        zeros = 0
        while not self.take(1):
            zeros += 1
            _require(zeros <= 16)
        return (1 << zeros) - 1 + self.take(zeros)


def _rbsp(nal):
    # Remove only legal emulation-prevention bytes after the NAL header.
    result = bytearray()
    zeros = 0
    for index in range(2, len(nal)):
        byte = nal[index]
        if zeros == 2:
            _require(byte >= 3)
            if byte == 3:
                _require(index + 1 < len(nal) and nal[index + 1] <= 3)
                zeros = 0
                continue
        result.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(result)


def _sequence(private):
    # One VPS/SPS/PPS. The only optional SEI accepted is a standalone
    # unregistered user-data message (e.g. encoder version), never HDR facts.
    _require(23 <= len(private) <= 16384 and private[0] == 1 and private[21] & 3 == 3)
    _require(private[22] in (3, 4))
    units = {}
    at = 23
    for _ in range(private[22]):
        _require(at + 5 <= len(private) and private[at + 1:at + 3] == b'\0\1')
        kind = private[at] & 0x3f
        _require(kind in (32, 33, 34, 39) and kind not in units)
        length = int.from_bytes(private[at + 3:at + 5], 'big')
        at += 5
        nal = private[at:at + length]
        _require(length == len(nal) and length >= 3 and nal[:2] == bytes((kind << 1, 1)))
        units[kind] = nal
        at += length
    _require(at == len(private) and {32, 33, 34} <= units.keys())
    if 39 in units:
        sei = _rbsp(units[39])
        _require(len(sei) >= 19 and sei[0] == 5 and sei[-1] == 0x80)
        pos = 1
        while pos < len(sei) - 1 and sei[pos] == 255:
            pos += 1
        _require(pos < len(sei) - 1)
        size = (pos - 1) * 255 + sei[pos]
        _require(size >= 16 and pos + 2 + size == len(sei))
    _require(all(len(units[kind]) <= 512 for kind in (32, 33, 34)))
    vps, pps = _rbsp(units[32]), _rbsp(units[34])
    _require(len(vps) > 16 and vps[:4] == b'\x0c\x01\xff\xff' and vps[4:16] == private[1:13])
    _require(len(pps) >= 4)
    sps = _rbsp(units[33])
    # Single temporal layer, progressive source. Compare the entire
    # profile/tier/level record before interpreting the SPS syntax.
    _require(len(sps) > 13 and sps[0] == 1 and sps[1:13] == private[1:13]
             and sps[1] & 31 in (1, 2) and sps[6] & 0xc0 == 0x80)
    seq, pic = _Bits(sps[13:]), _Bits(pps)
    _require(pic.ue() <= 63 and seq.ue() == pic.ue() <= 15)
    return seq


def _video(track, fields):
    _require(track[0x86] == b'V_MPEGH/ISO/HEVC' and 0x41e4 not in track)
    _require(set(fields) <= {0xb0, 0xba, 0x54b0, 0x54ba, 0x9a, 0x55b0} and
             (0x9a not in fields or uint(fields[0x9a]) == 2))
    # Permit only the short, single Range=1 (limited) Colour declaration.
    _require(0x55b0 not in fields or fields[0x55b0] == b'\x55\xb9\x81\x01')
    private = track[0x63a2]
    bits = _sequence(private)
    _require(bits.ue() == 1 and private[16] & 3 == 1)  # 4:2:0
    width, height = bits.ue(), bits.ue()
    if bits.take(1):
        width -= 2 * (bits.ue() + bits.ue())
        height -= 2 * (bits.ue() + bits.ue())
    _require(width == uint(fields[0xb0]) == uint(fields.get(0x54b0, fields[0xb0]))
             and height == uint(fields[0xba]) == uint(fields.get(0x54ba, fields[0xba])))
    depth = bits.ue()
    _require(depth in (0, 2) and depth == bits.ue() == (private[17] & 7) == (private[18] & 7))
    _require(not depth or private[1] & 31 == 2)
    _require(bits.ue() <= 12)  # log2_max_pic_order_cnt_lsb_minus4
    bits.take(1)  # One layer regardless of sub_layer_ordering_info_present_flag.
    for _ in range(9):  # Three ordering fields, six coding / transform hierarchy fields.
        _require(bits.ue() <= 65535)
    _require(not bits.take(1))  # No scaling lists.
    bits.take(2)  # AMP and SAO.
    _require(not bits.take(1) and not bits.ue() and not bits.take(1))  # No PCM or reference sets.
    bits.take(2)  # Temporal MVP and intra smoothing.
    _require(bits.take(1))  # Explicit VUI timing is mandatory.
    if bits.take(1):
        _require(bits.take(8) == 1)  # Square pixels.
    _require(not bits.take(1))  # No overscan signalling.
    primaries = transfer = 'not_reported'
    if bits.take(1):
        bits.take(3)  # video_format
        _require(not bits.take(1))  # No full-range override.
        if bits.take(1):
            colours = {1: 'bt709', 2: 'not_reported'}
            primaries, transfer = colours[bits.take(8)], colours[bits.take(8)]
            _require(bits.take(8) in (1, 2))
    # No chroma location override, neutral chroma, fields or display window.
    _require(bits.take(5) == 0 and bits.take(1))
    tick, scale = bits.take(32), bits.take(32)
    _require(tick and scale and abs(uint(track[0x23e383]) * scale - tick * 10**9) <= scale)
    # No POC multiplier, HRD, bitstream restriction or SPS extension.
    _require(not bits.take(4) and bits.take(1) and bits.remaining < 8 and not bits.take(bits.remaining))
    return dict(codec_type='video', codec_name='hevc', width=width, height=height,
                pix_fmt='yuv420p10le' if depth else 'yuv420p', color_primaries=primaries,
                color_transfer=transfer, avg_frame_rate=f'{scale}/{tick}')


def _audio(track, fields):
    _require(set(fields) <= {0xb5, 0x9f, 0x6264})
    channels, rate = uint(fields[0x9f]), floating(fields[0xb5])
    _require(channels in (1, 2) and rate.is_integer() and 8000 <= rate <= 768000)
    language = track[0x22b59c].decode('ascii')
    _require(len(language) == 3 and language.isalpha() and language.islower()
             and language not in ('und', 'mul', 'mis', 'zxx'))
    if 0x22b59d in track:
        codes = {'jpn': 'ja', 'eng': 'en', 'chi': 'zh', 'zho': 'zh', 'kor': 'ko',
                 'fra': 'fr', 'deu': 'de', 'spa': 'es', 'ita': 'it'}
        _require(track[0x22b59d].decode('ascii') == codes[language])
    title = track.get(0x536e, b'').decode('utf-8').strip()
    default = uint(track.get(0x88, b'\1'))  # Matroska FlagDefault defaults to true.
    comment = uint(track.get(0x55af, b'\0'))
    _require(default in (0, 1) and comment in (0, 1) and len(title) <= 128)
    private = track[0x63a2]
    if default:
        _require(track[0x86] == b'A_FLAC' and title.casefold() in ('', 'main audio', 'main'))
        # FLAC STREAMINFO contains 20-bit sample rate, channels-1 and bits-1.
        _require(len(private) >= 42 and private[:4] == b'fLaC' and private[4] in (0, 128)
                 and private[5:8] == b'\0\0\x22')
        # STREAMINFO alone, or followed by one complete final comment block.
        if private[4] == 128:
            _require(len(private) == 42)
        else:
            _require(len(private) >= 54 and private[42] == 0x84
                     and int.from_bytes(private[43:46], 'big') == len(private) - 46)
        _require(16 <= int.from_bytes(private[8:10], 'big') <= int.from_bytes(private[10:12], 'big'))
        info = int.from_bytes(private[18:22], 'big')
        depth = ((info >> 4) & 31) + 1
        _require(rate == info >> 12 and channels == ((info >> 9) & 7) + 1
                 and depth == uint(fields[0x6264]) and depth in (16, 24))
    else:
        # Only an AAC-LC secondary track with an explicit commentary label
        # or flag is eligible. The shared media policy checks that label.
        _require(track[0x86] == b'A_AAC' and len(private) >= 2 and private[2:] in (b'', b'\x56\xe5\0'))
        config = int.from_bytes(private[:2], 'big')
        rates = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000)
        index = (config >> 7) & 15
        _require(config >> 11 == 2 and not config & 7 and index < len(rates) and rates[index] == rate
                 and (config >> 3) & 15 == channels)
        depth = 0
    return dict(codec_type='audio', codec_name='flac' if default else 'aac',
                sample_rate=int(rate), channels=channels, channel_layout='stereo' if channels == 2 else 'mono',
                bits_per_raw_sample=depth, tags=dict(language=language, title=title),
                disposition=dict(default=default, comment=comment))


def pack_profile(headers):
    """Return only the existing schema-1 projection. Never expose raw track labels."""
    streams = []
    try:
        for index, kind, track, fields in headers.native_tracks:
            _require(fields is not None and 0x234e7a not in track and uint(track.get(0xb9, b'\1')) == 1)
            _require(not any(uint(track[key]) for key in (0x55ab, 0x55ac, 0x55ad) if key in track))
            stream = _video(track, fields) if kind == 1 else _audio(track, fields)
            streams.append(dict(stream, index=index, private_sha256=sha256(track[0x63a2]).hexdigest()))
        return media_profile(streams)
    except (ValueError, KeyError, IndexError):
        return None
