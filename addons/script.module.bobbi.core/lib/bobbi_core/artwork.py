"""Build public artwork URLs without starting or importing the image server."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
import stat

ART = re.compile(r'/t/p/(original|[wh][1-9][0-9]{1,3})/([A-Za-z0-9_-]{1,128}\.(?:jpg|jpeg|png|webp))')
_presentation = ContextVar('bobbi_artwork_presentation', default=None)


@contextmanager
def image_batch(root=None, is_current=None, *, public_shelf=False):
    """Share one lazy endpoint snapshot during synchronous page/card projection.

    No HTTP, worker lifetime or cross-page cache belongs in this scope. Nested
    projections reuse it; exceptions release it. Explicit roots stay fresh.
    """
    if _presentation.get() is not None:
        yield
        return
    token = _presentation.set(dict(root=root, is_current=is_current, revoked=False, public_shelf=public_shelf))
    try:
        yield
    finally:
        _presentation.reset(token)


def image_batch_active():
    """Composition can reuse a page's captured root without recapturing it."""
    return _presentation.get() is not None


def cache_path(directory, path):
    from hashlib import sha256
    return directory / (sha256(path.encode()).hexdigest() + '.' + path.rsplit('.', 1)[1])


def image_kind(start, end, length):
    if start.startswith(b'\xff\xd8\xff') and end.endswith(b'\xff\xd9'):
        return 'image/jpeg'
    if start.startswith(b'\x89PNG\r\n\x1a\n') and end.endswith(b'IEND\xaeB`\x82'):
        return 'image/png'
    if (length >= 12 and start[:4] == b'RIFF' and start[8:12] == b'WEBP'
            and int.from_bytes(start[4:8], 'little') + 8 == length):
        return 'image/webp'
    return None


def cached_public_file(directory, owner, path, limit=8 * 1024 * 1024, *, verify=False):
    """One exact public image. Never follow a replaced directory, link or alias."""
    if not isinstance(path, str) or not ART.fullmatch(path):
        return None
    try:
        if not stat.S_ISDIR(owner.st_mode) or not os.path.samestat(owner, directory.lstat()):
            return None
        target = cache_path(directory, path)
        info = target.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit
                and target.resolve(strict=True) == target.absolute()):
            if verify:
                # Preserve the listener's format check without loading the
                # whole image or importing its HTTP stack in a directory.
                with target.open('rb', buffering=0) as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        return None
                    start = stream.read(12)
                    stream.seek(max(0, info.st_size - 8))
                    if not image_kind(start, stream.read(8), info.st_size):
                        return None
            return target
    except (OSError, RuntimeError):
        pass
    return None


def _endpoint(root):
    try:
        if root is None:
            return None  # Pure presentation does not discover a runtime profile.
        config = _configuration(os.path.join(root, 'image-runtime.json'))
        if config is not None:
            return 'http://127.0.0.1:{}/art/{}/'.format(config['port'], config['token'])
    except (OSError, ValueError, TypeError, ImportError):
        pass
    return None


def _presentation_endpoint(root):
    snapshot = _presentation.get() if root is None else None
    if snapshot is None:
        return _endpoint(root)
    if snapshot['is_current'] is not None and not snapshot['revoked']:
        try:
            snapshot['revoked'] = not snapshot['is_current']()
        except (OSError, ValueError, RuntimeError):
            snapshot['revoked'] = True
    if snapshot['revoked']:
        return None
    if 'endpoint' not in snapshot:
        snapshot['endpoint'] = _endpoint(snapshot['root'])
        # Kodi's Home startup timer can release the shelves before the image
        # listener registers. A persisted endpoint is not a live listener.
        if (snapshot['public_shelf'] and not snapshot['endpoint']
                and snapshot['is_current'] is not None and snapshot['root']):
            from pathlib import Path
            base = Path(snapshot['root'])
            if base.is_absolute() and not os.path.lexists(base / 'image-runtime.json'):
                directory = base / 'images'
                try:
                    snapshot['files'] = directory, directory.lstat()
                except OSError:
                    pass
    return snapshot['endpoint']


def _configuration(location):
    try:
        source = os.lstat(location)
        if not stat.S_ISREG(source.st_mode) or source.st_size > 512:
            return None
        with open(location, 'rb') as file:
            if not os.path.samestat(source, os.fstat(file.fileno())):
                return None
            raw = file.read(513)
        if len(raw) > 512:
            return None
        config = json.loads(raw)
        if (set(config) == {'port', 'token'} and type(config['port']) is int
                and 1024 <= config['port'] <= 65535 and isinstance(config['token'], str)
                and re.fullmatch('[a-f0-9]{64}', config['token'])):
            return config
    except (OSError, ValueError, TypeError):
        pass
    return None


def image_path(value, size=None):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024:
        raise ValueError('IMAGE_PATH')
    if value.startswith('/') and not value.startswith('//'):
        path = '/t/p/' + (size or 'original') + value
    else:
        from urllib.parse import urlsplit
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or parts.hostname != 'image.tmdb.org'
                or parts.port not in (None, 80, 443) or parts.username or parts.password
                or parts.query or parts.fragment):
            raise ValueError('IMAGE_ORIGIN')
        path = parts.path
        if size is not None and ART.fullmatch(path):
            path = '/t/p/' + size + '/' + path.rsplit('/', 1)[1]
    if not ART.fullmatch(path):
        raise ValueError('IMAGE_PATH')
    return path


def _public_path(value, size):
    if not value or not isinstance(value, str):
        return None
    try:
        # Rebind old presentation-only local URLs when rendering stored resume
        # metadata. This permits only our exact public TMDb image path grammar.
        if value.startswith('/'):
            return image_path(value, size)
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if (parsed.scheme == 'http' and parsed.hostname == '127.0.0.1'
                and not parsed.query and not parsed.fragment and not parsed.username
                and re.fullmatch(r'/art/[a-f0-9]{64}/(?:original|[wh][1-9][0-9]{1,3})/[A-Za-z0-9_-]{1,128}\.(?:jpg|jpeg|png|webp)', parsed.path)):
            value = 'https://image.tmdb.org/t/p/' + parsed.path.split('/', 3)[3]
        return image_path(value, size)
    except (TypeError, ValueError):
        return None


def _url(path, endpoint):
    return endpoint + path[5:] if endpoint else 'https://image.tmdb.org' + path


def image_url(value, size=None, root=None):
    """Kodi's texture worker performs the GET later."""
    path = _public_path(value, size)
    return _url(path, _presentation_endpoint(root)) if path else value or ''


def poster_art(poster, backdrop=''):
    """One profile observation per offscreen card, before a single setArt."""
    variants = (('poster', poster, 'w342'), ('thumb', poster, 'w185'), ('fanart', backdrop, 'w1280'))
    paths, art = {}, {}
    for key, value, size in variants:
        if not value:
            continue
        path = _public_path(value, size)
        if path:
            paths[key] = path
        else:
            art[key] = value
    if paths:
        endpoint = _presentation_endpoint(None)
        art.update((key, _url(path, endpoint)) for key, path in paths.items())
        snapshot = _presentation.get() if not endpoint else None
        if snapshot and not snapshot['revoked'] and 'files' in snapshot:
            for key, path in paths.items():
                cached = cached_public_file(*snapshot['files'], path, verify=True)
                if cached:
                    art[key] = str(cached)
    if 'thumb' in art:
        art['icon'] = art['thumb']
    return art
