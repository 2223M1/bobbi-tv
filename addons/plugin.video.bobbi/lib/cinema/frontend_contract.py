"""Pure presentation rules. Never rewrite a source or an episode identity."""
import math
import hashlib
import json
import re
import unicodedata
from datetime import datetime
from urllib.parse import unquote, urlsplit, urlunsplit


def text(value):
    return value.strip() if isinstance(value, str) else ''


def integer(value):
    if isinstance(value, bool) or value is None:
        return None
    value = str(value)
    return int(value) if value.isdecimal() and len(value) <= 9 else None


def chinese(value):
    value = text(value)
    return value if re.search(r'[\u3400-\u9fff]', value) and not re.search(r'[ぁ-ゖァ-ヺ]', value) else ''


def season_name(value):
    value = chinese(value)
    return '' if re.fullmatch(r'第\s*[\d一二三四五六七八九十百]+\s*[季期部]|特别篇|特別篇', value) else value


def clean_title(value):
    value = unquote(text(value))
    value = re.sub(r'\s*\((?:Torrent|Direct|Debrid|Stremio)\)\s*$', '', value, flags=re.I)
    value = re.sub(r'\s+S\d+E\d+\s*$', '', value, flags=re.I)
    return re.sub(r'\s*[·•]\s*第\s*\d+\s*季\s*$', '', value).strip()


def image_url(value, size):
    from bobbi_platform.artwork import image_url as tmdb_image_url
    return tmdb_image_url(text(value), size)


def history_identity(data, fallback=''):
    ids = data.get('ids') or {}
    identifier = integer(ids.get('tmdb_id') or data.get('tmdb_id'))
    tv = data.get('tv_data') or {}
    mode = data.get('mode') or data.get('media_type')
    if not identifier:
        return ('unidentified', fallback)
    if tv or mode in ('tv', 'show', 'episode', 'tvshow'):
        season, episode = integer(tv.get('season')), integer(tv.get('episode'))
        if season is None or episode is None:
            return ('unidentified', fallback)
        return ('tv', identifier, season, episode)
    if mode in ('movie', 'movies'):
        return ('movie', identifier)
    return ('unidentified', fallback)


def progress(data):
    try:
        value = float(data.get('progress', 0))
        return value if math.isfinite(value) else 0
    except (ValueError, TypeError):
        return 0


def parse_time(item):
    saved = item[1].get('_history_saved_at')
    if type(saved) in (int, float) and 0 < saved < 253402300800:
        try:
            return datetime.fromtimestamp(saved)
        except (OSError, ValueError, OverflowError):
            pass
    ts = item[1].get("timestamp")
    if ts:
        try:
            normalized = (
                unicodedata.normalize("NFKC", ts)
                .replace("a. m.", "AM")
                .replace("p. m.", "PM")
                .replace("a.m.", "AM")
                .replace("p.m.", "PM")
                .replace("a. m", "AM")
                .replace("p. m", "PM")
            )
            normalized = re.sub(r"\s+", " ", normalized).strip()
            day_replacements = {
                "lun": "Mon",
                "mar": "Tue",
                "mie": "Wed",
                "mié": "Wed",
                "jue": "Thu",
                "vie": "Fri",
                "sab": "Sat",
                "sáb": "Sat",
                "dom": "Sun",
            }
            month_replacements = {
                "ene": "Jan",
                "feb": "Feb",
                "mar": "Mar",
                "abr": "Apr",
                "may": "May",
                "jun": "Jun",
                "jul": "Jul",
                "ago": "Aug",
                "sep": "Sep",
                "oct": "Oct",
                "nov": "Nov",
                "dic": "Dec",
            }

            if "," in normalized:
                weekday_part, remainder = normalized.split(",", 1)
                weekday_key = weekday_part.strip().lower()
                normalized = (
                    f"{day_replacements.get(weekday_key, weekday_part.strip())},{remainder}"
                )

            normalized = re.sub(
                r"(?<=,\s\d{2}\s)([A-Za-zÁÉÍÓÚáéíóú]{3})(?=\s\d{4})",
                lambda match: month_replacements.get(match.group(1).lower(), match.group(1)),
                normalized,
            )

            # Our legacy writer uses a 12-hour English timestamp. Kodi's
            # embedded locale/_strptime may be unavailable; email's RFC parser
            # silently ignores AM/PM. Parse this known format without locale.
            legacy = re.fullmatch(r"[A-Za-z]+, (\d{1,2}) ([A-Za-z]{3}) (\d{4}) (\d{1,2}):(\d{2}) (AM|PM)", normalized, re.I)
            if legacy:
                day, month, year, hour, minute, period = legacy.groups()
                hour = int(hour)
                if not 1 <= hour <= 12:
                    return datetime.min
                month = ('jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec').index(month.lower()) + 1
                return datetime(int(year), month, int(day), hour % 12 + (12 if period.upper() == 'PM' else 0), int(minute))
            if re.search(r"\b(?:AM|PM)\b", normalized, re.I):
                return datetime.min  # Never let RFC fallback drop a meridiem.
            try:
                return datetime.strptime(normalized, "%a, %d %b %Y %I:%M %p")
            except Exception:
                from email.utils import parsedate_to_datetime
                parsed = parsedate_to_datetime(normalized)
                if parsed:
                    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
        except (TypeError, ValueError, OverflowError, IndexError, AttributeError):
            return datetime.min
    return datetime.min


def _history_account(data):
    return history_digest(data['_account']) + ':' if '_account' in data else ''


def history_owner_prefix(data):
    """Storage keys may separate exact BT files. Old keys have only the owner."""
    owner = _history_account(data)
    file = data.get('_bt_history_key')
    if owner and isinstance(file, str) and re.fullmatch('[0-9a-f]{64}', file):
        return owner + file + ':'
    return owner


def history_rows(items, time_key):
    """Deduplicate BEFORE progress filtering, so completed sources stay completed."""
    groups = {}
    for key, data in sorted(reversed(list(items)), key=time_key, reverse=True):
        try:
            identity = (history_identity(data, key), _history_account(data))
        except (ValueError, TypeError):
            continue
        if identity not in groups:
            groups[identity] = [key, data, []]
        groups[identity][2].append(key)
    # New exact-player rows carry an explicit terminal-derived completion bit.
    # A network error at 97% must retain its true resume point. Old records keep
    # their historical threshold; no database-wide rewrite or fake percentage.
    return [row for row in groups.values()
            if ((progress(row[1]) > 0 and not row[1]['completed'])
                if type(row[1].get('completed')) is bool else 5 < progress(row[1]) < 90)]


def history_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def history_torrent_identity(data):
    """The public file fields and the selected torrent tuple must agree."""
    from bobbi_core.playback_request import torrent_file_identity
    from bobbi_core.torrent_subtitles import checked_context
    try:
        metadata = data['_torrent']
        # Build from the aliases so the same strict integer, hash and path
        # checks apply to both representations (True must not equal file 1).
        identity = torrent_file_identity(data['info_hash'], data['file_id'], data['torrent_path'],
                                         data.get('torrent_file_bytes', metadata['file']['length']))
        checked_context(metadata, identity)
    except (KeyError, TypeError, ValueError):
        return None
    return identity


def local_stream_path(data):
    """Project a verified local TorrServer URL to Kodi's queryless file key.

    This key is not a playback credential. Callers must independently check
    the full file tuple and the current playback request or history owner.
    """
    from ipaddress import ip_address
    from urllib.parse import quote, urlsplit
    try:
        url = data['url']
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.port or '@' in parsed.netloc
                or not (parsed.hostname == 'localhost' or ip_address(parsed.hostname).is_loopback)):
            return None
        base = f'{parsed.scheme}://{parsed.netloc}/stream/{quote(data["torrent_path"])}'
        if url == f'{base}?link={data["info_hash"]}&index={data["file_id"]}&play':
            return base
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return None


RAIL_STATES = frozenset(('loading', 'ready', 'empty', 'stale', 'error', 'auth_required'))


def rail_properties(state, *, revision='', scope='public', reason=''):
    """Provider-owned presentation receipt, attached to this result, never global.

    A zero item count is not evidence of a successful empty query. Callers must
    explicitly classify their result. This receipt never authorizes playback.
    """
    if state not in RAIL_STATES:
        raise ValueError('RAIL_STATE_INVALID')
    if reason and not re.fullmatch('[A-Z_]{1,64}', reason):
        raise ValueError('RAIL_REASON_INVALID')
    return {'Bobbi.Rail.State': state, 'Bobbi.Rail.Revision': str(revision),
            'Bobbi.Rail.Scope': scope, 'Bobbi.Rail.Reason': reason}


def apply_rail_state(items, state, **kwargs):
    properties = rail_properties(state, **kwargs)
    for _, item, _ in items:
        for key, value in properties.items():
            item.setProperty(key, value)
    return items


def personal_file_projection(record, labels):
    """Display only. A ready-looking row never proves remote availability."""
    ref = record['file_ref']
    duration, position = record['duration'], record['position']
    return dict(title=ref['name'], source=labels.get(ref['provider'], ref['provider']),
        percent=min(100, round(100 * position / duration)) if duration else None,
        state='verification_required', kind='原文件',
        detail='播放前会核对上次观看的账号和文件')


def translations(details, kind):
    field = 'title' if kind == 'movie' else 'name'
    result = {'zh': '', 'en': ''}
    for row in (details.get('translations') or {}).get('translations', []):
        locale = (row.get('iso_639_1'), row.get('iso_3166_1'))
        value = clean_title((row.get('data') or {}).get(field))
        if locale == ('zh', 'CN'):
            result['zh'] = chinese(value)
        elif locale == ('en', 'US'):
            result['en'] = value
    original = text(details.get('original_title') or details.get('original_name'))
    language = details.get('original_language')
    if not result['zh'] and language in ('zh', 'cn'):
        result['zh'] = chinese(original)
    if not result['en'] and language == 'en':
        result['en'] = original
    return result
