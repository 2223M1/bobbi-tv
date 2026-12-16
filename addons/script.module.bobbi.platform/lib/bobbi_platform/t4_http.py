"""Bounded JSON transport for explicitly approved T4 origins; no redirects/cookies/proxy."""
from http.client import HTTPException
import hashlib
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from bobbi_core.bounded_http import AttemptCancelled, AttemptHandle, bind_connection
from bobbi_core.library_contract import MAX_CATALOG_BYTES, LibraryError
from bobbi_core import t4
from .source_media_http import connection as source_connection


def connection(url, remaining, *, attempt=None, ssl_context=None):
    return source_connection(
        url,
        remaining,
        invalid='T4_URL',
        unavailable='T4_NETWORK',
        attempt=attempt,
        ssl_context=ssl_context,
    )


def _origin(url):
    u = urlsplit(url)
    return u.scheme.lower(), (u.hostname or '').lower(), u.port or (443 if u.scheme.lower() == 'https' else 80)


class SubscriptionRedirect(LibraryError):
    """Still an error for all callers except the interactive subscription reader."""
    def __init__(self, source, location):
        super().__init__('T4_REDIRECT')
        try:
            if (not location or len(location) > 8192 or re.search(r'[\s\\|#\x00-\x1f\x7f]', location)
                    or urlsplit(source).scheme != 'https'):
                raise ValueError()
            target, upgrade = t4.subscription_url(urljoin(source, location))
            if upgrade or _origin(target) != _origin(source):
                raise ValueError()
        except ValueError:
            raise LibraryError('T4_REDIRECT') from None
        self.target = target


def read(url, deadline, cancelled, *, headers=None, expected_origin=None, ssl_context=None, payload=None):
    def remaining():
        if cancelled():
            raise LibraryError('T4_CANCELLED')
        value = deadline - time.monotonic()
        if value <= 0:
            raise LibraryError('T4_TIMEOUT')
        return min(value, 6)

    req_headers = {
        'Accept': 'application/json, application/xml, text/xml, text/html',
        'Accept-Encoding': 'identity',
        'Connection': 'close',
    }
    if headers:
        # Custom site headers may ONLY be sent to the site's own API origin (R13-03).
        if expected_origin is not None and _origin(url) == _origin(expected_origin):
            cleaned = t4.validate_headers(headers, allowed_hosts=(urlsplit(expected_origin).netloc,))
            req_headers.update(cleaned)

    with AttemptHandle(deadline=deadline, cancelled=cancelled) as attempt:
        if connection is _DEFAULT_CONNECTION:
            conn, target = connection(url, remaining, attempt=attempt, ssl_context=ssl_context)
        else:
            conn, target = connection(url, remaining)
        bind_connection(conn, attempt)
        try:
            if payload is None:
                conn.request('GET', target, headers=req_headers)
            else:
                req_headers['Content-Type'] = 'application/json'
                conn.request('POST', target, body=t4.compact(payload).encode('utf-8'), headers=req_headers)
            reply = conn.getresponse()
            if reply.status in (401, 403):
                raise LibraryError('T4_AUTH')
            if 300 <= reply.status < 400:
                if (reply.status in (301, 302, 303, 307, 308) and expected_origin is None
                        and payload is None and not headers):
                    raise SubscriptionRedirect(url, reply.getheader('Location', ''))
                raise LibraryError('T4_REDIRECT')
            if reply.status != 200 or reply.getheader('Content-Encoding', 'identity').lower() != 'identity':
                raise LibraryError('T4_NETWORK')
            raw = bytearray()
            while True:
                remaining()
                chunk = reply.read1(min(65536, MAX_CATALOG_BYTES + 1 - len(raw)))
                if not chunk:
                    attempt.finish()
                    return bytes(raw)
                raw.extend(chunk)
                if len(raw) > MAX_CATALOG_BYTES:
                    raise LibraryError('T4_LIMIT')
        except LibraryError:
            raise
        except AttemptCancelled:
            raise LibraryError('T4_CANCELLED') from None
        except (TimeoutError, socket.timeout):
            raise LibraryError('T4_TIMEOUT') from None
        except (HTTPException, OSError, UnicodeError):
            if cancelled():
                raise LibraryError('T4_CANCELLED') from None
            if time.monotonic() >= deadline:
                raise LibraryError('T4_TIMEOUT') from None
            raise LibraryError('T4_NETWORK') from None
        finally:
            conn.close()


_DEFAULT_CONNECTION = connection


def site_read(site, url, deadline, stop, payload=None, *, reader=read):
    if site.get('protocol') == 'localspider':
        from .local_spider import invoke
        if url != site['api'] or type(payload) is not dict:
            raise LibraryError('T4_URL')
        return invoke(site, payload, deadline, stop)
    if _origin(url) != _origin(site['api']):
        raise LibraryError('T4_URL')
    options = {}
    if site.get('headers'):
        options.update(headers=site['headers'], expected_origin=site['api'])
    if payload is not None:
        if site.get('protocol') != 'alist' or url not in (
                site['api'] + '/api/fs/' + op for op in ('list', 'search', 'get')):
            raise LibraryError('T4_URL')
        options['payload'] = payload
    return reader(url, deadline, stop, **options)


def _opaque(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _item_id(value):
    # Direct selection without T4TokenStore rejects URL-shaped/arbitrary IDs.
    if not isinstance(value, str) or not re.fullmatch(r'[\w.:-]{1,256}', value):
        raise LibraryError('T4_PLAY_UNSUPPORTED')
    return value


def selection(site, item_id, line, episode):
    return dict(
        kind='t4',
        site=_opaque(site['key']),
        item=_item_id(item_id),
        line=_opaque(line),
        episode=_opaque(episode),
    )


def selection_with_token(site, item_token, line_hash_or_name, episode_hash_or_id, *, prehashed=False):
    if not isinstance(item_token, str) or not re.fullmatch(r'[0-9a-f]{32}', item_token):
        raise LibraryError('T4_TOKEN_EXPIRED')
    lh = line_hash_or_name if prehashed else _opaque(line_hash_or_name)
    eh = episode_hash_or_id if prehashed else _opaque(episode_hash_or_id)
    if not re.fullmatch(r'[0-9a-f]{64}', lh) or not re.fullmatch(r'[0-9a-f]{64}', eh):
        raise LibraryError('T4_CHANGED')
    return dict(
        kind='t4',
        site=_opaque(site['key']),
        item_token=item_token,
        line=lh,
        episode=eh,
    )


def selection_with_play_token(site, play_token: str):
    if not isinstance(play_token, str) or not re.fullmatch(r'[0-9a-f]{32}', play_token):
        raise LibraryError('T4_TOKEN_EXPIRED')
    return dict(
        kind='t4',
        site=_opaque(site['key']),
        play_token=play_token,
    )


def canonical_media_origin(url: str) -> str:
    from bobbi_core.source_endpoint import endpoint as media_endpoint
    checked = media_endpoint(url, 'SOURCE_HTTP_URL')
    parts = urlsplit(checked)
    return f'{parts.scheme.lower()}://{parts.netloc.lower()}'


def site_for_choice(source, choice: dict) -> dict:
    if source.kind != 't4' or not isinstance(choice, dict) or choice.get('kind') != 't4':
        raise LibraryError('T4_CHANGED')
    site_hash = choice.get('site')
    if not isinstance(site_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', site_hash):
        raise LibraryError('T4_CHANGED')
    sites = [s for s in source.metadata['sites'] if _opaque(s['key']) == site_hash]
    if len(sites) != 1:
        raise LibraryError('T4_CHANGED')
    return sites[0]


def _media_origin_allowed(url: str, site: dict, approved_origins: set[str]) -> bool:
    u_orig = _origin(url)
    api_orig = _origin(site['api'])
    if u_orig == api_orig:
        return True
    u_parts = urlsplit(url)
    api_parts = urlsplit(site['api'])
    u_host = (u_parts.hostname or '').lower()
    api_host = (api_parts.hostname or '').lower()
    if (site.get('protocol') != 'localspider' and u_parts.scheme.lower() == 'https'
            and api_host and u_host.endswith('.' + api_host)):
        return True
    canonical = f'{u_parts.scheme.lower()}://{u_parts.netloc.lower()}'
    return canonical in approved_origins


def resolve_selected(
    source,
    choice,
    *,
    generation: str = '',
    token_store=None,
    deadline=None,
    cancelled=lambda: False,
    fetch=None,
):
    """Host-only exact re-resolution. Never accepts a client-supplied URL, header or title."""
    if source.kind != 't4' or not isinstance(choice, dict) or choice.get('kind') != 't4':
        raise LibraryError('T4_CHANGED')
    keys = set(choice)
    if keys == {'kind', 'site', 'play_token'}:
        if (
            not isinstance(choice['site'], str)
            or not re.fullmatch('[0-9a-f]{64}', choice['site'])
            or not isinstance(choice['play_token'], str)
            or not re.fullmatch('[0-9a-f]{32}', choice['play_token'])
        ):
            raise LibraryError('T4_TOKEN_EXPIRED')
        if token_store is None or not generation:
            raise LibraryError('T4_TOKEN_EXPIRED')
        play_meta = token_store.get_play(source.id, generation, choice['site'], choice['play_token'])
        item_id = play_meta['vod_id']
        if not item_id:
            item_id = token_store.get_item(source.id, generation, choice['site'], play_meta['item_token'])
        target_line_hash = play_meta['line']
        target_ep_hash = play_meta['episode']
    else:
        if keys == {'kind', 'site', 'item', 'line', 'episode'}:
            use_token = False
        elif keys == {'kind', 'site', 'item_token', 'line', 'episode'}:
            use_token = True
        else:
            raise LibraryError('T4_CHANGED')

        if any(
            not isinstance(choice[k], str) or not re.fullmatch('[0-9a-f]{64}', choice[k])
            for k in ('site', 'line', 'episode')
        ):
            raise LibraryError('T4_CHANGED')

        if use_token:
            if token_store is None or not generation:
                raise LibraryError('T4_TOKEN_EXPIRED')
            item_id = token_store.get_item(source.id, generation, choice['site'], choice['item_token'])
        else:
            item_id = _item_id(choice['item'])
        target_line_hash = choice['line']
        target_ep_hash = choice['episode']

    sites = [s for s in source.metadata['sites'] if _opaque(s['key']) == choice['site']]
    if len(sites) != 1:
        raise LibraryError('T4_CHANGED')
    end = deadline if deadline is not None else time.monotonic() + 15
    site = sites[0]
    def default_fetch(url, payload=None):
        return site_read(site, url, end, cancelled, payload, reader=read)

    client = t4.Client(site, fetch or default_fetch)
    approved = token_store.approved_origins(source.id, generation) if (token_store and generation) else set()
    for name, episodes in client.detail(item_id):
        if _opaque(name) != target_line_hash:
            continue
        for title, episode in episodes:
            if _opaque(episode) == target_ep_hash:
                url, play_headers = client.play(name, episode)
                if not _media_origin_allowed(url, site, approved):
                    err = LibraryError('T4_MEDIA_ORIGIN')
                    err.blocked_origin = canonical_media_origin(url)
                    raise err
                if _origin(url) != _origin(site['api']):
                    # Cross-origin approved CDN never receives Referer pointing at private T4 API
                    play_headers = {
                        k: v for k, v in play_headers.items() if k.lower() != 'referer'
                    }
                return url, play_headers, title
    raise LibraryError('T4_CHANGED')
