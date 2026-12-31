"""Read-only projection of existing continuation results, never a play permit."""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .file_evidence import PLAY_ONCE_EVIDENCE

STATES = {
    'unavailable',
    'preparing',
    'ready',
    'needs_selection',
    'complete',
    'error',
    'offline',
    'auth_required',
}
REASONS = {
    'IDENTITY_UNAVAILABLE',
    'NOT_PREPARED',
    'FINAL_CHECK_REQUIRED',
    'SAME_RELEASE_PREPARED',
    'MANUAL_SOURCE_REQUIRED',
    'PREPARATION_FAILED',
    'SEQUENCE_COMPLETE',
    'SOURCE_OFFLINE',
    'AUTH_REQUIRED',
    'ACCESS_DENIED',
    'SCAN_LIMIT_REACHED',
}
FIELDS = {'schema', 'state', 'reason_code', 'current_media_ref', 'next_media_ref', 'release_family_ref'}
OUTCOMES = frozenset({
    'candidate',
    'confirmed_end',
    'needs_selection',
    'auth',
    'offline',
    'error',
    'cancelled',
})


@dataclass(frozen=True)
class NextPrompt:
    """Media-time presentation preferences. Nothing here fires a handoff."""

    enabled: bool = True
    seconds: int = 50
    percentage: int = 0
    countdown: int = 10
    threshold: int = 8

    @classmethod
    def read(cls, setting):
        def number(key, default, low, high):
            value = setting(key, default)
            if type(value) in (str, int) and re.fullmatch('[0-9]{1,3}', str(value)):
                value = int(value)
                if low <= value <= high:
                    return value
            return default

        return cls(
            enabled=setting('playnext_dialog_enabled', cls.enabled) is True,
            seconds=number('playnext_time', cls.seconds, 5, 180),
            percentage=(number('playnext_percentage', 95, 75, 99)
                        if setting('playnext_use_percentage', False) is True else 0),
            countdown=number('playnext_auto_timeout', cls.countdown, 5, 30),
            threshold=number('playnext_threshold', cls.threshold, 0, 10),
        )

    def lead(self, duration):
        if not self.enabled:
            return 0
        return duration * (100 - self.percentage) / 100 if self.percentage else self.seconds

    def card(self, position, duration, first_seen=None):
        lead, remaining = self.lead(duration), duration - position
        if not 0 < remaining <= lead:
            return ''
        if remaining <= self.countdown:
            return 'countdown'
        # A percentage trigger may be many minutes before the end.
        start = duration - lead if first_seen is None else first_seen
        return 'notice' if 0 <= position - start < self.countdown else ''


@dataclass(frozen=True)
class NextResolution:
    """Structured next-episode resolver outcome shared by summary prefetch and EOF admission."""

    outcome: str
    candidate: dict | None = None
    selection: dict | None = None
    detail: str = ''

    def __post_init__(self):
        if (self.outcome not in OUTCOMES
                or self.outcome == 'candidate' and not isinstance(self.candidate, dict)
                or self.outcome != 'candidate' and self.candidate is not None):
            raise ValueError('NEXT_RESOLUTION_INVALID')


def media(data):
    if type(data) is not dict or data.get('mode') not in ('tv', 'anime', 'episode'):
        return None
    # Playback accepts some legacy metadata shapes. This optional projection
    # only describes an already structured identity; unknown shapes stay quiet.
    tv_data = data.get('tv_data')
    if type(tv_data) is not dict:
        return None
    folder = data.get('_folder_series')
    if isinstance(folder, str) and re.fullmatch('[a-f0-9]{16}', folder):
        season, episode = tv_data.get('season'), tv_data.get('episode')
        if type(season) is int and type(episode) is int and 0 <= season <= 999 and 1 <= episode <= 99999:
            return f'folder:series:{folder}:s{season}:e{episode}'
    emby_ref = data.get('_emby_season_ref')
    if type(emby_ref) is str and re.fullmatch(r'[0-9a-f]{16}', emby_ref):
        try:
            values = [tv_data.get('season'), tv_data.get('episode')]
            if any(type(value) not in (str, int) or not str(value).isdecimal() for value in values):
                return None
            season, episode = map(int, values)
            if not (0 <= season <= 999 and 0 < episode <= 99999):
                return None
            reference = 'emby:season:%s:s%d:e%d' % (emby_ref, season, episode)
            spec = data.get('_owned_next')
            part = spec.get('part_number') if isinstance(spec, dict) else None
            if type(part) is int and 1 <= part <= 256:
                return reference + ':p%d' % part
            return reference
        except (ValueError, TypeError):
            return None
    ids = data.get('ids')
    if type(ids) is not dict:
        return None
    try:
        values = [ids.get('tmdb_id'), tv_data.get('season'), tv_data.get('episode')]
        if any(type(value) not in (str, int) or not str(value).isdecimal() for value in values):
            return None
        tmdb, season, episode = map(int, values)
        if not (0 < tmdb <= 2147483647 and 0 <= season <= 999 and 0 < episode <= 99999):
            return None
        return 'tmdb:tv:%d:s%d:e%d' % (tmdb, season, episode)
    except (ValueError, TypeError):
        return None


def same_series(current_ref, next_ref):
    return bool(current_ref and next_ref and current_ref != next_ref
                and current_ref.partition(':p')[0].rsplit(':', 2)[0] ==
                next_ref.partition(':p')[0].rsplit(':', 2)[0])


def episode_ref(data):
    """A folder reference is a lookup hint. A new sibling still needs its own file check."""
    if type(data) is dict and data.get('_folder_series') and data.get('selection_policy') == 'exact':
        candidate = media(data)
        if candidate and candidate.startswith('folder:series:'):
            return candidate
    if (type(data) is dict and data.get('selection_policy') == 'exact' and not data.get('_pan_file')
            and not data.get('_mounted_path') and data.get('file_evidence') not in PLAY_ONCE_EVIDENCE):
        return media(data)


def project(current, candidate=None, *, preparing=False, resolution=None):
    """Only existing verified adapter results enter candidate/selection.

    No filename, title, adjacent array entry or user mapping is identity proof.
    An unresolved candidate is deliberately not advertised as ready.
    """
    current_ref = episode_ref(current)
    result = dict(schema=1, state='unavailable', reason_code='IDENTITY_UNAVAILABLE',
                  current_media_ref=None, next_media_ref=None, release_family_ref=None)
    if not current_ref:
        return result
    result['current_media_ref'] = current_ref
    result.update(state='preparing' if preparing else 'unavailable', reason_code='NOT_PREPARED')
    if resolution is not None:
        if not isinstance(resolution, NextResolution):
            raise ValueError('NEXT_RESOLUTION_INVALID')
        kind = resolution.outcome
        if kind == 'cancelled':
            return result
        if kind == 'confirmed_end':
            result.update(state='complete', reason_code='SEQUENCE_COMPLETE')
            return result
        if kind == 'auth':
            code = 'ACCESS_DENIED' if resolution.detail == 'PAN_SERVER_FORBIDDEN' else 'AUTH_REQUIRED'
            result.update(state='auth_required', reason_code=code)
            return result
        if kind == 'offline':
            result.update(state='offline', reason_code='SOURCE_OFFLINE')
            return result
        if kind == 'needs_selection':
            sel_ref = media(resolution.selection) if resolution.selection else None
            result.update(
                state='needs_selection',
                reason_code='MANUAL_SOURCE_REQUIRED',
                next_media_ref=sel_ref if sel_ref and sel_ref != current_ref else None,
            )
            return result
        if kind == 'error':
            if resolution.detail == 'page_limit':
                result.update(state='unavailable', reason_code='SCAN_LIMIT_REACHED')
            else:
                result.update(state='error', reason_code='PREPARATION_FAILED')
            return result
        candidate = resolution.candidate
    candidate_ref = media(candidate)
    if same_series(current_ref, candidate_ref):
        family = candidate.get('prepared_version_key')
        result.update(state='preparing', reason_code='FINAL_CHECK_REQUIRED', next_media_ref=candidate_ref)
        if type(family) is str and re.fullmatch('[0-9a-f]{64}', family):
            result['release_family_ref'] = family
        # Existing prepared/direct routes revalidate on final submit. BT remains
        # provisional, even if metadata already proved the family.
        if (result['release_family_ref'] and candidate.get('_next_cloud_verified') is True
                and not candidate.get('_next_cloud_pending') and not candidate.get('_next_recheck')
                and candidate.get('_next_transport') != 'bt'):
            result.update(state='ready', reason_code='SAME_RELEASE_PREPARED')
    return result


def checked(value):
    if (type(value) is not dict or set(value) != FIELDS or type(value['schema']) is not int
            or value['schema'] != 1 or value['state'] not in STATES or value['reason_code'] not in REASONS):
        raise ValueError('NEXT_SUMMARY_INVALID')
    for key in ('current_media_ref', 'next_media_ref'):
        if value[key] is not None and (type(value[key]) is not str or not re.fullmatch(
                r'(?:tmdb:tv:[1-9][0-9]{0,9}|emby:season:[0-9a-f]{16}|folder:series:[0-9a-f]{16}):s[0-9]{1,3}:e[1-9][0-9]{0,4}(?::p[1-9][0-9]{0,2})?', value[key])):
            raise ValueError('NEXT_SUMMARY_INVALID')
    family = value['release_family_ref']
    if family is not None and (type(family) is not str or not re.fullmatch('[0-9a-f]{64}', family)):
        raise ValueError('NEXT_SUMMARY_INVALID')
    if value['state'] == 'ready' and (not family or not value['next_media_ref']
                                    or not value['current_media_ref']):
        raise ValueError('NEXT_SUMMARY_INVALID')
    return deepcopy(value)


def envelope(summary, adapter, identity, account, generation):
    value = checked(summary)
    value.update(adapter=adapter, owner_identity=deepcopy(identity), generation=generation,
        account_ref=sha256(json.dumps(account, sort_keys=True).encode()).hexdigest() if account else None,
        account_epoch=(account or {}).get('epoch'), allowed_actions=[])
    return value


def label(summary, *, english=False):
    value = checked({key: summary[key] for key in FIELDS})
    labels = {
        'unavailable': ('', ''),
        'preparing': ('正在准备下一集', 'Preparing next episode'),
        'ready': ('同版下一集已就绪', 'Next episode ready'),
        'needs_selection': ('下一集需要选择版本', 'Choose a version'),
        'complete': ('已到最后一集', 'Last episode'),
        'error': ('下一集暂时无法播放', 'Next episode unavailable'),
        'offline': ('下一集片源离线', 'Next source offline'),
        'auth_required': ('下一集需要重新登录', 'Sign in to continue'),
    }
    text = labels[value['state']][english]
    if value['reason_code'] == 'ACCESS_DENIED':
        text = ('下一集没有播放权限', 'Next episode restricted')[english]
    if summary.get('card') and value['reason_code'] == 'FINAL_CHECK_REQUIRED':
        text = ('即将播放下一集', 'Up Next')[english]
    if summary.get('choice') == 'stop':
        return ('本集结束后将停止连播', 'Autoplay stops after this episode')[english]
    if summary.get('choice') == 'ask':
        text = ('还在看吗？', 'Still watching?')[english]
    if summary.get('choice') == 'confirmed':
        text = ('已确认继续连播', 'Autoplay confirmed')[english]
    if text and value['next_media_ref']:
        if part := re.search(r':p([1-9][0-9]{0,2})$', value['next_media_ref']):
            return ('Up next · Part ' if english else '即将播放 · 第 ') + part[1] + ('' if english else ' 卷')
        match = re.search(r':s([0-9]+):e([0-9]+)$', value['next_media_ref'])
        text += ' · S%02dE%02d' % tuple(map(int, match.groups()))
    return text
