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
def image_batch(root=None, is_current=None):
    """Share one lazy endpoint snapshot during synchronous page/card projection.

    No HTTP, worker lifetime or cross-page cache belongs in this scope. Nested
    projections reuse it; exceptions release it. Explicit roots stay fresh.
    """
    if _presentation.get() is not None:
        yield
        return
    token = _presentation.set(dict(root=root, is_current=is_current, revoked=False))
    try:
        yield
    finally:
        _presentation.reset(token)


def image_batch_active():
    """Composition can reuse a page's captured root without recapturing it."""
    return _presentation.get() is not None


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
    if 'thumb' in art:
        art['icon'] = art['thumb']
    return art
