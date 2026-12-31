"""Transport-neutral validation for user-configured source and finite-media addresses."""
import ipaddress
import re
from urllib.parse import quote, urlsplit

from .library_contract import LibraryError, _text


def endpoint(url, code='SOURCE_HTTP_URL', *, public_http=False, public_only=False):
    """Allow explicit household HTTP endpoints; never accept device-local service URLs."""
    try:
        _text(url, 8192)
        u = urlsplit(url)
        host = u.hostname or ''
        if (u.scheme not in ('https', 'http') or not host or u.username is not None or
                u.password is not None or u.fragment or u.netloc.endswith(':') or u.port == 0
                or re.search(r'[\s\\|]', url) or '%' in host or not host.isascii()):
            raise ValueError()
        host = host.rstrip('.').lower()
        ip = None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', host):
                raise ValueError() from None
            if re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*', host):
                raise ValueError() from None
        if ip is not None:
            ip = getattr(ip, 'ipv4_mapped', None) or ip
            if public_only and not ip.is_global or ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
                raise ValueError()
        if (host == 'localhost' or host.endswith('.localhost') or public_only and host.endswith(('.local', '.lan', '.home.arpa'))
                or u.scheme == 'http' and not public_http and
                not (ip is not None and ip.is_private or host.endswith(('.local', '.lan', '.home.arpa')))):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise LibraryError(code) from None
    # Only percent-encode Unicode octets. Preserve existing % escapes, signatures
    # and separators in paths or queries; never unquote opaque provider IDs.
    return ''.join(ch if ch.isascii() else quote(ch, safe='') for ch in url)


def media_endpoint(url, code='SOURCE_HTTP_URL', *, public_only=False):
    # Playback accepts cleartext media, never userinfo or local services.
    if not public_only and isinstance(url, str) and url.lower().startswith('https:'):
        return endpoint(url, code)
    return endpoint(url, code, public_http=True, public_only=public_only)
