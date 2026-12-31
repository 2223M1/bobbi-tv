"""Serve a selected finite T4 HLS edition through the existing profile media policy."""
from threading import Lock
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
import re
import time

from bobbi_core.library_contract import LibraryError
from bobbi_core.share_stream import MediaGateway
from bobbi_core.source_endpoint import media_endpoint
from .source_media_http import _origin_key, _strip_redirect_headers

MAX_INDEX = 1024 * 1024
MAX_SEGMENT = 64 * 1024 * 1024


def _media_target(base, value):
    target = urljoin(base, value)
    return media_endpoint(target, 'T4_URL', public_only=_origin_key(base) != _origin_key(target))


def _attributes(line):
    # Quoted strings may contain commas, including in signed URIs and CODECS.
    attrs = {}
    value = line.partition(':')[2]
    while value:
        match = re.match(r'([A-Z0-9-]+)=("[^"\x00-\x1f]*"|[a-zA-Z0-9.+-]+)(?:,|$)', value)
        if not match or match[1] in attrs:
            raise LibraryError('HLS_VOD_UNSUPPORTED')
        attrs[match[1]] = match[2]
        value = value[match.end():]
    return attrs


def _master(lines, base, origin):
    """Retain adaptive choices and alternate audio, replacing every playlist URL."""
    out, routes = ['#EXTM3U'], {}
    def variant(value):
        if len(routes) >= 64:
            raise LibraryError('T4_LIMIT')
        target = _media_target(base, value)
        origin(target)
        name = f'variant-{len(routes)}/video.m3u8'
        routes[name] = target
        return name

    pending = False
    streams = 0
    for raw in lines[1:]:
        line = raw.strip()
        if not line or line.startswith('#') and not line.startswith('#EXT'):
            continue
        if len(line) > 8192 or any(ord(c) < 32 for c in line):
            raise LibraryError('HLS_VOD_UNSUPPORTED')
        if pending and not line.startswith('#'):
            out.append(variant(line))
            pending = False
            streams += 1
        elif line.startswith(('#EXT-X-STREAM-INF:', '#EXT-X-MEDIA:')) and not pending:
            attrs = _attributes(line)
            pending = line.startswith('#EXT-X-STREAM-INF:')
            if pending and not re.fullmatch('[0-9]{1,12}', attrs.get('BANDWIDTH', '')):
                raise LibraryError('HLS_VOD_UNSUPPORTED')
            if 'URI' in attrs:
                uri = attrs['URI']
                if pending or not uri.startswith('"') or len(uri) < 3:
                    raise LibraryError('HLS_VOD_UNSUPPORTED')
                attrs['URI'] = '"' + variant(uri[1:-1]) + '"'
            keep = {'BANDWIDTH','AVERAGE-BANDWIDTH','RESOLUTION','FRAME-RATE','CODECS','AUDIO',
                    'VIDEO','SUBTITLES','CLOSED-CAPTIONS','TYPE','NAME','GROUP-ID','LANGUAGE',
                    'AUTOSELECT','DEFAULT','FORCED','CHANNELS','URI','VIDEO-RANGE'}
            out.append(line.partition(':')[0] + ':' + ','.join(
                f'{k}={v}' for k,v in attrs.items() if k in keep and (k == 'URI' or '://' not in v)))
        elif line == '#EXT-X-INDEPENDENT-SEGMENTS' or re.fullmatch(r'#EXT-X-VERSION:\d{1,3}', line):
            out.append(line)
        else:
            raise LibraryError('HLS_VOD_UNSUPPORTED')
    if not streams or pending:
        raise LibraryError('HLS_VOD_UNSUPPORTED')
    return ('\n'.join(out)+'\n').encode(), routes


def media_index(raw, base, origin, *, allow_master=True):
    """An immutable VOD index. Never give Kodi an upstream URL or unknown directive."""
    if len(raw) > MAX_INDEX:
        raise LibraryError('T4_LIMIT')
    try:
        lines = raw.decode('utf-8-sig').splitlines()
    except UnicodeError:
        raise LibraryError('HLS_VOD_UNSUPPORTED') from None
    if not lines or lines[0].strip() != '#EXTM3U' or len(lines) > 16000:
        raise LibraryError('HLS_VOD_UNSUPPORTED')
    if allow_master and any(line.strip().startswith('#EXT-X-STREAM-INF:') for line in lines):
        return _master(lines, base, origin)
    out, objects, checked = ['#EXTM3U'], {}, set()
    ended = pending = False
    segments = 0
    def object_path(value, ext):
        target = _media_target(base, value)
        u = urlsplit(target)
        if (u.scheme,u.netloc) not in checked:
            origin(target)
            checked.add((u.scheme,u.netloc))
        name = f'part-{len(objects)}.{ext}'
        objects[name] = target
        return name
    for raw_line in lines[1:]:
        line = raw_line.strip()
        if not line or (line.startswith('#') and not line.startswith('#EXT')):
            continue
        if ended or len(line)>8192 or any(ord(c)<32 for c in line):
            raise LibraryError('HLS_VOD_UNSUPPORTED')
        if line.startswith('#EXTINF:'):
            duration=line[8:].partition(',')[0]
            if pending or not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,9})?',duration) or not 0<float(duration)<=86400:
                raise LibraryError('HLS_VOD_UNSUPPORTED')
            out.append('#EXTINF:'+duration+',');pending=True
        elif not line.startswith('#') and pending:
            out.append(object_path(line,'m4s' if urlsplit(line).path.lower().endswith(('.m4s','.mp4')) else 'ts'))
            segments+=1;pending=False
        elif re.fullmatch(r'#EXT-X-(?:VERSION|TARGETDURATION|MEDIA-SEQUENCE|DISCONTINUITY-SEQUENCE):[0-9]{1,12}',line) or line in (
                '#EXT-X-INDEPENDENT-SEGMENTS','#EXT-X-DISCONTINUITY','#EXT-X-PLAYLIST-TYPE:VOD','#EXT-X-KEY:METHOD=NONE'):
            out.append(line)
        elif line.startswith('#EXT-X-KEY:') and not pending:
            attrs = _attributes(line)
            uri = attrs.get('URI', '')
            iv = attrs.get('IV', '')
            if (attrs.get('METHOD') != 'AES-128' or not uri.startswith('"') or len(uri) < 3
                    or attrs.get('KEYFORMAT', '"identity"') != '"identity"'
                    or iv and not re.fullmatch('0[xX][a-fA-F0-9]{1,32}', iv)):
                raise LibraryError('HLS_VOD_UNSUPPORTED')
            out.append('#EXT-X-KEY:METHOD=AES-128,URI="' + object_path(uri[1:-1], 'key')
                       + '"' + (',IV=' + iv if iv else ''))
        elif match:=re.fullmatch(r'#EXT-X-MAP:URI="([^"]+)"',line):
            out.append('#EXT-X-MAP:URI="'+object_path(match[1],'mp4')+'"')
        elif line=='#EXT-X-ENDLIST' and not pending:
            ended=True;out.append(line)
        else:
            raise LibraryError('HLS_VOD_UNSUPPORTED')
    if not ended or not 0 < segments <= 5000:
        raise LibraryError('HLS_VOD_UNSUPPORTED')
    return ('\n'.join(out)+'\n').encode(), objects


class VodHls:
    max_connections = 4
    write_timeout = 8

    def __init__(self, sessions, *, gateway=None):
        self.sessions = sessions
        self.lock = Lock()
        self.active, self.closed = {}, False
        self.gateway = gateway or MediaGateway()
        self.server = self.gateway.attach(self, self.serve)

    def _read(self, url, headers, policy, *, allow_master):
        request = {**headers, 'Accept-Encoding': 'identity'}
        with self.sessions() as session, session.get(url, headers=request, stream=True, allow_redirects=False,
                timeout=(5, 8), max_redirects=3, origin_policy=policy) as res:
            if res.status_code != 200:
                raise LibraryError('MEDIA_AUTH' if res.status_code in (401, 403) else 'MEDIA_UNAVAILABLE')
            raw = bytearray()
            for block in res.iter_content(32768):
                if len(raw) + len(block) > MAX_INDEX:
                    raise LibraryError('T4_LIMIT')
                raw.extend(block)
            base = res.final_url
            headers = getattr(res, 'final_headers', _strip_redirect_headers(headers, url, base))
        index, objects = media_index(raw, base, policy, allow_master=allow_master)
        return index, objects, base, headers

    def open(self, url, headers, policy, *, request_id=None):
        def checked(target):
            return policy(target) is True or _origin_key(url) != _origin_key(target)
        root = self._read(url, headers, checked, allow_master=True)
        token = uuid4().hex
        checked(root[2])
        with self.lock:
            if self.closed:
                raise LibraryError('SOURCE_STREAM_CHANGED')
            # The current episode and a Kodi-prefetched successor may overlap.
            if len(self.active) >= 3:
                self.active.pop(next(iter(self.active)))
            self.active[token] = root, checked, {}, request_id
            self.server.publish(self, self.active)
        return {'url': f'http://127.0.0.1:{self.server.server_port}/stream/{token}/video.m3u8',
                'identity_mode': 'vod_playlist'}

    def revoke(self, request_id):
        with self.lock:
            token = next((key for key, entry in self.active.items() if entry[-1] == request_id), None)
            if not token:
                return False
            del self.active[token]
            self.server.publish(self, self.active)
            return True

    def close(self):
        with self.lock:
            self.closed = True
            self.active.clear()
        self.gateway.detach(self)

    def serve(self, handler, head):
        _, _, token, name = handler.path.split('/', 3)
        with self.lock:
            entry = self.active.get(token)
        if entry is None:
            handler.send_error(404)
            return
        root, bound, variants, _ = entry

        def policy(target):
            if token not in self.active:
                raise LibraryError('SOURCE_STREAM_CHANGED')
            return bound(target)

        index, objects, base, headers = root
        sent = False
        try:
            policy(base)
            if '/' in name:
                folder, name = name.split('/', 1)
                key = folder + '/video.m3u8'
                u = objects.get(key)
                if not u:
                    handler.send_error(404)
                    return
                with self.lock:
                    variant = variants.get(key)
                if variant is None:
                    variant = self._read(u, _strip_redirect_headers(headers, base, u),
                                         policy, allow_master=False)
                    with self.lock:
                        if len(variants) >= 6 and key not in variants:
                            variants.pop(next(iter(variants)))
                        variant = variants.setdefault(key, variant)
                index, objects, base, headers = variant
                policy(base)
            if name == 'video.m3u8':
                handler.send_response(200)
                handler.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                handler.send_header('Content-Length', str(len(index)))
                handler.send_header('Connection', 'close')
                handler.end_headers()
                sent = True
                if not head:
                    handler.wfile.write(index)
                return
            u = objects.get(name)
            if u is None or '/' in name:
                handler.send_error(404)
                return
            req = _strip_redirect_headers(headers, base, u)
            req['Accept-Encoding'] = 'identity'
            rng = handler.headers.get('Range')
            if rng and not name.endswith('.key'):
                if not re.fullmatch(r'bytes=[0-9]{1,12}-[0-9]{0,12}', rng):
                    handler.send_error(416)
                    return
                req['Range'] = rng
            with self.sessions() as session, session.get(u, headers=req, stream=True, allow_redirects=False,
                    timeout=(5, 8), max_redirects=3, origin_policy=policy, cancelled=lambda: self.closed or token not in self.active) as res:
                if res.status_code not in (200, 206) or res.headers.get('Content-Encoding', 'identity') != 'identity':
                    handler.send_error(502)
                    return
                size = res.headers.get('Content-Length')
                if size is not None and (not re.fullmatch('[0-9]{1,9}', size) or int(size) > MAX_SEGMENT):
                    handler.send_error(502)
                    return
                cr = res.headers.get('Content-Range', '')
                if res.status_code == 206 and (not rng or not re.fullmatch(r'bytes [0-9]{1,12}-[0-9]{1,12}/[0-9]{1,12}', cr)):
                    handler.send_error(502)
                    return
                if name.endswith('.key'):
                    key_data = bytearray()
                    for block in res.iter_content(17):
                        key_data.extend(block)
                        if len(key_data) > 16:
                            break
                    if len(key_data) != 16 or res.status_code != 200:
                        handler.send_error(502)
                        return
                    policy(u)
                    handler.send_response(200)
                    handler.send_header('Content-Type', 'application/octet-stream')
                    handler.send_header('Cache-Control', 'no-store')
                    handler.send_header('Content-Length', '16')
                    handler.end_headers()
                    if not head:
                        handler.wfile.write(key_data)
                    return
                handler.send_response(res.status_code)
                handler.send_header('Content-Type', 'video/mp2t' if name.endswith('.ts') else 'video/mp4')
                if size is not None:
                    handler.send_header('Content-Length', size)
                if res.status_code == 206:
                    handler.send_header('Content-Range', cr)
                handler.send_header('Connection', 'close')
                handler.end_headers()
                sent = True
                if not head:
                    count, then = 0, time.monotonic()
                    for block in res.iter_content(64 * 1024):
                        count += len(block)
                        if count > MAX_SEGMENT or self.closed or token not in self.active:
                            break
                        if time.monotonic() - then >= 1:
                            policy(u)
                            then = time.monotonic()
                        handler.wfile.write(block)
        except (LibraryError, OSError, ValueError, RuntimeError):
            if not sent:
                handler.send_error(502)
