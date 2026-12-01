"""Offline unit tests for the standard-library Binance public WebSocket watcher."""

import json
import socket
import struct
import threading
import unittest

import binance_ws as ws


NOW = 1796100000000


def server_frame(opcode, payload=b"", fin=True):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        head = bytes([b1, n])
    elif n < 65536:
        head = bytes([b1, 126]) + struct.pack("!H", n)
    else:
        head = bytes([b1, 127]) + struct.pack("!Q", n)
    return head + payload


class WebSocketProtocolTests(unittest.TestCase):
    def test_rfc6455_accept_vector_and_path_allowlist(self):
        # Official RFC 6455 Section 1.3 test vector.
        self.assertEqual(ws.make_accept("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        mark_path, book_path = ws.build_stream_paths(["OUSDT", "ARIAUSDT", "OUSDT"])
        self.assertEqual(mark_path, "/market/stream?streams=ariausdt@markPrice@1s/ousdt@markPrice@1s")
        self.assertEqual(book_path, "/public/stream?streams=ariausdt@bookTicker/ousdt@bookTicker")
        self.assertEqual(ws.build_stream_paths([]), (None, None))
        with self.assertRaises(ValueError):
            ws.connect_public_ws("/ws/private", host="fstream.binance.com")
        with self.assertRaises(ValueError):
            ws.connect_public_ws("/stream?streams=btcusdt@bookTicker", host="evil.example")

    def test_client_frame_masking_and_server_frame_decoding_sizes(self):
        encoded = ws.encode_client_frame(0xA, b"ping-body", mask_key=b"\x12\x34\x56\x78")
        a, b = socket.socketpair()
        try:
            a.sendall(encoded)
            fin, opcode, payload = ws.read_frame(b)
            self.assertTrue(fin)
            self.assertEqual(opcode, 0xA)
            self.assertEqual(payload, b"ping-body")

            medium = b"x" * 300
            a.sendall(server_frame(0x1, medium))
            fin2, op2, pay2 = ws.read_frame(b)
            self.assertTrue(fin2)
            self.assertEqual(op2, 0x1)
            self.assertEqual(pay2, medium)
        finally:
            a.close()
            b.close()

    def test_oversized_frame_is_rejected(self):
        a, b = socket.socketpair()
        try:
            oversized_header = bytes([0x81, 127]) + struct.pack("!Q", ws.MAX_FRAME_BYTES + 1)
            a.sendall(oversized_header)
            with self.assertRaises(ValueError):
                ws.read_frame(b)
        finally:
            a.close()
            b.close()


class PublicStreamWatcherTests(unittest.TestCase):
    def test_ingests_book_and_mark_alerts_on_breach_and_expires_stale_cache(self):
        clock = [NOW]
        alert = threading.Event()
        stream = ws.BinancePublicStream(alert_event=alert, clock=lambda: clock[0])
        stream.set_positions({"TESTUSDT": ("LONG", 90.0), "SHORTUSDT": ("SHORT", 110.0)})

        # Book only -> incomplete quote, not yet in snapshot.
        stream.ingest_payload(json.dumps(dict(
            stream="testusdt@bookTicker",
            data=dict(e="bookTicker", s="TESTUSDT", b="95.0", a="95.1", E=NOW),
        )))
        self.assertEqual(stream.snapshot(), {})
        self.assertFalse(alert.is_set())

        # Safe mark -> complete fresh quote, no alert.
        stream.ingest_payload(json.dumps(dict(
            stream="testusdt@markPrice@1s",
            data=dict(e="markPriceUpdate", s="TESTUSDT", p="95.05", r="-0.0002", E=NOW + 100),
        )))
        snap = stream.snapshot()
        self.assertIn("TESTUSDT", snap)
        self.assertEqual(snap["TESTUSDT"]["mark"], 95.05)
        self.assertEqual(snap["TESTUSDT"]["bid"], 95.0)
        self.assertEqual(snap["TESTUSDT"]["fundingRate"], -0.0002)
        self.assertFalse(alert.is_set())

        # Mark breaches LONG stop (90.0) -> immediate alert wakeup.
        stream.ingest_payload(json.dumps(dict(
            stream="testusdt@markPrice@1s",
            data=dict(e="markPriceUpdate", s="TESTUSDT", p="89.9", r="-0.0002", E=NOW + 200),
        )))
        self.assertTrue(alert.is_set())

        # SHORT breach also triggers alert.
        alert.clear()
        stream.ingest_payload(json.dumps(dict(
            stream="shortusdt@markPrice@1s",
            data=dict(e="markPriceUpdate", s="SHORTUSDT", p="110.1", r="0.0001", E=NOW + 200),
        )))
        self.assertTrue(alert.is_set())

        # Advance clock past max age -> snapshot drops stale quote so REST fallback takes over.
        clock[0] = NOW + ws.WS_QUOTE_MAX_AGE_MS + 500
        self.assertEqual(stream.snapshot(), {})

    def test_stream_thread_handles_ping_fragmented_frames_and_shutdown(self):
        mark_srv, mark_cli = socket.socketpair()
        book_srv, book_cli = socket.socketpair()
        for s in (mark_srv, mark_cli, book_srv, book_cli):
            s.settimeout(2.0)
        alert = threading.Event()
        connected = {"mark": threading.Event(), "book": threading.Event()}

        def fake_connector(path):
            if path.startswith("/market/stream"):
                connected["mark"].set()
                return mark_cli
            connected["book"].set()
            return book_cli

        stream = ws.BinancePublicStream(alert_event=alert, clock=lambda: NOW, connector=fake_connector)
        stream.set_positions({"TESTUSDT": ("LONG", 90.0)})
        stream.start()
        try:
            self.assertTrue(connected["mark"].wait(2.0))
            self.assertTrue(connected["book"].wait(2.0))
            # Send PING on mark channel and verify client responds with masked PONG carrying same payload.
            mark_srv.sendall(server_frame(0x9, b"hb"))
            fin, op, pay = ws.read_frame(mark_srv)
            self.assertTrue(fin)
            self.assertEqual(op, 0xA)
            self.assertEqual(pay, b"hb")

            # Send bookTicker on /public/stream + fragmented markPriceUpdate breaching stop on /market/stream.
            book = json.dumps(dict(data=dict(e="bookTicker", s="TESTUSDT", b="89.5", a="89.6", E=NOW)))
            mark = json.dumps(dict(data=dict(e="markPriceUpdate", s="TESTUSDT", p="89.8", r="0.0", E=NOW))).encode("utf-8")
            book_srv.sendall(server_frame(0x1, book))
            mid = len(mark) // 2
            mark_srv.sendall(server_frame(0x1, mark[:mid], fin=False))
            mark_srv.sendall(server_frame(0x0, mark[mid:], fin=True))
            self.assertTrue(alert.wait(2.0))
            snap = stream.snapshot()
            self.assertEqual(snap["TESTUSDT"]["mark"], 89.8)
            self.assertEqual(snap["TESTUSDT"]["bid"], 89.5)
        finally:
            stream.close()
            mark_srv.close()
            book_srv.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
