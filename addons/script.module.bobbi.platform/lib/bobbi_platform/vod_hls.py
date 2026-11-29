"""Serve a selected finite T4 HLS edition through the profile's existing media policy."""
from http.server import BaseHTTPRequestHandler
from threading import BoundedSemaphore, Lock, Thread
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
import re
import time

from bobbi_core.library_contract import LibraryError
from bobbi_core.share_stream import LimitedHTTPServer
from bobbi_core.source_endpoint import endpoint
from .source_media_http import _strip_redirect_headers

MAX_INDEX = 1024 * 1024
MAX_SEGMENT = 64 * 1024 * 1024


def media_index(raw, base, origin):
    """An immutable VOD index. Never give Kodi an upstream URL or unknown directive."""
    if len(raw) > MAX_INDEX:
        raise LibraryError('T4_LIMIT')
    try:
        lines = raw.decode('utf-8-sig').splitlines()
    except UnicodeError:
        raise LibraryError('HLS_VOD_UNSUPPORTED') from None
    if not lines or lines[0].strip() != '#EXTM3U' or len(lines) > 16000:
        raise LibraryError('HLS_VOD_UNSUPPORTED')
    out, objects, checked = ['#EXTM3U'], [], set()
    ended = pending = False
    segments = 0
    def object_path(value, ext):
        target = endpoint(urljoin(base, value), 'T4_URL')
        if base.startswith('https:') and not target.startswith('https:'):
            raise LibraryError('T4_URL')
        u = urlsplit(target)
        if (u.scheme,u.netloc) not in checked:
            origin(target)
            checked.add((u.scheme,u.netloc))
        objects.append(target)
        return 'part-%d.%s' % (len(objects)-1, ext)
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
        elif match:=re.fullmatch(r'#EXT-X-MAP:URI="([^"]+)"',line):
            out.append('#EXT-X-MAP:URI="'+object_path(match[1],'mp4')+'"')
        elif line=='#EXT-X-ENDLIST' and not pending:
            ended=True;out.append(line)
        else:
            raise LibraryError('HLS_VOD_UNSUPPORTED')
    if not ended or not 0 < segments <= 5000:
        raise LibraryError('HLS_VOD_UNSUPPORTED')
    return ('\n'.join(out)+'\n').encode(), tuple(objects)


class VodHls:
    def __init__(self, sessions):
        self.sessions=sessions
        self.lock=Lock();self.slots=BoundedSemaphore(4)
        self.active={};self.closed=False
        self.server=LimitedHTTPServer(('127.0.0.1',0),_Handler)
        self.server.owner=self
        self.thread=Thread(target=self.server.serve_forever,kwargs={'poll_interval':.1},daemon=True)
        self.thread.start()

    def report(self, phase):
        pass  # Source URLs never enter logs.

    def open(self,url,headers,policy):
        with self.sessions() as session, session.get(url,headers=dict(headers,**{'Accept-Encoding':'identity'}),
                stream=True,allow_redirects=False,timeout=(5,8),max_redirects=3,origin_policy=policy) as res:
            if res.status_code!=200:
                raise LibraryError('MEDIA_AUTH' if res.status_code in (401,403) else 'MEDIA_UNAVAILABLE')
            raw=bytearray()
            for block in res.iter_content(32768):
                if len(raw)+len(block)>MAX_INDEX:raise LibraryError('T4_LIMIT')
                raw.extend(block)
            base=res.final_url
        index,objects=media_index(raw,base,policy)
        token=uuid4().hex
        policy(base)
        with self.lock:
            if self.closed:raise LibraryError('SOURCE_STREAM_CHANGED')
            # The current episode and a Kodi-prefetched successor may overlap.
            if len(self.active)>=3:self.active.pop(next(iter(self.active)))
            self.active[token]=(index,objects,policy,base,_strip_redirect_headers(headers,url,base))
        return {'url':'http://127.0.0.1:%d/stream/%s/video.m3u8'%(self.server.server_port,token),
                'identity_mode':'vod_playlist'}

    def close(self):
        with self.lock:self.closed=True;self.active.clear()
        self.server.shutdown();self.server.server_close();self.thread.join(2)


class _Handler(BaseHTTPRequestHandler):
    timeout=8
    def log_message(self,*_):pass
    def do_HEAD(self):self._serve(False)
    def do_GET(self):self._serve(True)

    def _serve(self,body):
        owner=self.server.owner
        p=re.fullmatch(r'/stream/([a-f0-9]{32})/(video\.m3u8|part-([0-9]{1,5})\.(ts|mp4|m4s))',self.path)
        if not p or self.headers.get('Host')!='127.0.0.1:%d'%self.server.server_port:
            self.send_error(404);return
        with owner.lock:entry=owner.active.get(p[1])
        if entry is None:self.send_error(404);return
        index,objects,policy,base,headers=entry
        sent=False
        try:
            policy(base)
            if p[2]=='video.m3u8':
                self.send_response(200);self.send_header('Content-Type','application/vnd.apple.mpegurl')
                self.send_header('Content-Length',str(len(index)));self.end_headers();sent=True
                if body:self.wfile.write(index)
                return
            n=int(p[3])
            if n>=len(objects):self.send_error(404);return
            u=objects[n];req=_strip_redirect_headers(headers,base,u)
            req['Accept-Encoding']='identity'
            rng=self.headers.get('Range')
            if rng:
                if not re.fullmatch(r'bytes=[0-9]{1,12}-[0-9]{0,12}',rng):
                    self.send_error(416);return
                req['Range']=rng
            with owner.sessions() as session,session.get(u,headers=req,stream=True,allow_redirects=False,
                    timeout=(5,8),max_redirects=3,origin_policy=policy,cancelled=lambda:owner.closed) as res:
                if res.status_code not in (200,206) or res.headers.get('Content-Encoding','identity')!='identity':
                    self.send_error(502);return
                size=res.headers.get('Content-Length')
                if size is not None and (not re.fullmatch('[0-9]{1,9}',size) or int(size)>MAX_SEGMENT):
                    self.send_error(502);return
                cr=res.headers.get('Content-Range','')
                if res.status_code==206 and (not rng or not re.fullmatch(r'bytes [0-9]{1,12}-[0-9]{1,12}/[0-9]{1,12}',cr)):
                    self.send_error(502);return
                self.send_response(res.status_code)
                self.send_header('Content-Type','video/mp2t' if p[4]=='ts' else 'video/mp4')
                if size is not None:self.send_header('Content-Length',size)
                if res.status_code==206:self.send_header('Content-Range',cr)
                self.end_headers();sent=True
                if body:
                    count=0;then=time.monotonic()
                    for block in res.iter_content(64*1024):
                        count+=len(block)
                        if count>MAX_SEGMENT or owner.closed:break
                        if time.monotonic()-then>=1:
                            policy(u);then=time.monotonic()
                        self.wfile.write(block)
        except (LibraryError,OSError,ValueError,RuntimeError):
            if not sent:
                try:self.send_error(502)
                except OSError:pass
