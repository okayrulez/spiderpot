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
from PIL import Image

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
                    self.assertEqual(host.screen_state, "waiting")
                    backend.assert_called_once_with("computers/consume", {"pin": host.pin, "ticket": "T"*43},
                                                    presence.account)
                    capture.return_value = b""
                    self.assertEqual(exchange(stream, {"type": "frame"})[0]["error"], "screen_unavailable")
                    self.assertEqual(host.screen_state, "unavailable")
                    capture.return_value = frame
                    self.assertEqual(exchange(stream, {"type": "frame"})[1], frame)
                    self.assertEqual(host.screen_state, "sent")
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

    def test_busy_local_port_does_not_publish_the_wrong_address_or_block_account_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            presence = DesktopPresence(self.account, lambda: ["192.168.1.2"])
            with patch.object(DirectHost, "_listen", side_effect=OSError(10048, "busy")):
                with self.assertRaises(OSError):
                    DirectHost(storage, lambda b, **kw: b, lambda: b"", lambda event: False)
                host = DirectHost(storage, lambda b, **kw: b, lambda: b"", lambda event: False,
                                  presence=presence)
            try:
                self.assertIsNone(host.listener)
                with patch("spiderpot_account._post", return_value={"ok": True}) as post:
                    presence.announce(host.pin, host.port)
                    self.assertEqual(post.call_args.args[1]["hosts"], [])
                    self.assertTrue(post.call_args.args[1]["relay"])
                    self.assertEqual(post.call_args.args[1]["port"], 49756)
            finally:
                host.close()

    def test_registration_is_not_mobile_readiness_until_accept_succeeds(self):
        from spiderpot_relay import PublisherRelay
        presence = DesktopPresence(self.account, lambda: [])
        presence.live_until = time.monotonic() + 90
        owner = SimpleNamespace(presence=presence, connected=False, pin="a"*64)
        publisher = PublisherRelay(owner)
        self.assertFalse(publisher.ready)
        accepting = threading.Event()
        release = threading.Event()
        def accept(operation, **kw):
            if not accepting.is_set():
                accepting.set()
                return None
            release.wait(2)
            raise ConnectionError()
        with patch.object(publisher.listener, "post", side_effect=accept):
            publisher.start()
            try:
                self.assertTrue(accepting.wait(2))
                for _ in range(100):
                    if publisher.ready:
                        break
                    time.sleep(.01)
                self.assertTrue(publisher.ready)
                release.set()
                for _ in range(100):
                    if not publisher.ready:
                        break
                    time.sleep(.01)
                self.assertFalse(publisher.ready)
            finally:
                release.set()
                publisher.stop()
                publisher.thread.join(timeout=3)

    def test_first_relay_image_is_a_small_decodable_jpeg_and_local_image_keeps_resolution(self):
        panel = SimpleNamespace(private=lambda: False, host=SimpleNamespace(relayed=True, screen_state="waiting"))
        def image_size():
            with patch("spiderpot_remote_panel.ImageGrab.grab", return_value=Image.new("RGB", (1920, 1080))):
                data = RemotePanel.capture(panel)
            with Image.open(io.BytesIO(data)) as decoded:
                decoded.load()
                self.assertEqual(decoded.format, "JPEG")
                return decoded.size
        self.assertEqual(image_size(), (960, 540))
        panel.host.screen_state = "sent"
        self.assertEqual(image_size(), (1280, 720))
        panel.host.relayed = False
        panel.host.screen_state = "waiting"
        self.assertEqual(image_size(), (1280, 720))

    def test_privacy_modes_block_both_capture_and_input(self):
        modes = []
        app = SimpleNamespace(
            is_active=False,
            pending_mode=None,
            active_mode=None,
            root=None,
            set_remote_mode=lambda m: (
                modes.append(m),
                setattr(app, "is_active", m != "off"),
                setattr(app, "active_mode", None if m == "off" else m),
            ),
        )
        panel = SimpleNamespace(app=app, capture_blocked=True, host=None)
        panel.private = lambda: RemotePanel.private(panel)
        panel.trap_active = lambda: RemotePanel.trap_active(panel)
        panel.current_mode = lambda: RemotePanel.current_mode(panel)
        panel.apply_remote_mode = lambda m: RemotePanel.apply_remote_mode(panel, m)
        with patch("spiderpot_remote_panel.ImageGrab.grab") as grab:
            self.assertEqual(RemotePanel.capture(panel), b"")
            self.assertFalse(RemotePanel.input_event(panel, {"action": "mode", "mode": "black"}))
            grab.assert_not_called()

        # When capture_blocked is False, remote mode buttons switch Ctrl+1/2/3 & F12
        # without interrupting screen capture or injecting synthetic keys into armed traps.
        panel.capture_blocked = False
        with patch("spiderpot_remote_panel.ImageGrab.grab", return_value=Image.new("RGB", (640, 360))), \
                patch("pynput.keyboard.Controller") as kb_cls, \
                patch("pynput.mouse.Controller") as mouse_cls:
            self.assertTrue(RemotePanel.input_event(panel, {"action": "mode", "mode": "black"}))
            self.assertEqual(panel.current_mode(), "black")
            self.assertGreater(len(RemotePanel.capture(panel)), 100)
            # Pointer/typing while trapped returns True without firing pynput into the trap:
            self.assertTrue(RemotePanel.input_event(panel, {"action": "click", "x": 0.5, "y": 0.5}))
            self.assertTrue(RemotePanel.input_event(panel, {"action": "text", "text": "test"}))
            self.assertTrue(RemotePanel.input_event(panel, {"action": "enter"}))
            kb_cls.assert_not_called()
            mouse_cls.assert_not_called()
            # Shortcut aliases Ctrl+1, Ctrl+3, and F12 also switch/exit modes directly:
            self.assertTrue(RemotePanel.input_event(panel, {"action": "ctrl+1"}))
            self.assertEqual(panel.current_mode(), "spider")
            self.assertTrue(RemotePanel.input_event(panel, {"action": "ctrl+3"}))
            self.assertEqual(panel.current_mode(), "invisible")
            self.assertTrue(RemotePanel.input_event(panel, {"action": "f12"}))
            self.assertEqual(panel.current_mode(), "off")
            self.assertEqual(modes, ["black", "spider", "invisible", "off"])

    def test_account_panel_streams_and_controls_without_optional_router_library(self):
        import importlib
        import sys
        import tkinter as tk
        import spiderpot_remote_panel as panel_mod
        import spiderpot_router as router_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            self.addCleanup(root.destroy)
            with patch.dict("os.environ", {"SPIDERPOT_TEST_DATA": tmp}), \
                    patch.dict(sys.modules, {"miniupnpc": None}):
                importlib.reload(router_mod)
                self.assertIsNone(router_mod.miniupnpc)
                with patch.object(panel_mod, "miniupnpc", None):
                    app = SimpleNamespace(root=root, config={}, is_active=False, pending_mode=False)
                    self.account.save(Path(tmp) / "direct-remote" / "account.bin")
                    panel = panel_mod.RemotePanel(app)
                    self.addCleanup(panel.destroy)
                    self.assertEqual(panel.internet.winfo_manager(), "")
                    with patch.object(DirectHost, "_listen", side_effect=OSError(10048, "busy")), \
                            patch.object(DesktopPresence, "start"), \
                            patch.object(DirectHost, "start_relay"):
                        panel.toggle_host()
                    root.update()
                    self.assertFalse(panel.capture_blocked)
                    self.assertIsNotNone(panel.host)
                    self.assertIsNone(panel.host.listener)
                    fake_session = object()
                    panel.host.session = fake_session
                    panel.host.relayed = True
                    panel.host.account_viewer = True
                    panel.host.screen_state = "waiting"
                    panel.refresh_badge()
                    self.assertIsNone(panel.badge)
                    self.assertIn("İlk görüntü gönderiliyor", panel.status.cget("text"))
                    panel.host.screen_state = "sent"
                    panel.account_grant.set(True)
                    panel.capture_blocked = False
                    panel.update_account_control()
                    panel.refresh_badge()
                    self.assertIn("Uzaktan kontrol aktif", panel.status.cget("text"))
                    panel.host.screen_state = "unavailable"
                    panel.refresh_badge()
                    self.assertIn("Ekran alınamadı", panel.status.cget("text"))
                    with patch("pynput.mouse.Controller") as mouse_cls, \
                            patch("pynput.keyboard.Controller") as kb_cls, \
                            patch("spiderpot_remote_panel.ctypes.windll.user32.GetSystemMetrics",
                                  side_effect=lambda idx: 1920 if idx == 0 else 1080):
                        self.assertTrue(panel.input_event({"action": "move", "x": 0.5, "y": 0.25}))
                        self.assertEqual(mouse_cls.return_value.position, (960, 270))
                        self.assertTrue(panel.input_event({"action": "click", "x": 0.1, "y": 0.2}))
                        self.assertTrue(panel.input_event({"action": "right-click", "x": 0.1, "y": 0.2}))
                        self.assertTrue(panel.input_event({"action": "scroll", "x": 0.5, "y": 0.5, "dy": -3}))
                        mouse_cls.return_value.scroll.assert_called_once_with(0, -3)
                        self.assertFalse(panel.input_event({"action": "scroll", "x": 0.5, "y": 0.5, "dy": 99}))
                        self.assertFalse(panel.input_event({"action": "move", "x": 1.5, "y": 0.5}))
                        self.assertTrue(panel.input_event({"action": "text", "text": "Merhaba 123"}))
                        kb_cls.return_value.type.assert_called_once_with("Merhaba 123")
                        for key in ("enter", "backspace", "escape", "tab", "left", "right", "up", "down"):
                            self.assertTrue(panel.input_event({"action": key}))
                        self.assertEqual(kb_cls.return_value.tap.call_count, 8)
                    panel.host.session = None
                    panel.stop()
                    self.assertIsNone(panel.host)
            importlib.reload(router_mod)
