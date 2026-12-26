"""Disc navigation retains the selected index file as the observation."""
import re
from urllib.parse import quote


def disc_entry(relative):
    tail = relative.replace('\\', '/').rsplit('/', 2)[-2:]
    if len(tail) != 2:
        return ''
    return {('bdmv', 'index.bdmv'): 'BDMV',
            ('video_ts', 'video_ts.ifo'): 'DVD'}.get(tuple(part.casefold() for part in tail), '')


def disc_root(relative):
    if not disc_entry(relative):
        return ''
    return relative.replace('\\', '/').rpartition('/')[0].rpartition('/')[0]


def playback_path(path):
    """Build Kodi's local Blu-ray locator only after checking the original path.

    Remote credentials must never be nested in a locator. Kodi already knows
    how to open an ISO, a DVD's IFO, or an index.bdmv on an authenticated VFS.
    """
    if disc_entry(path) != 'BDMV':
        return path
    root = disc_root(path)
    if (not re.match(r'^(?:/(?!/)|[A-Za-z]:/)', root) or '://' in root or '|' in root
            or any(part in ('.', '..') for part in root.split('/'))
            or any(ord(char) < 32 for char in root)):
        return path
    return 'bluray://' + quote(root + '/', safe='') + '/BDMV/index.bdmv'
