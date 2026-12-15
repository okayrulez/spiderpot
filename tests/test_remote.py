import hashlib
import json
from pathlib import Path
import socket
import ssl
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from spiderpot_account import Account, AccountError, DesktopPresence
from spiderpot_remote import DirectHost, encode_pairing
from spiderpot_support import crypt


def read_exact(connection, length):
    result = bytearray()
    while len(result) < length:
        chunk = connection.recv(length - len(result))
        if not chunk:
            raise EOFError()
        result.extend(chunk)
    return bytes(result)


def exchange(connection, request):
    encoded = json.dumps(request).encode("utf-8")
    connection.sendall(struct.pack(">I", len(encoded)) + encoded)
    size, = struct.unpack(">I", read_exact(connection, 4))
    response = json.loads(read_exact(connection, size))
    return response, read_exact(connection, response["bytes"])


class DirectHostTests(unittest.TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.folder = Path(self.storage.name)
        self.events = []
        self.host = self.start()

    def start(self):
        def record(event):
            self.events.append(event)
            return True
        host = DirectHost(self.folder, crypt, lambda: b"synthetic-frame", record,
                          port=0, bind="127.0.0.1")
        self.addCleanup(host.close)
        return host

    def dial(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = context.wrap_socket(socket.create_connection(("127.0.0.1", self.host.port), timeout=4))
        self.assertEqual(connection.version(), "TLSv1.3")
        self.assertEqual(hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest(), self.host.pin)
        return connection

    def test_pair_frame_input_and_revoke(self):
        code = self.host.pairing_code()
        self.assertTrue(encode_pairing(["127.0.0.1"], self.host.port, "PC", self.host.pin, code)
                        .startswith("spiderpot://pair/"))
        with self.dial() as connection:
            self.assertFalse(exchange(connection, {"type": "frame"})[0]["ok"])
        with self.dial() as connection:
            self.assertFalse(exchange(connection, {"type": "pair", "code": "wrong"})[0]["ok"])
        with self.dial() as connection:
            token = exchange(connection, {"type": "pair", "code": code})[0]["token"]
        with self.dial() as connection:
            self.assertFalse(exchange(connection, {"type": "pair", "code": code})[0]["ok"])
        with self.dial() as connection:
            self.assertTrue(exchange(connection, {"type": "hello", "token": token})[0]["ok"])
            frame, payload = exchange(connection, {"type": "frame"})
            self.assertFalse(frame["control"])
            self.assertEqual(payload, b"synthetic-frame")
            request = {"type": "input", "action": "click", "x": 0.5, "y": 0.5}
            self.assertFalse(exchange(connection, request)[0]["ok"])
            self.assertEqual(self.events, [])
            self.host.set_control(True)
            self.assertTrue(exchange(connection, request)[0]["ok"])
            self.assertEqual(self.events, [request])
            self.host.forget_phone()
            with self.assertRaises((OSError, EOFError)):
                exchange(connection, request)
        with self.dial() as connection:
            self.assertFalse(exchange(connection, {"type": "hello", "token": token})[0]["ok"])

    def test_identity_and_pairing_survive_host_restart(self):
        with self.dial() as connection:
            token = exchange(connection, {"type": "pair", "code": self.host.pairing_code()})[0]["token"]
        pin = self.host.pin
        self.host.close()
        self.host = self.start()
        self.assertEqual(self.host.pin, pin)
        self.assertNotIn(token, self.host.device_file.read_text("ascii"))
        with self.dial() as connection:
            self.assertTrue(exchange(connection, {"type": "hello", "token": token})[0]["ok"])

    def test_expired_qr_rejected(self):
        code = self.host.pairing_code()
        self.host.expiry = time.monotonic() - 1
        with self.dial() as connection:
            self.assertFalse(exchange(connection, {"type": "pair", "code": code})[0]["ok"])

    def attach_account(self):
        self.host.presence = DesktopPresence(Account("tester", "S"*43), lambda: ["192.168.1.4"])
        self.host.presence.live_until = time.monotonic() + 90
        return self.host.presence

    def test_account_viewer_requires_explicit_consent_per_session(self):
        self.attach_account()
        self.assertFalse(self.host.set_control(True))  # No pre-authorization.
        hello = {"type": "hello", "ticket": "T"*43}
        with patch("spiderpot_account._post", side_effect=[{"ok": True}, AccountError("invalid_ticket")]) as post:
            with self.dial() as connection:
                handshake = exchange(connection, hello)[0]
                self.assertTrue(handshake["ok"])
                self.assertIs(handshake["control"], False)
                post.assert_called_once_with("computers/consume", {"pin": self.host.pin, "ticket": hello["ticket"]},
                                             self.host.presence.account)
                response, frame = exchange(connection, {"type": "frame"})
                self.assertEqual(frame, b"synthetic-frame")
                self.assertFalse(response["control"])
                self.assertFalse(self.host.device_file.exists())
                for action in ("click", "text", "enter", "move"):
                    self.assertEqual(exchange(connection, {"type": "input", "action": action})[0]["error"],
                                     "input_disabled")
                self.assertFalse(self.events)
                self.assertFalse(self.host.set_control(True, session=object()))
                self.assertTrue(self.host.set_control(True, session=self.host.session))
                self.assertTrue(exchange(connection, {"type": "frame"})[0]["control"])
                command = {"type": "input", "action": "scroll", "x": 0.1, "y": 0.9, "dy": -1}
                self.assertTrue(exchange(connection, command)[0]["ok"])
                self.host.set_control(False)
                self.assertFalse(exchange(connection, command)[0]["ok"])
                self.assertEqual(self.events, [command])
                self.assertTrue(self.host.set_control(True))
                with self.dial() as second:
                    self.assertEqual(exchange(second, hello)[0]["error"], "busy")
            deadline = time.monotonic() + 2
            while self.host.connected and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.host.control)
            with self.dial() as replay:
                self.assertEqual(exchange(replay, hello)[0]["error"], "invalid_ticket")
            self.assertEqual(post.call_count, 2)

    def test_rejected_tickets_do_not_fall_back_to_pairing(self):
        self.attach_account()
        with self.dial() as connection:
            token = exchange(connection, {"type": "pair", "code": self.host.pairing_code()})[0]["token"]
        with patch("spiderpot_account._post", side_effect=AccountError()) as post:
            for extra in [{"ticket": None}, {"ticket": "short"}, {"ticket": "T"*43, "token": token}]:
                with self.dial() as connection:
                    self.assertEqual(exchange(connection, {"type": "hello", **extra})[0]["error"], "invalid_ticket")
            post.assert_not_called()
            with self.dial() as connection:
                self.assertEqual(exchange(connection, {"type": "hello", "ticket": "T"*43})[0]["error"],
                                 "account_unavailable")
            with self.dial() as connection:
                self.assertTrue(exchange(connection, {"type": "hello", "token": token})[0]["ok"])

    def test_account_access_window_permission_excludes_qr_and_expires_on_stop(self):
        self.assertFalse(self.host.set_account_control(True))
        self.attach_account()
        self.assertTrue(self.host.set_account_control(True))
        event = {"type": "input", "action": "enter"}
        with self.dial() as connection:
            token = exchange(connection, {"type": "pair", "code": self.host.pairing_code()})[0]["token"]
        with self.dial() as qr:
            self.assertTrue(exchange(qr, {"type": "hello", "token": token})[0]["ok"])
            self.assertFalse(exchange(qr, {"type": "frame"})[0]["control"])
            self.assertFalse(exchange(qr, event)[0]["ok"])
            old_session = self.host.session
        deadline = time.monotonic() + 3
        while self.host.connected and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.host.account_control)
        with patch("spiderpot_account._post", return_value={"ok": True}), self.dial() as account:
            hello = exchange(account, {"type": "hello", "ticket": "T"*43})[0]
            self.assertIs(hello["control"], False)
            self.assertTrue(exchange(account, {"type": "frame"})[0]["control"])
            self.assertFalse(self.host.set_control(True, session=old_session))
            self.assertTrue(exchange(account, event)[0]["ok"])
            self.host.revoke_control()
            self.assertFalse(exchange(account, event)[0]["ok"])
            self.assertEqual(self.events, [event])
            self.host.set_account_control(True)
        self.host.close()
        self.assertFalse(self.host.account_control)
        self.assertFalse(self.host.set_account_control(True))
        self.host = self.start()
        self.attach_account()
        self.assertFalse(self.host.account_control)

    def test_temporary_capture_error_recovers_and_lease_expiry_stops_frames(self):
        presence = self.attach_account()
        self.host.capture = Mock(side_effect=[OSError(), b"synthetic-frame"])
        with patch("spiderpot_account._post", return_value={"ok": True}), self.dial() as connection:
            self.assertTrue(exchange(connection, {"type": "hello", "ticket": "T"*43})[0]["ok"])
            self.assertTrue(self.host.set_control(True))
            self.assertEqual(exchange(connection, {"type": "frame"})[0]["error"], "screen_unavailable")
            self.assertFalse(self.host.control)
            self.assertEqual(exchange(connection, {"type": "frame"})[1], b"synthetic-frame")
            presence.live_until = time.monotonic() - 1
            self.assertEqual(exchange(connection, {"type": "frame"})[0]["error"], "account_unavailable")
            self.assertEqual(self.host.capture.call_count, 2)

    def test_stop_during_verification_does_not_expose_the_screen(self):
        self.attach_account()
        checking, release = threading.Event(), threading.Event()
        def paused(*args):
            checking.set()
            release.wait(3)
            return {"ok": True}

        self.host.capture = Mock()
        with patch("spiderpot_account._post", side_effect=paused), self.dial() as connection:
            data = json.dumps({"type": "hello", "ticket": "T"*43}).encode()
            connection.sendall(struct.pack(">I", len(data)) + data)
            self.assertTrue(checking.wait(2))
            self.host.close()
            release.set()
            with self.assertRaises((EOFError, OSError)):
                read_exact(connection, 4)
        self.host.capture.assert_not_called()

    def test_unified_dashboard_mouse_keyboard_controls_and_auto_share_persistence(self):
        from spiderpot_dashboard import Dashboard
        from spiderpot_remote_panel import RemotePanel
        import os

        self.assertIs(Dashboard, RemotePanel)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SPIDERPOT_TEST_DATA=tmp):
            panel = RemotePanel.__new__(RemotePanel)
            panel.app = Mock(is_active=False, pending_mode=None, active_mode=None, root=None, remote_mode_events=None)
            panel.capture_blocked = False
            panel.host = Mock(account_viewer=True)
            panel._mouse_held = False
            panel._mouse_enabled = True
            panel._keyboard_enabled = True
            panel.auto_share_path = Path(tmp) / "direct-remote" / "auto-share.bin"
            panel.account = Account("okaydedeogl@gmail.com", "S" * 43)

            class Var:
                def __init__(self, v): self.v = v
                def get(self): return self.v
                def set(self, v): self.v = bool(v)

            panel.allow_mouse = Var(True)
            panel.allow_keyboard = Var(True)
            panel.save_auto_share(True)
            loaded = RemotePanel.load_auto_share()
            self.assertEqual(loaded, {"enabled": True, "control": True, "mouse": True, "keyboard": True})

            with patch("pynput.mouse.Controller") as mouse_cls, \
                    patch("pynput.keyboard.Controller") as kbd_cls, \
                    patch("ctypes.windll.user32.GetSystemMetrics", side_effect=[1920, 1080, 1920, 1080, 1920, 1080, 1920, 1080]):
                pointer = mouse_cls.return_value
                kbd = kbd_cls.return_value
                self.assertTrue(panel.input_event({"action": "double-click", "x": 0.5, "y": 0.5}))
                self.assertEqual(pointer.click.call_args.args[1], 2)
                self.assertTrue(panel.input_event({"action": "mouse-down", "x": 0.2, "y": 0.3}))
                self.assertTrue(panel._mouse_held)
                self.assertTrue(panel.input_event({"action": "mouse-up", "x": 0.4, "y": 0.6}))
                self.assertFalse(panel._mouse_held)
                self.assertTrue(panel.input_event({"action": "scroll", "x": 0.5, "y": 0.5, "dx": 2, "dy": -3}))
                pointer.scroll.assert_called_with(2, -3)

                self.assertTrue(panel.input_event({"action": "text", "text": "Merhaba ğüşıöç"}))
                kbd.type.assert_called_once_with("Merhaba ğüşıöç")
                self.assertTrue(panel.input_event({"action": "hotkey", "modifiers": ["ctrl"], "key": "c"}))
                kbd.press.assert_called()
                kbd.release.assert_called()
                self.assertTrue(panel.input_event({"action": "hotkey", "modifiers": ["ctrl"], "key": "2"}))
                panel.app.set_remote_mode.assert_called_with("black")

                # Disabling mouse blocks mouse while keeping keyboard active
                panel.set_permission_flags(False, True)
                self.assertFalse(panel.input_event({"action": "click", "x": 0.5, "y": 0.5}))
                self.assertTrue(panel.input_event({"action": "key", "key": "escape"}))

                # Disabling keyboard blocks keyboard & remote modes
                panel.set_permission_flags(False, False)
                self.assertFalse(panel.input_event({"action": "key", "key": "escape"}))
                self.assertFalse(panel.input_event({"action": "mode", "mode": "off"}))

    def test_worker_thread_input_never_deadlocks_with_tk_refresh_badge(self):
        import os
        import tkinter as tk
        from types import SimpleNamespace
        from spiderpot_remote_panel import RemotePanel

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SPIDERPOT_TEST_DATA=tmp):
            root = tk.Tk()
            root.withdraw()
            self.addCleanup(root.destroy)
            modes = []
            app = SimpleNamespace(
                root=root, config={}, is_active=False, pending_mode=None, active_mode=None,
                set_remote_mode=lambda m: modes.append(m),
            )
            Account("okaydedeogl@gmail.com", "S" * 43).save(Path(tmp) / "direct-remote" / "account.bin")
            panel = RemotePanel(app)
            self.addCleanup(panel.destroy)
            with patch.object(DirectHost, "_listen", side_effect=OSError(10048, "busy")), \
                    patch.object(DesktopPresence, "start"), \
                    patch.object(DirectHost, "start_relay"):
                panel.toggle_host()
            root.update()
            panel.host.session = object()
            panel.host.account_viewer = True
            panel.host.set_account_control(True)

            errors = []
            done = threading.Event()

            def worker():
                try:
                    with patch("pynput.mouse.Controller"), \
                            patch("pynput.keyboard.Controller"), \
                            patch("ctypes.windll.user32.GetSystemMetrics", return_value=1000):
                        for _ in range(60):
                            with panel.host.lock:
                                ok = bool(panel.host.control)
                            if ok:
                                panel.input_event({"action": "move", "x": 0.5, "y": 0.5})
                                panel.input_event({"action": "click", "x": 0.5, "y": 0.5})
                                panel.input_event({"action": "mode", "mode": "black"})
                                panel.input_event({"action": "mode", "mode": "off"})
                except Exception as exc:
                    errors.append(exc)
                finally:
                    done.set()

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not done.is_set() and time.monotonic() < deadline:
                panel.refresh_badge()
                root.update()
                time.sleep(0.005)
            self.assertTrue(done.is_set(), "Worker thread deadlocked with Tk main thread!")
            self.assertEqual(errors, [])
            panel._drain_mode_queue()
            self.assertIn("black", modes)
