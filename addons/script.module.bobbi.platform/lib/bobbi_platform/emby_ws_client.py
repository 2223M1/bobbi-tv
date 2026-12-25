"""Bounded RFC 6455 WebSocket client framing and Emby directory invalidation hub.

Maintains independent per-(source_id, generation) directory invalidation
revisions via optional WebSocket hints plus bounded foreground fallback polling
(<=5s on live WS event, <=30s fallback without WS).
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import ssl
import struct
import sys
from threading import Event, Lock, Thread, current_thread
import time
from urllib.parse import urlencode, urlsplit

from bobbi_core.bounded_http import AttemptHandle, open_connection
from .pan_accounts import PanError

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
WS_MAX_CONTROL_BYTES = 125
WS_MAX_FRAME_BYTES = 65536
WS_MAX_MESSAGE_BYTES = 262144
WS_MAX_FRAGMENTS = 32


def _emby_attr(name: str, default):
    facade = sys.modules.get('bobbi_platform.emby_session')
    return getattr(facade, name, default) if facade is not None else default


def _load_client(root: Path, source_id: str, generation: str):
    facade = sys.modules.get('bobbi_platform.emby_session')
    if facade is None:
        from . import emby_session as facade
    return facade._load_emby_client(root, source_id, generation)


def ws_accept_digest(ws_key: str) -> str:
    digest = hashlib.sha1((ws_key + WS_GUID).encode('ascii')).digest()
    return base64.b64encode(digest).decode('ascii')


def _header_value(reply, name: str) -> str:
    hdrs = getattr(reply, 'headers', None)
    if hdrs is not None and hasattr(hdrs, 'get_all'):
        vals = hdrs.get_all(name)
        if vals:
            return ', '.join(str(v) for v in vals)
    if hdrs is not None and hasattr(hdrs, 'get'):
        for k in (name, name.lower(), name.title()):
            val = hdrs.get(k)
            if val is not None:
                return str(val)
        if hasattr(hdrs, 'items'):
            matched = [str(v) for k, v in hdrs.items() if str(k).lower() == name.lower()]
            if matched:
                return ', '.join(matched)
    getter = getattr(reply, 'getheader', None)
    if callable(getter):
        val = getter(name)
        if val is not None:
            return str(val)
    return ''


def verify_ws_handshake(reply, ws_key: str) -> bool:
    """Validate RFC 6455 client opening handshake HTTP 101 + Upgrade + Connection + Sec-WebSocket-Accept."""
    if getattr(reply, 'status', None) != 101:
        return False
    upgrade_tokens = [t.strip().lower() for t in _header_value(reply, 'Upgrade').split(',') if t.strip()]
    if 'websocket' not in upgrade_tokens:
        return False
    conn_tokens = [t.strip().lower() for t in _header_value(reply, 'Connection').split(',') if t.strip()]
    if 'upgrade' not in conn_tokens:
        return False
    accept_raw = _header_value(reply, 'Sec-WebSocket-Accept')
    accept_parts = [p.strip() for p in accept_raw.split(',') if p.strip()]
    if len(accept_parts) != 1 or accept_parts[0] != ws_accept_digest(ws_key):
        return False
    return True


def build_ws_client_frame(opcode: int, payload: bytes = b'', *, mask_key: bytes | None = None) -> bytes:
    """Construct a mandatory client-masked RFC 6455 frame."""
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError('WS payload must be bytes')
    plen = len(payload)
    if (opcode & 0x08) and plen > WS_MAX_CONTROL_BYTES:
        raise ValueError('WS control frame payload exceeds 125 bytes')
    if plen > WS_MAX_FRAME_BYTES:
        raise ValueError('WS client frame payload exceeds limit')
    b0 = 0x80 | (opcode & 0x0F)
    mkey = bytes(mask_key) if (isinstance(mask_key, (bytes, bytearray)) and len(mask_key) == 4) else os.urandom(4)
    if plen < 126:
        header = bytes([b0, 0x80 | plen])
    else:
        header = bytes([b0, 0x80 | 126]) + struct.pack('!H', plen)
    masked = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
    return header + mkey + masked


def _is_valid_close_code(code: int) -> bool:
    if 1000 <= code <= 1014:
        return code not in (1004, 1005, 1006)
    return 3000 <= code <= 4999


class _WSProtocolError(Exception):
    def __init__(self, close_code: int = 1002, reason: str = ''):
        super().__init__(reason)
        self.close_code = close_code


class _WSFrameStream:
    """Bounded RFC 6455 client frame & multi-frame UTF-8 text message decoder."""

    def __init__(self):
        self.buf = bytearray()
        self.frag_buf: bytearray | None = None
        self.frag_count: int = 0

    def feed(self, chunk: bytes) -> list[tuple[str, bytes | str]]:
        """Return ordered actions: ('text', str), ('pong', bytes), ('close', bytes)."""
        if chunk:
            self.buf.extend(chunk)
            if len(self.buf) > WS_MAX_FRAME_BYTES + 16:
                # Guard against a single unparsed oversized header+body accumulation
                b1 = self.buf[1] if len(self.buf) >= 2 else 0
                plen_hint = b1 & 0x7F
                if plen_hint in (126, 127) and len(self.buf) > WS_MAX_FRAME_BYTES + 14:
                    raise _WSProtocolError(1009, 'frame_buffer_exceeded')
        events: list[tuple[str, bytes | str]] = []
        while len(self.buf) >= 2:
            b0, b1 = self.buf[0], self.buf[1]
            fin = (b0 & 0x80) != 0
            rsv = b0 & 0x70
            if rsv != 0:
                raise _WSProtocolError(1002, 'nonzero_rsv')
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            if masked:
                # RFC 6455 5.1: only client-to-server frames carry masks.
                raise _WSProtocolError(1002, 'masked_server_frame')
            plen = b1 & 0x7F
            idx = 2
            if plen == 126:
                if len(self.buf) < 4:
                    break
                plen = struct.unpack('!H', self.buf[2:4])[0]
                if plen < 126:
                    raise _WSProtocolError(1002, 'nonminimal_length_16')
                idx = 4
            elif plen == 127:
                if len(self.buf) < 10:
                    break
                if (self.buf[2] & 0x80) != 0:
                    raise _WSProtocolError(1002, 'negative_length_64')
                plen = struct.unpack('!Q', self.buf[2:10])[0]
                if plen < 65536:
                    raise _WSProtocolError(1002, 'nonminimal_length_64')
                idx = 10

            is_control = (opcode & 0x08) != 0
            if is_control:
                if opcode not in (0x8, 0x9, 0xA) or not fin or plen > WS_MAX_CONTROL_BYTES:
                    raise _WSProtocolError(1002, 'invalid_control_frame')
            else:
                if opcode == 0x2:
                    raise _WSProtocolError(1003, 'binary_unsupported')
                if opcode not in (0x0, 0x1):
                    raise _WSProtocolError(1002, 'invalid_data_opcode')
                if plen > WS_MAX_FRAME_BYTES:
                    raise _WSProtocolError(1009, 'frame_too_large')

            total_frame_len = idx + plen
            if len(self.buf) < total_frame_len:
                break

            payload = bytes(self.buf[idx:total_frame_len])
            del self.buf[:total_frame_len]

            if opcode == 0x9:
                events.append(('pong', payload))
                continue
            if opcode == 0xA:
                events.append(('pong_ack', payload))
                continue
            if opcode == 0x8:
                if len(payload) == 1:
                    raise _WSProtocolError(1002, 'invalid_close_payload')
                if len(payload) >= 2:
                    code = struct.unpack('!H', payload[:2])[0]
                    if not _is_valid_close_code(code):
                        raise _WSProtocolError(1002, 'invalid_close_code')
                    try:
                        payload[2:].decode('utf-8')
                    except UnicodeDecodeError as exc:
                        raise _WSProtocolError(1007, 'invalid_close_utf8') from exc
                    events.append(('close', struct.pack('!H', code)))
                else:
                    events.append(('close', struct.pack('!H', 1000)))
                return events

            if opcode == 0x1:
                if self.frag_buf is not None:
                    raise _WSProtocolError(1002, 'interleaved_data_frame')
                if fin:
                    try:
                        text = payload.decode('utf-8')
                    except UnicodeDecodeError as exc:
                        raise _WSProtocolError(1007, 'invalid_utf8') from exc
                    events.append(('text', text))
                else:
                    if len(payload) > WS_MAX_MESSAGE_BYTES:
                        raise _WSProtocolError(1009, 'message_too_large')
                    self.frag_buf = bytearray(payload)
                    self.frag_count = 1
            elif opcode == 0x0:
                if self.frag_buf is None:
                    raise _WSProtocolError(1002, 'unexpected_continuation')
                self.frag_count += 1
                if self.frag_count > WS_MAX_FRAGMENTS or (len(self.frag_buf) + len(payload)) > WS_MAX_MESSAGE_BYTES:
                    raise _WSProtocolError(1009, 'fragmented_message_too_large')
                self.frag_buf.extend(payload)
                if fin:
                    raw_msg = bytes(self.frag_buf)
                    self.frag_buf = None
                    self.frag_count = 0
                    try:
                        text = raw_msg.decode('utf-8')
                    except UnicodeDecodeError as exc:
                        raise _WSProtocolError(1007, 'invalid_utf8') from exc
                    events.append(('text', text))
        return events


def _ws_send_frame(raw_sock, frame: bytes, stop_ev: Event, global_stop: Event) -> bool:
    deadline = time.monotonic() + 1.5
    view = memoryview(frame)
    sent = 0
    try:
        while sent < len(view):
            if stop_ev.is_set() or global_stop.is_set():
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            try:
                n = raw_sock.send(view[sent:])
            except (BlockingIOError, ssl.SSLWantWriteError):
                select.select([], [raw_sock], [raw_sock], min(0.05, rem))
                continue
            except ssl.SSLWantReadError:
                select.select([raw_sock], [], [raw_sock], min(0.05, rem))
                continue
            except OSError:
                return False
            if n <= 0:
                return False
            sent += n
        return True
    finally:
        view.release()


def _close_ws_resources(holder: dict) -> None:
    attempt = holder.get('attempt')
    if attempt is not None and hasattr(attempt, 'abort'):
        try:
            attempt.abort()
        except Exception:
            pass
    reply = holder.get('reply')
    if reply is not None:
        try:
            reply.close()
        except Exception:
            pass
    conn = holder.get('conn')
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    sock = holder.get('sock')
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass


class EmbyInvalidationHub:
    """Per-(source_id, generation) directory invalidation tracker with optional WS + bounded poll."""

    WS_REFRESH_BUDGET_SECONDS = 5.0
    POLL_INTERVAL_SECONDS = 25.0
    POLL_READ_BUDGET_SECONDS = 5.0
    WS_IDLE_PING_SECONDS = 60.0
    WS_IDLE_PONG_TIMEOUT_SECONDS = 15.0

    def __init__(self, root: Path, *, clock=time.monotonic):
        self.root = Path(root)
        self.clock = clock
        self._lock = Lock()
        self._states: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self._stop = Event()
        self._ws_workers: dict[tuple[str, str], tuple[Event, Thread, dict]] = {}

    def _entry(self, source_id: str, generation: str) -> dict:
        key = (source_id, generation)
        st = self._states.get(key)
        if st is None:
            st = {
                'revision': 1,
                'last_event_at': None,
                'last_confirmed_at': None,
                'sync_state': 'idle',
                'auth_state': 'OK',
                'changed_items': OrderedDict(),
                'ws_connected': False,
                'ws_failures': 0,
                'next_ws_at': 0.0,
            }
            self._states[key] = st
            while len(self._states) > 16:
                old_key, _ = self._states.popitem(last=False)
                # A cancelled worker still owns its in-flight connection until
                # its finally block exits. Keep it visible to close()/Host.
                wk = self._ws_workers.get(old_key)
                if wk is not None:
                    wk[0].set()
        else:
            self._states.move_to_end(key)
        return st

    def mark_auth_state(self, source_id: str, generation: str, state: str) -> int:
        wk_to_stop = None
        with self._lock:
            st = self._entry(source_id, generation)
            st['auth_state'] = state
            st['sync_state'] = 'auth_required' if state == 'AUTH_REQUIRED' else st['sync_state']
            st['revision'] += 1
            if state == 'AUTH_REQUIRED':
                wk_to_stop = self._ws_workers.get((source_id, generation))
                if wk_to_stop is not None:
                    wk_to_stop[0].set()
            rev = st['revision']
        if wk_to_stop is not None:
            _close_ws_resources(wk_to_stop[2])
        return rev

    def auth_state(self, source_id: str, generation: str) -> str:
        with self._lock:
            st = self._states.get((source_id, generation))
            return st['auth_state'] if st else 'OK'

    def notify_event(self, source_id: str, generation: str, *, item_ids=(), kind: str = 'UserDataChanged') -> int:
        now = self.clock()
        with self._lock:
            st = self._entry(source_id, generation)
            st['revision'] += 1
            st['last_event_at'] = now
            st['sync_state'] = 'dirty'
            for iid in item_ids[:32]:
                if isinstance(iid, str) and iid:
                    st['changed_items'][iid] = (kind, now)
                    st['changed_items'].move_to_end(iid)
                    while len(st['changed_items']) > 128:
                        st['changed_items'].popitem(last=False)
            return st['revision']

    def mark_confirmed(self, source_id: str, generation: str, *, offline: bool = False,
                       expected_revision: int | None = None) -> dict:
        now = self.clock()
        with self._lock:
            st = self._entry(source_id, generation)
            if expected_revision is not None and st['revision'] != expected_revision:
                return self._snapshot_locked(st)
            if offline:
                st['sync_state'] = 'offline'
            else:
                st['last_confirmed_at'] = now
                st['sync_state'] = 'synced'
            return self._snapshot_locked(st)

    def _snapshot_locked(self, st: dict) -> dict:
        """Project a captured state while the caller owns self._lock; no lock or IO."""
        return {
            'revision': st['revision'],
            'sync_state': st['sync_state'],
            'auth_state': st['auth_state'],
            'ws_connected': st['ws_connected'],
            'last_event_at': st['last_event_at'],
            'last_confirmed_at': st['last_confirmed_at'],
            'poll_interval_seconds': self.POLL_INTERVAL_SECONDS,
            'refresh_target_seconds': (
                self.WS_REFRESH_BUDGET_SECONDS if st['ws_connected']
                else self.POLL_INTERVAL_SECONDS + self.POLL_READ_BUDGET_SECONDS
            ),
        }

    def snapshot(self, source_id: str, generation: str) -> dict:
        with self._lock:
            return self._snapshot_locked(self._entry(source_id, generation))

    def poll_server_digest(self, source_id: str, generation: str, *, client_loader=None, force: bool = False) -> dict:
        """Bounded fallback server UserData/recent digest poll when WebSocket is unavailable (<=30s)."""
        now = self.clock()
        with self._lock:
            st = self._entry(source_id, generation)
            if self._stop.is_set() or st['auth_state'] == 'AUTH_REQUIRED':
                return self._snapshot_locked(st)
            if not force and st['ws_connected']:
                return self._snapshot_locked(st)
            last_poll = st.get('last_poll_at')
            if not force and last_poll is not None and (now - last_poll) < self.POLL_INTERVAL_SECONDS:
                return self._snapshot_locked(st)
            st['last_poll_at'] = now
        loader = client_loader or (lambda sid, gen: _load_client(self.root, sid, gen))
        try:
            client, _ = loader(source_id, generation)
            with client.session.budget(self.POLL_READ_BUDGET_SECONDS):
                client._identity(user_scoped_read=True)
                resume_rows, _ = client.page_rows('view:resume', 1, 10, display=True)
                recent_rows, _ = client.page_rows('view:recent', 1, 10, display=True)
        except PanError as exc:
            code = str(exc)
            if code == 'PAN_SERVER_UNAUTHORIZED':
                self.mark_auth_state(source_id, generation, 'AUTH_REQUIRED')
            elif code == 'PAN_SERVER_FORBIDDEN':
                self.mark_auth_state(source_id, generation, 'FORBIDDEN')
            else:
                self.mark_confirmed(source_id, generation, offline=True)
            return self.snapshot(source_id, generation)
        digest_payload = []
        for tag_kind, rows in (('resume', resume_rows), ('recent', recent_rows)):
            for r in rows[:10]:
                ud = r.get('UserData') if isinstance(r.get('UserData'), dict) else {}
                digest_payload.append((
                    tag_kind,
                    str(r.get('Id', '')),
                    str(r.get('Name', '')),
                    bool(ud.get('Played', False)),
                    int(ud.get('PlaybackPositionTicks') or 0),
                    bool(ud.get('IsFavorite', False)),
                ))
        digest = hashlib.sha256(json.dumps(digest_payload, separators=(',', ':')).encode('utf-8')).hexdigest()
        with self._lock:
            st = self._entry(source_id, generation)
            prev_digest = st.get('last_poll_digest')
            st['last_poll_digest'] = digest
            st['last_confirmed_at'] = now
            if prev_digest is not None and prev_digest != digest:
                st['revision'] += 1
                st['last_event_at'] = now
                st['sync_state'] = 'dirty'
            elif st['sync_state'] == 'offline':
                st['sync_state'] = 'synced'
            return self._snapshot_locked(st)

    def ingest_ws_message(self, source_id: str, generation: str, expected_user_id: str, raw_text: str) -> bool:
        """Validate and process one Emby WebSocket JSON frame as an invalidation hint only."""
        try:
            msg = json.loads(raw_text)
        except (ValueError, TypeError):
            return False
        if not isinstance(msg, dict):
            return False
        mtype = msg.get('MessageType')
        data = msg.get('Data')
        if mtype == 'UserDataChanged' and isinstance(data, dict):
            if data.get('UserId') and data.get('UserId') != expected_user_id:
                return False
            entries = data.get('UserDataList') if isinstance(data.get('UserDataList'), list) else []
            iids = [str(r.get('ItemId')) for r in entries[:32] if isinstance(r, dict) and r.get('ItemId')]
            self.notify_event(source_id, generation, item_ids=iids, kind='UserDataChanged')
            return True
        if mtype in ('LibraryChanged', 'SeriesTimerCreated', 'RefreshProgress'):
            iids = []
            if isinstance(data, dict):
                for field in ('ItemsAdded', 'ItemsUpdated', 'ItemsRemoved'):
                    vals = data.get(field)
                    if isinstance(vals, list):
                        iids.extend(str(v) for v in vals[:16] if isinstance(v, (str, int)))
            self.notify_event(source_id, generation, item_ids=iids, kind=str(mtype))
            return True
        return False

    def retain_ws_listeners(self, active: set[tuple[str, str]]) -> None:
        """Retire stale browse sockets; playback retains its own credential epoch."""
        with self._lock:
            stale = [entry for key, entry in self._ws_workers.items() if key not in active]
            for stop, _, _ in stale:
                stop.set()
        # Keep workers registered until their own finally blocks have exited.
        for _, _, holder in stale:
            _close_ws_resources(holder)

    def ensure_ws_listener(self, source_id: str, generation: str, *, connect_fn=None, force: bool = False) -> None:
        key = (source_id, generation)
        now = self.clock()
        with self._lock:
            if self._stop.is_set():
                return
            st = self._entry(source_id, generation)
            if st['auth_state'] == 'AUTH_REQUIRED':
                return
            existing = self._ws_workers.get(key)
            if existing is not None:
                if existing[1].is_alive():
                    return
                self._ws_workers.pop(key, None)
            if not force and connect_fn is None and now < st.get('next_ws_at', 0.0):
                return
            stop_ev = Event()
            holder: dict = {'attempt': None, 'conn': None, 'reply': None, 'sock': None}
            worker = Thread(
                target=self._ws_loop,
                args=(source_id, generation, stop_ev, holder, connect_fn),
                name=f'bobbi-emby-ws-{source_id[:8]}',
                daemon=True,
            )
            entry = (stop_ev, worker, holder)
            self._ws_workers[key] = entry
            worker.start()

    def _ws_loop(
        self,
        source_id: str,
        generation: str,
        stop_ev: Event,
        holder: dict,
        connect_fn=None,
    ) -> None:
        key = (source_id, generation)
        upgraded = False
        try:
            _, saved = _load_client(self.root, source_id, generation)
        except PanError as exc:
            if str(exc) == 'PAN_SERVER_UNAUTHORIZED':
                self.mark_auth_state(source_id, generation, 'AUTH_REQUIRED')
            with self._lock:
                st = self._states.get(key)
                if st is not None:
                    fails = int(st.get('ws_failures', 0)) + 1
                    st['ws_failures'] = fails
                    st['next_ws_at'] = self.clock() + min(25.0, float(2 ** min(fails - 1, 4)))
                cur = self._ws_workers.get(key)
                if cur is not None and cur[0] is stop_ev:
                    self._ws_workers.pop(key, None)
            return

        u = urlsplit(saved['location'])
        base_path = u.path.rstrip('/')
        ws_target = f'{base_path}/embywebsocket?{urlencode({"deviceId": "bobbitv-" + source_id[:16]})}'
        ws_url = f'{u.scheme}://{u.netloc}{ws_target}'
        ws_key = base64.b64encode(os.urandom(16)).decode('ascii')
        headers = {
            'Host': u.netloc,
            'Upgrade': 'websocket',
            'Connection': 'Upgrade',
            'Sec-WebSocket-Version': '13',
            'Sec-WebSocket-Key': ws_key,
            'X-Emby-Token': saved['token'],
            'User-Agent': 'Bobbi-MediaServer/1',
        }
        try:
            with AttemptHandle(
                deadline=time.monotonic() + 5.0,
                cancelled=lambda: stop_ev.is_set() or self._stop.is_set(),
            ) as attempt:
                holder['attempt'] = attempt
                if connect_fn is not None:
                    conn, target = connect_fn(ws_url, attempt)
                else:
                    conn_opener = _emby_attr('open_connection', open_connection)
                    conn, target = conn_opener(ws_url, attempt, connect_cap=4.0)
                holder['conn'] = conn
                conn.request('GET', target, headers=headers)
                reply = conn.getresponse()
                holder['reply'] = reply
                if reply.status == 401:
                    self.mark_auth_state(source_id, generation, 'AUTH_REQUIRED')
                    return
                if not verify_ws_handshake(reply, ws_key):
                    return
                raw_sock = getattr(conn.sock, '_raw', conn.sock)
                holder['sock'] = raw_sock
                raw_sock.setblocking(False)
                attempt.finish()
            # Handshake succeeded; detach 5s connect attempt while keeping socket in holder for close().
            holder['attempt'] = None
            upgraded = True

            stream = _WSFrameStream()
            # Drain any post-101 bytes buffered inside HTTPResponse.fp BufferedReader before raw recv!
            fp = getattr(holder.get('reply'), 'fp', None)
            raw_io = getattr(fp, 'raw', None) if fp is not None else None
            if fp is not None and raw_io is not None and hasattr(fp, 'read'):
                try:
                    raw_io.readinto = lambda _b: 0
                    initial_bytes = fp.read(WS_MAX_FRAME_BYTES) or b''
                except Exception:
                    initial_bytes = b''
            else:
                initial_bytes = b''

            with self._lock:
                st = self._entry(source_id, generation)
                st['ws_connected'] = True
                st['ws_failures'] = 0
                st['next_ws_at'] = 0.0
            # On reconnect, immediately mark dirty once so missed offline deltas are reconciled (R10-04).
            self.notify_event(source_id, generation, kind='WSReconnected')

            last_rx_at = self.clock()
            ping_sent_at: float | None = None

            def _handle_events(ev_list) -> bool:
                nonlocal last_rx_at, ping_sent_at
                for kind, data in ev_list:
                    last_rx_at = self.clock()
                    ping_sent_at = None
                    if kind == 'pong':
                        pong_frame = build_ws_client_frame(0xA, data)  # type: ignore[arg-type]
                        if not _ws_send_frame(raw_sock, pong_frame, stop_ev, self._stop):
                            return False
                    elif kind == 'pong_ack':
                        continue
                    elif kind == 'close':
                        close_frame = build_ws_client_frame(0x8, data)  # type: ignore[arg-type]
                        _ws_send_frame(raw_sock, close_frame, stop_ev, self._stop)
                        return False
                    elif kind == 'text':
                        self.ingest_ws_message(
                            source_id,
                            generation,
                            saved['user_id'],
                            data,  # type: ignore[arg-type]
                        )
                return True

            if initial_bytes:
                if not _handle_events(stream.feed(initial_bytes)):
                    return

            while not stop_ev.is_set() and not self._stop.is_set():
                if self.auth_state(source_id, generation) == 'AUTH_REQUIRED':
                    break
                rlist, _, xlist = select.select([raw_sock], [], [raw_sock], 1.0)
                if stop_ev.is_set() or self._stop.is_set():
                    break
                if xlist:
                    break
                if not rlist:
                    now_c = self.clock()
                    if ping_sent_at is not None:
                        if (now_c - ping_sent_at) >= self.WS_IDLE_PONG_TIMEOUT_SECONDS:
                            break
                    elif (now_c - last_rx_at) >= self.WS_IDLE_PING_SECONDS:
                        ping_frame = build_ws_client_frame(0x9, b'hb')
                        if not _ws_send_frame(raw_sock, ping_frame, stop_ev, self._stop):
                            break
                        ping_sent_at = now_c
                    continue
                try:
                    chunk = raw_sock.recv(8192)
                except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                if not _handle_events(stream.feed(chunk)):
                    break
        except _WSProtocolError as proto_err:
            raw_sock = holder.get('sock')
            if raw_sock is not None:
                try:
                    close_frame = build_ws_client_frame(0x8, struct.pack('!H', proto_err.close_code))
                    _ws_send_frame(raw_sock, close_frame, stop_ev, self._stop)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            _close_ws_resources(holder)
            with self._lock:
                st = self._states.get(key)
                if st is not None:
                    st['ws_connected'] = False
                    if not stop_ev.is_set() and not self._stop.is_set():
                        if upgraded:
                            st['next_ws_at'] = self.clock() + 1.0
                        else:
                            fails = int(st.get('ws_failures', 0)) + 1
                            st['ws_failures'] = fails
                            st['next_ws_at'] = self.clock() + min(25.0, float(2 ** min(fails - 1, 4)))
                cur = self._ws_workers.get(key)
                if cur is not None and cur[0] is stop_ev:
                    self._ws_workers.pop(key, None)

    def close(self) -> bool:
        self._stop.set()
        with self._lock:
            workers = list(self._ws_workers.items())
        for _key, entry in workers:
            entry[0].set()
            _close_ws_resources(entry[2])
        drained = True
        for key, entry in workers:
            wk = entry[1]
            if wk is not current_thread():
                wk.join(1.0)
            if wk.is_alive():
                drained = False
            else:
                with self._lock:
                    if self._ws_workers.get(key) is entry:
                        self._ws_workers.pop(key, None)
        return drained
