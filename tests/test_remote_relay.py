from email.message import Message
import hashlib
import io
import json
from pathlib import Path
from queue import Empty, Queue
import socket
import ssl
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from spiderpot_account import Account, DesktopPresence, ORIGIN
from spiderpot_relay import _Channel
from spiderpot_remote import DirectHost
from spiderpot_remote_panel import RemotePanel


def packet(status, data=b"", kind="application/octet-stream"):
    result = io.BytesIO(data)
    result.status = status
    result.headers = Message()
    result.headers["Content-Type"] = kind
    return result


def exchange(stream, request):
    body = json.dumps(request).encode()
    stream.write(struct.pack(">I", len(body)) + body)
    stream.flush()
    size, = struct.unpack(">I", stream.read(4))
    reply = json.loads(stream.read(size))
    return reply, stream.read(reply["bytes"])


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.account = Account("fixture", "P"*43)
        self.relay = "R"*43
        service = patch("spiderpot_account.configured_url", return_value=ORIGIN)
        self.config = service.start()
        self.addCleanup(service.stop)

    @patch("spiderpot_relay.HTTPSConnection")
    def test_publisher_requests_are_authenticated_bounded_and_not_redirected(self, https):
        transport = _Channel(self.account)
        https.assert_called_once_with(urlsplit(ORIGIN).hostname, timeout=12)
        connection = https.return_value
        connection.getresponse.side_effect = [
            packet(204), packet(200, json.dumps({"id": self.relay}).encode(), "application/json"),
            packet(204), packet(200, b"opaque"), packet(204), packet(307), packet(410),
            packet(200, b"A" * 262145), packet(200, b"invalid", "text/html")]
        self.assertIsNone(transport.post("accept", pin="a"*64))
        self.assertEqual(transport.post("accept", pin="a"*64), self.relay)
        self.assertIsNone(transport.post("send", relay=self.relay, data=b"stream"))
        self.assertEqual(transport.post("poll", relay=self.relay), b"opaque")
        self.assertIsNone(transport.post("close", relay=self.relay))
        for code in (307, 410):
            with self.subTest(code=code), self.assertRaises(ConnectionError):
                transport.post("poll", relay=self.relay)
        for problem in ("oversized", "content_type"):
            with self.subTest(problem=problem), self.assertRaises(ValueError):
                transport.post("poll", relay=self.relay)
        with self.assertRaises(ValueError):
            transport.post("send", relay=self.relay, data=b"x"*262145)
        with self.assertRaises(ValueError):
            transport.post("poll", relay="../invalid")
        self.config.return_value = "https://example.org"
        with self.assertRaises(ValueError):
            transport.post("poll", relay=self.relay)
        self.assertEqual(connection.request.call_count, 9)
        for call in connection.request.call_args_list:
            method, url, data, headers = call.args
            self.assertEqual(method, "POST")
            self.assertTrue(url.startswith("/v1/computers/relay/"))
            self.assertEqual(headers["Authorization"], "Bearer " + self.account.token)
            self.assertEqual(headers["X-Spiderpot-Role"], "publisher")
            if url.endswith("/accept"):
                self.assertEqual(json.loads(data), {"pin": "a"*64})
            else:
                self.assertEqual(headers["X-Spiderpot-Relay"], self.relay)
                if url.endswith("/send"):
                    self.assertEqual(headers["Content-Type"], "application/octet-stream")
                    self.assertEqual(data, b"stream")
                else:
                    self.assertEqual(data, b"")

    def test_synthetic_tls_over_relay_rejects_qr_then_accepts_account_and_stops(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        presence = DesktopPresence(self.account, lambda: [])
        presence.live_until = time.monotonic() + 90
        frame = b"private-image-fixture" * 22000
        capture, record = Mock(return_value=frame), Mock(return_value=True)
        host = DirectHost(Path(temporary.name), lambda b: b, capture, record,
                          port=0, bind="127.0.0.1", presence=presence)
        self.addCleanup(host.close)
        sessions, wires, closed, sent = Queue(), {}, {}, []

        def post(channel, operation, *, pin=None, relay=None, data=b""):
            if operation == "accept":
                try:
                    return sessions.get(timeout=0.05)
                except Empty:
                    return None
            wire = wires[relay]
            if operation == "poll":
                try:
                    value = wire.recv(262144)
                except TimeoutError:
                    return None
                if not value:
                    raise ConnectionError("closed")
                return value
            if operation == "send":
                sent.append(data)
                wire.sendall(data)
            elif operation == "close":
                wire.close()
                closed[relay].set()

        def connect(key):
            client, wire = socket.socketpair(socket.AF_INET)
            self.addCleanup(wire.close)
            wire.settimeout(2)
            client.settimeout(10)
            wires[key], closed[key] = wire, threading.Event()
            sessions.put(key)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            peer = ctx.wrap_socket(client)
            self.addCleanup(peer.close)
            self.assertEqual(hashlib.sha256(peer.getpeercert(True)).hexdigest(), host.pin)
            self.assertEqual(peer.version(), "TLSv1.3")
            return peer.makefile("rwb")

        with patch.object(_Channel, "post", new=post), \
                patch("spiderpot_account._post", return_value={"ok": True}) as backend:
            publisher = host.start_relay()
            try:
                with connect("Q"*43) as stream:
                    qr = {"type": "pair", "code": host.pairing_code()}
                    self.assertEqual(exchange(stream, qr)[0]["error"], "invalid_ticket")
                self.assertTrue(closed["Q"*43].wait(3))
                capture.assert_not_called()
                backend.assert_not_called()
                with connect(self.relay) as stream:
                    hello, _ = exchange(stream, {"type": "hello", "ticket": "T"*43})
                    self.assertTrue(hello["ok"])
                    self.assertIs(hello["control"], False)
                    self.assertTrue(host.relayed)
                    backend.assert_called_once_with("computers/consume", {"pin": host.pin, "ticket": "T"*43},
                                                    presence.account)
                    self.assertEqual(exchange(stream, {"type": "frame"})[1], frame)
                    self.assertNotIn(b"private-image-fixture", b"".join(sent))
                    self.assertLessEqual(max(map(len, sent)), 262144)
                    event = {"type": "input", "action": "enter"}
                    self.assertFalse(exchange(stream, event)[0]["ok"])
                    self.assertTrue(host.set_control(True, host.session))
                    self.assertTrue(exchange(stream, event)[0]["ok"])
                    host.set_control(False)
                    self.assertFalse(exchange(stream, event)[0]["ok"])
                    record.assert_called_once_with(event)
                    host.close()
                    self.assertTrue(closed[self.relay].wait(3))
                    self.assertFalse(host.control)
            finally:
                host.close()
                publisher.thread.join(timeout=3)
                self.assertFalse(publisher.thread.is_alive())

    def test_privacy_modes_block_both_capture_and_input(self):
        app = SimpleNamespace(is_active=False, pending_mode=False)
        panel = SimpleNamespace(app=app, capture_blocked=False)
        panel.private = lambda: RemotePanel.private(panel)
        for owner, flag in ((app, "is_active"), (app, "pending_mode"), (panel, "capture_blocked")):
            with self.subTest(flag=flag), patch("spiderpot_remote_panel.ImageGrab.grab") as grab:
                setattr(owner, flag, True)
                self.assertEqual(RemotePanel.capture(panel), b"")
                self.assertFalse(RemotePanel.input_event(panel, {"action": "unknown"}))
                grab.assert_not_called()
                setattr(owner, flag, False)
