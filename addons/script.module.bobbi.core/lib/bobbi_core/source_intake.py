"""Offline recognition for the TV and paired phone. Never probe a guessed service."""
import ipaddress
import re
from urllib.parse import urlsplit

from . import t4
from .library_contract import LibraryError, _json, _text, split_location, server_location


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


def address(value):
    """Return (intent, input). Preserve the original HTTP scheme until explicitly approved."""
    try:
        value = _text(value, 8192).strip()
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
        if not u.hostname or '@' in u.netloc or u.port == 0 or '\\' in value or '|' in value:
            raise ValueError()
        if u.scheme in ('smb', 'nfs', 'dav', 'davs'):
            root, _, _ = split_location(value)
            return ('webdav' if u.scheme in ('dav', 'davs') else u.scheme), root
        if u.scheme not in ('https', 'http'):
            raise ValueError()
        path = u.path.rstrip('/')
        web = re.search(r'/web(?:/index\.html)?$', path, re.I)
        if web and u.fragment and not u.query and re.fullmatch(r'[!a-zA-Z0-9_./-]+', u.fragment):
            value = u._replace(fragment='').geturl()
        safe, upgrade = t4.subscription_url(value)
        if not upgrade and path.lower().endswith(('.mp4','.mkv','.m4v','.webm','.mov','.avi','.ts','.m2ts','.m3u8')):
            return 'video', safe
        if u.query or upgrade or path.lower().endswith(('.json', '.xlsx', '.txt', '.png')):
            return 'url', value
        if path == '/shared-libraries/public':
            return 'library', safe
        if re.search(r'/(?:webdav|dav)(/|$)',path,re.I):
            return 'webdav', safe
        prefix = path[:web.start()] if web else path
        product = prefix.rsplit('/',1)[-1].lower()
        if product in ('emby','jellyfin') or web or (not path and u.port in (8096,8920)):
            kind = product if product in ('emby','jellyfin') else 'server'
            return kind, server_location(urlsplit(safe)._replace(path=prefix).geturl())
        return 'url', safe
    except (ValueError, UnicodeError):
        raise LibraryError('INVALID_LOCATION') from None
