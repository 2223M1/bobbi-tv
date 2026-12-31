"""Classify a single native Kodi keyboard entry without probing any service."""
import base64
import ipaddress
import re
from urllib.parse import parse_qsl, urlsplit

from . import t4
from .library_contract import LibraryError, VIDEO_EXTENSIONS, _json, _text, split_location, server_location


def personal(raw, name=''):
    if name.lower().endswith('.xlsx'):
        return True
    try:
        value = _json(raw)
    except LibraryError:
        return False
    return isinstance(value, dict) and value.get('schema') in ('bobbi-library-v1', 'bobbi-personal-catalog-1')


def document_name(url):
    return 'library.xlsx' if urlsplit(url).path.lower().endswith('.xlsx') else 'library.json'


def magnet_hash(value):
    """Exactly one BTIH. Preserve the full magnet for the paired local resolver."""
    try:
        parts = urlsplit(_text(value, 8192))
        if (parts.scheme != 'magnet' or parts.netloc or parts.path or parts.fragment or '|' in value
                or not value.lower().startswith('magnet:?')):
            raise ValueError()
        identities = [arg for key, arg in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=128)
                      if key.lower() == 'xt']
        if len(identities) == 1:
            match = re.fullmatch(r'urn:btih:([0-9a-f]{40}|[a-z2-7]{32})', identities[0], re.I | re.ASCII)
            if match:
                token = match[1]
                return token.lower() if len(token) == 40 else base64.b32decode(token.upper()).hex()
    except (ValueError, UnicodeError):
        pass
    raise LibraryError('INVALID_LOCATION')


def _share(value):
    from .sharelib_catalog import share_url
    share_url(value)  # Only the official share hosts, folder and file syntax.
    query = parse_qsl(urlsplit(value).query, keep_blank_values=True, max_num_fields=32)
    if len(query) > 1 or any(key not in ('password', 'receive_code') for key, _ in query):
        raise ValueError()
    return 'share115', value


def address(value):
    """Return (intent, input). Account fields are accepted only for a user-entered network share."""
    try:
        value = _text(value, 8192).strip()
        if value.lower().startswith('magnet:'):
            magnet_hash(value)
            return 'magnet', 'magnet:' + value[7:]
        if re.fullmatch('B1-[0-9a-fA-F]{32}', value):
            return 'code', value
        if value.startswith('\\\\'):
            value = 'smb://' + value[2:].replace('\\', '/')
        if '://' not in value:
            if not re.match(r'^[^/\\:?#\s]+[.:][^/\\\s]+', value):
                raise ValueError()
            host = urlsplit('//' + value).hostname or ''
            try:
                local = ipaddress.ip_address(host).is_private
            except ValueError:
                local = host.lower().endswith(('.local', '.lan', '.home.arpa'))
            value = ('http://' if local else 'https://') + value
        u = urlsplit(value)
        if not u.hostname or u.port == 0 or '\\' in value or '|' in value:
            raise ValueError()
        if u.scheme in ('webdav', 'webdavs'):
            value = u._replace(scheme=u.scheme[3:]).geturl()
            u = urlsplit(value)
        if u.scheme in ('smb', 'nfs', 'dav', 'davs'):
            root, user, password = split_location(value)
            return ('webdav' if u.scheme in ('dav', 'davs') else u.scheme), value if user or password else root
        if '@' in u.netloc:
            if u.scheme in ('https', 'http') and re.search(r'/(?:webdav|dav)(/|$)', u.path, re.I):
                share = u._replace(scheme='davs' if u.scheme == 'https' else 'dav').geturl()
                split_location(share)
                return 'webdav', share
            raise ValueError()
        if u.scheme == 'stremio':
            path = u.path.rstrip('/')
            if not path.endswith('/manifest.json'):
                path += '/manifest.json'
            value = u._replace(scheme='https', path=path).geturl()
            u = urlsplit(value)
        if u.scheme not in ('https', 'http'):
            raise ValueError()
        path = u.path.rstrip('/')
        if u.hostname in ('115.com', 'www.115.com', '115cdn.com', 'www.115cdn.com') and path.startswith('/s/'):
            return _share(value)
        web = re.search(r'/web(?:/index\.html)?$', path, re.I)
        server_link = web or path.rsplit('/', 1)[-1].lower() in ('emby', 'jellyfin', 'plex')
        if u.query and (server_link or (not path and u.port in (8096, 8920, 32400))):
            if any(name.casefold() in ('api_key', 'apikey', 'x-plex-token', 'access_token', 'token', 'password')
                   for name, _ in parse_qsl(u.query, keep_blank_values=True, max_num_fields=64)):
                raise ValueError()
        if web and u.fragment and not u.query and (u.fragment.startswith(('!/', '/'))
                or re.fullmatch(r'[!a-zA-Z0-9_./-]+', u.fragment)):
            value = u._replace(fragment='').geturl()
        safe, upgrade = t4.subscription_url(value)
        if path.endswith('/manifest.json'):
            return 'stremio', value if upgrade else safe
        if path.lower().endswith(tuple(VIDEO_EXTENSIONS) + ('.m3u8',)):
            return 'video', value if upgrade else safe
        if u.query or upgrade or path.lower().endswith(('.json', '.xlsx', '.txt', '.png')):
            return 'url', value
        if path == '/shared-libraries/public':
            return 'library', safe
        if path.lower() in ('/alist', '/openlist') or (not path and (u.port == 5244
                or u.hostname.split('.', 1)[0] in ('alist', 'openlist'))):
            return 'alist', urlsplit(safe)._replace(path=path + '/dav').geturl()
        if re.search(r'/(?:webdav|dav)(/|$)',path,re.I):
            return 'webdav', safe
        prefix = path[:web.start()] if web else path
        product = prefix.rsplit('/',1)[-1].lower()
        if product == 'plex' or (u.port == 32400 and (web or not path)):
            return 'plex', server_location(urlsplit(safe)._replace(path=prefix).geturl())
        if product in ('emby','jellyfin') or web or (not path and u.port in (8096,8920)):
            kind = product if product in ('emby','jellyfin') else 'server'
            return kind, server_location(urlsplit(safe)._replace(path=prefix).geturl())
        return 'url', safe
    except (ValueError, UnicodeError):
        raise LibraryError('INVALID_LOCATION') from None
