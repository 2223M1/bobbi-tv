"""Opt-in local media-server discovery. Advertisements are untrusted hints only."""
import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from bobbi_core.library_contract import LibraryError, _json, _text, server_location

_QUERIES = (('jellyfin', b'Who is JellyfinServer?'), ('emby', b'who is EmbyServer?'))
_DEST = ('255.255.255.255', 7359)
_HOME = tuple(ipaddress.ip_network(v) for v in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


@dataclass(frozen=True)
class Server:
    provider: str
    name: str
    address: str
    identity: str


def identify(address, deadline, cancelled, *, read=None):
    """Check only a user-selected origin, without cookies, credentials or redirects."""
    if read is None:
        from .t4_http import read
    url = server_location(address)
    if urlsplit(url).username or urlsplit(url).password:
        raise LibraryError('INVALID_LOCATION')
    raw = read(url + '/System/Info/Public', min(deadline, time.monotonic() + 4), cancelled)
    info = _json(raw)
    if not isinstance(info, dict):
        raise LibraryError('SERVER_DISCOVERY_CHANGED')
    identity = _text(info.get('Id'), 128)
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', identity):
        raise LibraryError('SERVER_DISCOVERY_CHANGED')
    product = info.get('ProductName', '')
    if not isinstance(product, str):
        raise LibraryError('SERVER_DISCOVERY_CHANGED')
    provider = next((k for k in ('jellyfin', 'emby') if product.casefold().startswith(k)), '')
    return Server(provider, _name(info.get('ServerName'), provider), url, identity)


def verify(row, deadline, cancelled, *, read=None):
    checked = identify(row.address, deadline, cancelled, read=read)
    if checked.identity != row.identity:
        raise LibraryError('SERVER_DISCOVERY_CHANGED')
    return checked.provider or row.provider


def _name(value, provider):
    name = _text(value or '', 100, True).strip()
    if not name or re.search(r'[\[\]$]|://|[\u202a-\u202e\u2066-\u2069]', name):
        return 'Jellyfin' if provider == 'jellyfin' else 'Emby'
    return name


def announcement(data, sender, provider):
    """Never follow an advertised cross-host, external, credentialed or scripted URL."""
    try:
        peer = ipaddress.IPv4Address(sender)
        if (provider not in ('emby', 'jellyfin') or not any(peer in n for n in _HOME)
                or not isinstance(data, bytes) or not 1 <= len(data) <= 4096):
            return None
        row = _json(data)
        if not isinstance(row, dict):
            return None
        identity = _text(row.get('Id'), 128)
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', identity):
            return None
        name = _name(row.get('Name'), provider)
        address = server_location(_text(row.get('Address'), 512))
        u = urlsplit(address)
        if u.hostname != str(peer) or u.port == 0 or not re.fullmatch(r'[/A-Za-z0-9_.~-]*', u.path):
            return None
        return Server(provider, name, address, identity)
    except (ValueError, TypeError, UnicodeError):
        return None


def find(deadline, cancelled, *, make_socket=socket.socket, clock=time.monotonic):
    """Each protocol has its own response socket. Never sign in, scan ports or send credentials."""
    end = min(deadline, clock() + 1.65)
    channels, found, conflicts = [], {}, set()
    try:
        for provider, message in _QUERIES:
            if cancelled() or clock() >= end:
                return []
            try:
                sock = make_socket(socket.AF_INET, socket.SOCK_DGRAM)
                channels.append((provider, sock))
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(message, _DEST)
            except OSError:
                if channels and channels[-1][0] == provider:
                    channels.pop()[1].close()
        remaining = 128
        while channels and clock() < end and remaining > 0:
            for provider, sock in tuple(channels):
                if cancelled():
                    return []
                if remaining <= 0 or clock() >= end:
                    break
                try:
                    sock.settimeout(max(.001, min(.045, end - clock())))
                    raw, peer = sock.recvfrom(4097)
                except socket.timeout:
                    continue
                except OSError:
                    channels.remove((provider, sock))
                    sock.close()
                    continue
                remaining -= 1
                row = announcement(raw, peer[0], provider)
                if not row or row.address in conflicts:
                    continue
                previous = found.get(row.address)
                if previous and previous.identity != row.identity:
                    conflicts.add(row.address)
                    del found[row.address]
                elif previous is None or provider == 'jellyfin':
                    # Jellyfin versions can also answer the legacy Emby request.
                    found[row.address] = row
        return sorted(found.values(), key=lambda s: (s.name.casefold(), s.provider, s.address))[:24]
    finally:
        for _, sock in channels:
            sock.close()
