"""Finite media reads over the same validated connection policy as source JSON."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from bobbi_core.bounded_http import (
    AttemptCancelled,
    AttemptHandle,
    bind_connection,
    header_phase,
    open_connection,
)
from bobbi_core.library_contract import LibraryError
from bobbi_core.source_endpoint import endpoint, media_endpoint

_STD_HTTP = HTTPConnection
_STD_HTTPS = HTTPSConnection


# Only these fixed categories may cross the device-local control socket.
MESSAGES = {
    'POINTER_INVALID': '请在 STRM 中填写一行视频直链。',
    'POINTER_PROPERTY_UNSUPPORTED': '此 STRM 格式不受支持，请换个文件。',
    'MEDIA_NOT_FINITE': '请选择点播影片。',
    'HLS_VOD_UNSUPPORTED': '无法播放，请换条线路。',
    'MEDIA_TIMEOUT': '连接超时，请重试。',
    'MEDIA_UNAVAILABLE': '无法播放，请稍后重试。',
    'MEDIA_AUTH': '请重新登录再播放。',
    'MEDIA_REDIRECT': '链接失效，请重新选片。',
    'MEDIA_RANGE_UNSUPPORTED': '无法定位，请换条线路。',
    'MEDIA_RANGE_INVALID': '视频数据不完整，请重试。',
    'MEDIA_TYPE_UNSUPPORTED': '格式不支持，请换个版本。',
    'MEDIA_IDENTITY_UNVERIFIED': '无法读取文件，请重新选片。',
    'SOURCE_STREAM_INVALID': '请重新选择影片。',

    'T4_AUTH': '请检查订阅是否已过期。',
    'T4_URL': '请使用 HTTPS 或家庭网络地址。',
    'T4_PHONE_LOCAL_PATH': '请扫码上传手机中的配置文件。',
    'T4_DUPLICATE': '站点重复，请检查配置。',
    'T4_NO_SITES': '找不到站点，请检查订阅网址。',
    'T4_SPIDER_UNAVAILABLE': '请在 T3 服务中检查此站点。',
    'T4_LOCAL_UNAVAILABLE': '请启用扩展，再导入订阅。',
    'T4_LOCAL_FAILED': '无法打开站点，请检查扩展。',
    'T4_SPIDER_RESPONSE': 'T3 服务不可用，请稍后重试。',
    'T4_CONFIG': '请选择包含站点列表的 TVBox 配置。',
    'T4_REDIRECT': '请填写跳转后的站点地址。',
    'T4_LIMIT': '站点内容过大，请更换来源。',
    'T4_TIMEOUT': '站点超时，请稍后再试。',
    'T4_NETWORK': '请检查站点地址和网络连接。',
    'T4_LINES': '线路与集数不符，请换条线路。',
    'T4_PLAY_UNSUPPORTED': '无法播放，请换条线路。',
    'T4_MEDIA_ORIGIN': '无法连接，请换条线路。',
    'T4_HEADERS': '请换条线路播放。',
    'T4_CHANGED': '列表已更改，请重新选集。',
    'T4_TOKEN_EXPIRED': '来源已更新，请重新选片。',
    'SOURCE_HTTP_URL': '地址无效，请检查链接。',
    'SOURCE_STREAM_CHANGED': '来源或文件已经变化，请返回重新选片。',
}

MESSAGES_EN = {
    'POINTER_INVALID': 'Use a single direct video link in the STRM file.',
    'POINTER_PROPERTY_UNSUPPORTED': 'Unsupported STRM format. Choose another file.',
    'MEDIA_NOT_FINITE': 'Choose an on-demand video.',
    'HLS_VOD_UNSUPPORTED': 'Try another playback line.',
    'MEDIA_TIMEOUT': 'Connection timed out. Try again.',
    'MEDIA_UNAVAILABLE': 'Video unavailable. Try again later.',
    'MEDIA_AUTH': 'Sign in again to play.',
    'MEDIA_REDIRECT': 'Link expired. Choose the video again.',
    'MEDIA_RANGE_UNSUPPORTED': 'Cannot seek. Try another source.',
    'MEDIA_RANGE_INVALID': 'Incomplete video data. Try again.',
    'MEDIA_TYPE_UNSUPPORTED': 'Unsupported format. Try another version.',
    'MEDIA_IDENTITY_UNVERIFIED': 'Cannot read this file. Choose the video again.',
    'SOURCE_STREAM_INVALID': 'Choose the video again.',

    'T4_AUTH': 'Check whether your subscription expired.',
    'T4_URL': 'Use HTTPS or a home network address.',
    'T4_PHONE_LOCAL_PATH': 'Scan to upload the file from your phone.',
    'T4_DUPLICATE': 'Remove duplicate sites from the configuration.',
    'T4_NO_SITES': 'No sites found. Check the subscription link.',
    'T4_SPIDER_UNAVAILABLE': 'Check this site in the T3 service.',
    'T4_LOCAL_UNAVAILABLE': 'Enable the extension and import again.',
    'T4_LOCAL_FAILED': 'Cannot open the site. Check its extension.',
    'T4_SPIDER_RESPONSE': 'T3 unavailable. Try again later.',
    'T4_CONFIG': 'Select a TVBox configuration with a site list.',
    'T4_REDIRECT': 'Enter the final site address.',
    'T4_LIMIT': 'Site response too large. Try another source.',
    'T4_TIMEOUT': 'Site request timed out. Please try again later.',
    'T4_NETWORK': 'Check the site address and connection.',
    'T4_LINES': 'Episodes differ. Try another playback source.',
    'T4_PLAY_UNSUPPORTED': 'Try another playback line.',
    'T4_MEDIA_ORIGIN': 'Cannot connect. Try another playback line.',
    'T4_HEADERS': 'Try another playback line.',
    'T4_CHANGED': 'List changed. Choose the episode again.',
    'T4_TOKEN_EXPIRED': 'Source updated. Choose the video again.',
    'SOURCE_HTTP_URL': 'Invalid address. Check the link.',
    'SOURCE_STREAM_CHANGED': 'Source or media file changed; return and select again.',
}


def localized_message(code):
    from .i18n import is_english
    if is_english() and code in MESSAGES_EN:
        return MESSAGES_EN[code]
    return MESSAGES.get(code)


def connection(
    url,
    remaining,
    *,
    invalid='SOURCE_HTTP_URL',
    unavailable='MEDIA_UNAVAILABLE',
    attempt=None,
    ssl_context=None,
    connect_cap=None,
    registered_server=False,
    media=False,
    public_only=False,
):
    """Both JSON and media connect to the vetted address, preserving TLS SNI."""
    check = media_endpoint if media else endpoint
    u = urlsplit(url if registered_server else check(url, invalid))
    if attempt is None:
        def _check():
            if remaining() <= 0:
                raise TimeoutError('HTTP deadline exceeded')
        attempt = AttemptHandle(check=_check, read_window=remaining())

    def validate_address(raw_addr):
        if registered_server:
            return  # Exact canonical URL of an explicitly registered server, checked before IO.
        ip = ipaddress.ip_address(raw_addr.split('%')[0])
        ip = getattr(ip, 'ipv4_mapped', None) or ip
        if ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise LibraryError(invalid)
        if public_only and not ip.is_global:
            raise LibraryError(invalid)
        if not media and u.scheme == 'http' and not ip.is_private:
            raise LibraryError('T4_URL')

    cls = HTTPSConnection if u.scheme == 'https' else HTTPConnection
    std_cls = _STD_HTTPS if u.scheme == 'https' else _STD_HTTP
    if cls is not std_cls:
        target = (u.path or '/') + ('?' + u.query if u.query else '')
        conn = cls(u.hostname, port=u.port, timeout=remaining())
        bind_connection(conn, attempt)
        return conn, target

    conn, target = open_connection(
        url,
        attempt,
        validate_address=validate_address,
        ssl_context=ssl_context,
        connect_cap=connect_cap,
    )
    orig_connect = conn.connect

    def connect_mapped():
        try:
            orig_connect()
        except LibraryError:
            raise
        except (AttemptCancelled, TimeoutError, socket.timeout):
            raise
        except OSError:
            raise LibraryError(unavailable) from None

    conn.connect = connect_mapped
    return conn, target


_DEFAULT_CONNECTION = connection


class Response:
    def __init__(self, reply):
        self.headers, self.status_code, self.reply = reply.headers, reply.status, reply
        for key in ('Content-Length', 'Content-Range', 'Content-Type', 'Content-Encoding', 'ETag'):
            if len(self.headers.get_all(key, [])) > 1:
                raise LibraryError('MEDIA_RANGE_INVALID')

    def iter_content(self, size):
        while True:
            chunk = self.reply.read1(size)
            if not chunk:
                return
            yield chunk


def _origin_key(url: str) -> tuple[str, str | None, int]:
    u = urlsplit(url)
    return u.scheme.lower(), (u.hostname or '').lower(), u.port or (443 if u.scheme.lower() == 'https' else 80)


def _strip_redirect_headers(headers: dict, prev_url: str, next_url: str) -> dict:
    if _origin_key(prev_url) == _origin_key(next_url):
        return dict(headers)
    allowed = {'range', 'if-match', 'if-range', 'accept', 'accept-language',
               'accept-encoding', 'connection', 'user-agent'}
    return {k: v for k, v in headers.items() if k.lower() in allowed}


class Session:
    def __init__(self, *, ssl_context=None, max_redirects: int = 0, origin_policy=None,
                 registered_server_policy=None):
        self.cancelled = None
        self.ssl_context = ssl_context
        self.max_redirects = max_redirects
        self.origin_policy = origin_policy
        self.registered_server_policy = registered_server_policy

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass  # Connections belong to individual bounded responses, never pooled.

    @contextmanager
    def get(
        self,
        url,
        *,
        headers,
        stream,
        allow_redirects,
        timeout,
        deadline=None,
        cancelled=None,
        max_redirects=None,
        origin_policy=None,
        sequential=False,
    ):
        if not stream or allow_redirects:
            raise LibraryError('MEDIA_RANGE_INVALID')
        allowed_hops = self.max_redirects if max_redirects is None else int(max_redirects)
        connect_cap, read_window = timeout if isinstance(timeout, tuple) else (timeout, timeout)
        active_cancel = cancelled or self.cancelled
        active_origin_policy = origin_policy if origin_policy is not None else self.origin_policy
        overall_deadline = deadline if deadline is not None else (time.monotonic() + connect_cap + read_window)
        cur_url = url
        cur_headers = dict(headers)
        visited = {cur_url}

        for hop in range(allowed_hops + 1):
            registered_server = bool(self.registered_server_policy and self.registered_server_policy(cur_url))
            public_only = _origin_key(url) != _origin_key(cur_url)
            if active_origin_policy is not None:
                public_only |= active_origin_policy(cur_url) is True
            if not registered_server:
                media_endpoint(cur_url, public_only=public_only)
            hop_conn = None
            try:
                with AttemptHandle(
                    deadline=overall_deadline,
                    cancelled=active_cancel,
                    read_window=read_window if deadline is None else None,
                ) as attempt:
                    if connection is _DEFAULT_CONNECTION:
                        hop_conn, target = connection(
                            cur_url,
                            lambda: attempt.remaining(connect_cap),
                            attempt=attempt,
                            ssl_context=self.ssl_context,
                            connect_cap=connect_cap,
                            registered_server=registered_server, media=True, public_only=public_only,
                        )
                    else:
                        hop_conn, target = connection(cur_url, lambda: attempt.remaining(connect_cap))
                        bind_connection(hop_conn, attempt)
                    hop_conn.request('GET', target, headers=cur_headers)
                    with header_phase(attempt, read_window if deadline is None else None):
                        reply = hop_conn.getresponse()
                    if reply.status in (301, 302, 303, 307, 308) and allowed_hops > 0:
                        loc = reply.getheader('Location', '')
                        reply.close()
                        hop_conn.close()
                        hop_conn = None
                        if hop >= allowed_hops or not loc or any(ord(c) < 32 or ord(c) == 127 for c in loc):
                            raise LibraryError('MEDIA_REDIRECT')
                        next_url = urljoin(cur_url, loc.strip())
                        if next_url in visited:
                            raise LibraryError('MEDIA_REDIRECT')
                        next_url = media_endpoint(next_url)
                        if _origin_key(next_url) != _origin_key(cur_url):
                            media_endpoint(next_url, public_only=True)
                        cur_headers = _strip_redirect_headers(cur_headers, cur_url, next_url)
                        cur_url = next_url
                        visited.add(cur_url)
                        continue
                    with reply:
                        if sequential and deadline is None and reply.status in (200, 206):
                            # Bounded headers and connect, then the ordinary per-read idle timeout.
                            attempt.deadline = time.monotonic() + 86400
                        resp = Response(reply)
                        resp.final_url = cur_url
                        resp.final_headers = cur_headers
                        yield resp
                        attempt.finish()
                        return
            except LibraryError:
                raise
            except (AttemptCancelled, TimeoutError, socket.timeout):
                raise LibraryError('MEDIA_TIMEOUT') from None
            except (HTTPException, OSError, UnicodeError):
                raise LibraryError('MEDIA_UNAVAILABLE') from None
            finally:
                if hop_conn is not None:
                    hop_conn.close()
        raise LibraryError('MEDIA_REDIRECT')


def evidence(response, *, require_etag=True, sequential=False):
    status = response.status_code
    if status in (401, 403):
        raise LibraryError('MEDIA_AUTH')
    if 300 <= status < 400:
        raise LibraryError('MEDIA_REDIRECT')
    if status == 416 or status == 200 and not sequential:
        raise LibraryError('MEDIA_RANGE_UNSUPPORTED')
    if status != (200 if sequential else 206):
        raise LibraryError('MEDIA_UNAVAILABLE')
    media = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
    if not (media.startswith(('audio/', 'video/')) or media in (
            'application/octet-stream', 'application/x-iso9660-image', 'application/x-matroska')):
        raise LibraryError('MEDIA_TYPE_UNSUPPORTED')
    if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
        raise LibraryError('MEDIA_RANGE_INVALID')
    tag = response.headers.get('ETag', '')
    if require_etag and not re.fullmatch(r'"[!#-~]{1,128}"', tag):
        raise LibraryError('MEDIA_IDENTITY_UNVERIFIED')
    return tag


def content_fingerprint(url, size, etag):
    """Opaque observed-resource identity; weak validators never authorize resume."""
    if (type(url) is not str or type(size) is not int or not 0 < size < 2**63
            or type(etag) is not str or not re.fullmatch(r'"[!#-~]{1,128}"', etag)):
        return ''
    from hashlib import sha256
    import json
    return sha256(json.dumps([url, size, etag], ensure_ascii=True,
                             separators=(',', ':')).encode()).hexdigest()


def probe_evidence(reply, *, require_etag=True):
    tag = evidence(reply, require_etag=require_etag)
    match = re.fullmatch(r'bytes 0-0/([1-9][0-9]{0,18})', reply.headers.get('Content-Range', ''))
    if not match or int(match[1]) >= 2**63 or reply.headers.get('Content-Length', '1') != '1':
        raise LibraryError('MEDIA_RANGE_INVALID')
    chunks = iter(reply.iter_content(2))
    if len(next(chunks, b'')) != 1 or next(chunks, b''):
        raise LibraryError('MEDIA_RANGE_INVALID')
    return int(match[1]), tag


def probe(url, headers, session_factory=Session, *, deadline=None, cancelled=None):
    probe_deadline = deadline if deadline is not None else (time.monotonic() + 7.0)
    req_headers = dict(headers, Range='bytes=0-0', **{'Accept-Encoding': 'identity', 'Connection': 'close'})
    with session_factory() as session:
        kwargs = dict(headers=req_headers, stream=True, allow_redirects=False, timeout=(3, 4))
        if isinstance(session, Session):
            kwargs.update(deadline=probe_deadline, cancelled=cancelled)
        with session.get(url, **kwargs) as reply:
            return probe_evidence(reply)


def sequential_evidence(reply):
    tag = evidence(reply, require_etag=False, sequential=True)
    length = reply.headers.get('Content-Length')
    if (reply.headers.get('Content-Range') or length is not None and
            (not re.fullmatch('[1-9][0-9]{0,18}', length) or int(length) >= 2**63
             or reply.headers.get('Transfer-Encoding'))):
        raise LibraryError('MEDIA_RANGE_INVALID')
    return int(length or 0), tag


def probe_stream(
    url,
    headers,
    session_factory=Session,
    *,
    max_redirects=3,
    deadline=None,
    cancelled=None,
    origin_policy=None,
):
    """Probe finite Range media with controlled <=3-hop redirect and strong_etag vs weak_session classification."""
    probe_deadline = deadline if deadline is not None else (time.monotonic() + 9.0)
    req_headers = dict(headers, Range='bytes=0-0', **{'Accept-Encoding': 'identity', 'Connection': 'close'})
    with session_factory() as session:
        kwargs = dict(headers=req_headers, stream=True, allow_redirects=False, timeout=(3, 5))
        if isinstance(session, Session):
            kwargs.update(
                deadline=probe_deadline,
                cancelled=cancelled,
                max_redirects=max_redirects,
                origin_policy=origin_policy,
            )
        elif origin_policy is not None:
            origin_policy(url)
        with session.get(url, **kwargs) as reply:
            mime = reply.headers.get('Content-Type', '').partition(';')[0].strip().lower()
            if reply.status_code in (200, 206) and (mime in (
                    'application/vnd.apple.mpegurl', 'application/x-mpegurl', 'audio/x-mpegurl', 'audio/mpegurl')
                    or urlsplit(getattr(reply, 'final_url', url)).path.lower().endswith('.m3u8')):
                return {'identity_mode': 'vod_playlist'}
            sequential = reply.status_code == 200
            if sequential:
                size, raw_tag = sequential_evidence(reply)
                if not next(iter(reply.iter_content(1)), b''):
                    raise LibraryError('MEDIA_UNAVAILABLE')
            else:
                size, raw_tag = probe_evidence(reply, require_etag=False)
            strong = bool(raw_tag and re.fullmatch(r'"[!#-~]{1,128}"', raw_tag))
            return {
                'size': size,
                'sequential': sequential,
                'etag': raw_tag if strong else '',
                'mime': mime,
                'identity_mode': 'strong_etag' if strong else 'weak_session',
                'final_url': getattr(reply, 'final_url', url),
            }
