"""Minimal public read-only Binance Futures WebSocket watcher (standard library only).

Subscribes only to public `markPrice@1s` (`/market/stream`) and `bookTicker`
(`/public/stream`) on `fstream.binance.com` for currently held symbols so stop
breaches wake the worker within ~1 second instead of waiting for the 10-second
REST poll. Never touches private endpoints, never places orders, and never writes
account state.
"""

import base64
import hashlib
import json
import math
import os
import socket
import ssl
import struct
import threading
import time


WS_HOST = "fstream.binance.com"
WS_PORT = 443
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
ALLOWED_PREFIXES = ("/market/stream?streams=", "/public/stream?streams=", "/stream?streams=")
MAX_FRAME_BYTES = 256 * 1024
WS_QUOTE_MAX_AGE_MS = 10000


def _now_ms():
    return time.time_ns() // 1000000


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def make_accept(key_b64):
    digest = hashlib.sha1((key_b64 + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_client_frame(opcode, payload=b"", mask_key=None):
    """Build one RFC 6455 masked client frame (FIN=1)."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    mask = os.urandom(4) if mask_key is None else bytes(mask_key)
    if len(mask) != 4:
        raise ValueError("WebSocket mask must be 4 bytes")
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


class _BufferedSocket:
    """Preserves any frame bytes that arrived in the same packet as HTTP 101."""

    def __init__(self, sock, initial=b""):
        self._sock = sock
        self._buf = bytearray(initial)

    def recv(self, count):
        if self._buf:
            chunk = bytes(self._buf[:count])
            del self._buf[:count]
            return chunk
        return self._sock.recv(count)

    def sendall(self, data):
        return self._sock.sendall(data)

    def shutdown(self, how):
        return self._sock.shutdown(how)

    def close(self):
        return self._sock.close()


def _recv_exact(sock, count):
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def read_frame(sock):
    """Read one RFC 6455 server frame -> (fin, opcode, payload)."""
    head = _recv_exact(sock, 2)
    b1, b2 = head[0], head[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    if length > MAX_FRAME_BYTES:
        raise ValueError("WebSocket frame exceeds size limit")
    mask = _recv_exact(sock, 4) if masked else None
    payload = _recv_exact(sock, length) if length else b""
    if mask is not None:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def build_stream_paths(symbols):
    """Return (market_mark_path, public_book_path) or (None, None)."""
    names = sorted({s.lower() for s in symbols if isinstance(s, str) and s.isalnum()})
    if not names:
        return None, None
    mark_path = "/market/stream?streams=" + "/".join(name + "@markPrice@1s" for name in names)
    book_path = "/public/stream?streams=" + "/".join(name + "@bookTicker" for name in names)
    return mark_path, book_path


def connect_public_ws(path, host=WS_HOST, port=WS_PORT, timeout=8):
    if host != WS_HOST or port != WS_PORT or not path.startswith(ALLOWED_PREFIXES):
        raise ValueError("Non-public WebSocket target forbidden")
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    context = ssl.create_default_context()
    sock = context.wrap_socket(raw_sock, server_hostname=host)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: BIAN-V85-Paper/1.0\r\n\r\n"
        ).encode("ascii")
        sock.sendall(request)
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(1024)
            if not chunk:
                raise EOFError("Handshake interrupted")
            response.extend(chunk)
            if len(response) > 16384:
                raise ValueError("Oversized WebSocket handshake")
        raw_head, tail = bytes(response).split(b"\r\n\r\n", 1)
        lines = raw_head.decode("latin1").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ValueError("WebSocket upgrade rejected")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != make_accept(key):
            raise ValueError("Invalid WebSocket accept digest")
        sock.settimeout(5.0)
        return _BufferedSocket(sock, tail) if tail else sock
    except Exception:
        sock.close()
        raise


class BinancePublicStream:
    """Background public WS watcher for held symbols; signals `alert` on mark stop breach."""

    def __init__(self, alert_event=None, clock=_now_ms, connector=connect_public_ws):
        self.alert = alert_event or threading.Event()
        self.clock = clock
        self.connector = connector
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._resync = {"mark": threading.Event(), "book": threading.Event()}
        self._targets = {}  # symbol -> (side, stop_price)
        self._cache = {}    # symbol -> dict(mark, markTime, bid, ask, bookTime, fundingRate)
        self._socks = {"mark": None, "book": None}
        self._threads = []

    def start(self):
        if not self._threads:
            for channel in ("mark", "book"):
                t = threading.Thread(target=self._run_channel, args=(channel,),
                                     name="binance-ws-" + channel, daemon=True)
                t.start()
                self._threads.append(t)

    def set_positions(self, targets):
        """Update watched positions: {symbol: (side, stop_price)}."""
        normalized = {sym: (side, float(stop)) for sym, (side, stop) in targets.items()}
        with self._lock:
            changed = set(normalized) != set(self._targets)
            self._targets = normalized
            for stale in list(self._cache):
                if stale not in normalized:
                    del self._cache[stale]
            socks = [s for s in self._socks.values() if s is not None] if changed else []
        if changed:
            for ev in self._resync.values():
                ev.set()
            for sock in socks:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def ingest_payload(self, raw_text):
        """Parse one Binance combined stream JSON message and update cache / alert."""
        try:
            envelope = json.loads(raw_text)
        except Exception:
            return False
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, dict):
            return False
        sym = data.get("s")
        if not isinstance(sym, str):
            return False
        event_type = data.get("e")
        updated = False
        breached = False
        with self._lock:
            target = self._targets.get(sym)
            if target is None:
                return False
            entry = self._cache.setdefault(sym, {})
            if event_type == "markPriceUpdate":
                try:
                    mark = float(data["p"])
                    ts = int(data["E"])
                    fr = float(data["r"]) if data.get("r") is not None else entry.get("fundingRate")
                except (KeyError, TypeError, ValueError):
                    return False
                if _finite(mark) and mark > 0 and ts > 0:
                    entry["mark"] = mark
                    entry["markTime"] = ts
                    if _finite(fr):
                        entry["fundingRate"] = fr
                    updated = True
                    side, stop = target
                    if (side == "LONG" and mark <= stop) or (side == "SHORT" and mark >= stop):
                        breached = True
            elif event_type == "bookTicker" or ("b" in data and "a" in data and "u" in data):
                try:
                    bid = float(data["b"])
                    ask = float(data["a"])
                    ts = int(data.get("E") or data.get("T") or self.clock())
                except (KeyError, TypeError, ValueError):
                    return False
                if _finite(bid) and _finite(ask) and bid > 0 and ask >= bid and ts > 0:
                    entry["bid"] = bid
                    entry["ask"] = ask
                    entry["bookTime"] = ts
                    updated = True
        if breached:
            self.alert.set()
        return updated

    def snapshot(self, max_age_ms=WS_QUOTE_MAX_AGE_MS):
        """Return fresh complete quotes {symbol: quote_dict} ready for fast_stop_scan."""
        now = self.clock()
        result = {}
        with self._lock:
            for sym, entry in self._cache.items():
                if not all(k in entry for k in ("bid", "ask", "mark", "bookTime", "markTime")):
                    continue
                if abs(now - entry["bookTime"]) > max_age_ms or abs(now - entry["markTime"]) > max_age_ms:
                    continue
                ts = max(entry["bookTime"], entry["markTime"])
                q = dict(symbol=sym, time=ts, bid=entry["bid"], ask=entry["ask"], mark=entry["mark"],
                         sourceTimes=dict(book=entry["bookTime"], premium=entry["markTime"]),
                         funding=[], spread=(entry["ask"] - entry["bid"]) / entry["mark"], source="WS")
                if "fundingRate" in entry:
                    q["fundingRate"] = entry["fundingRate"]
                result[sym] = q
        return result

    def _run_channel(self, channel):
        backoff = 1.0
        resync = self._resync[channel]
        while not self._stop.is_set():
            resync.clear()
            with self._lock:
                symbols = list(self._targets)
            mark_path, book_path = build_stream_paths(symbols)
            path = mark_path if channel == "mark" else book_path
            if not path:
                resync.wait(1.0)
                continue
            sock = None
            try:
                sock = self.connector(path)
                with self._lock:
                    self._socks[channel] = sock
                backoff = 1.0
                fragments = []
                while not self._stop.is_set() and not resync.is_set():
                    try:
                        fin, opcode, payload = read_frame(sock)
                    except socket.timeout:
                        continue
                    if opcode == 0x8:  # CLOSE
                        break
                    if opcode == 0x9:  # PING -> PONG
                        sock.sendall(encode_client_frame(0xA, payload))
                        continue
                    if opcode == 0xA:  # PONG
                        continue
                    if opcode in (0x1, 0x0):
                        fragments.append(payload)
                        if fin:
                            text = b"".join(fragments).decode("utf-8", errors="replace")
                            fragments.clear()
                            self.ingest_payload(text)
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._socks[channel] is sock:
                        self._socks[channel] = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if not self._stop.is_set() and not resync.is_set():
                resync.wait(backoff)
                backoff = min(backoff * 2.0, 30.0)

    def close(self):
        self._stop.set()
        for ev in self._resync.values():
            ev.set()
        with self._lock:
            socks = [s for s in self._socks.values() if s is not None]
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=3)
