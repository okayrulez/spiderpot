import json
import os
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from spiderpot_account import Account, AccountError, DesktopPresence, Standby
from spiderpot_remote import DirectHost
import spiderpot_remote_panel as panel_mod
from spiderpot_support import crypt

PIN = "a" * 64


class StandbyTests(unittest.TestCase):
    def setUp(self):
        self.account = Account("user", "S" * 43)

    def run_standby(self, replies, on_wake=None):
        """Drive the worker with scripted replies and stop it after the last one."""
        standby = Standby(self.account, lambda: ["192.168.1.2"], on_wake or Mock())
        calls = []

        def post(path, body, account, timeout=7):
            calls.append((path, body))
            if path != "computers/relay/standby":
                return {"ok": True}
            reply = replies.pop(0)
            if not replies:
                standby.stopped.set() if reply == {"wake": False} else None
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch("spiderpot_account._post", side_effect=post), \
                patch.object(standby.stopped, "wait", return_value=False):
            standby.start(PIN, 49756, threading.Lock())
            standby.thread.join(timeout=3)
        self.assertFalse(standby.thread.is_alive())
        return standby, calls

    def test_request_from_the_phone_is_handed_over_once(self):
        wake = Mock()
        standby, calls = self.run_standby([{"wake": False}, {"wake": True}], wake)
        wake.assert_called_once_with(standby)
        self.assertEqual([path for path, _ in calls],
                         ["computers/announce", "computers/relay/standby", "computers/relay/standby"])
        self.assertIs(calls[0][1]["standby"], True)
        self.assertNotIn("relay", calls[0][1])

    def test_outage_announces_again_and_an_old_service_opens_access(self):
        wake = Mock()
        _, calls = self.run_standby([AccountError(), AccountError("not_found")], wake)
        self.assertEqual([path for path, _ in calls].count("computers/announce"), 2)
        wake.assert_called_once()

    def test_stopping_before_the_answer_never_opens_access(self):
        wake = Mock()
        standby = Standby(self.account, lambda: [], wake)

        def post(path, body, account, timeout=7):
            standby.stop()
            return {"wake": True}

        with patch("spiderpot_account._post", side_effect=post):
            standby.start(PIN, 49756, threading.Lock())
            standby.thread.join(timeout=3)
        wake.assert_not_called()


class PanelStandbyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for item in (patch.dict(os.environ, SPIDERPOT_TEST_DATA=tmp.name),
                     patch.object(Standby, "start"), patch.object(DesktopPresence, "start"),
                     patch.object(DirectHost, "start_relay"),
                     patch.object(DirectHost, "_listen", side_effect=OSError(10048, "busy")),
                     patch("spiderpot_account._post", return_value={"ok": True})):
            item.start()
            self.addCleanup(item.stop)
        self.saved = Path(tmp.name) / "direct-remote" / "auto-share.bin"
        Account("user", "S" * 43).save(self.saved.with_name("account.bin"))
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        app = SimpleNamespace(root=self.root, config={}, is_active=False, pending_mode=None, active_mode=None)
        self.panel = panel_mod.RemotePanel(app)
        self.addCleanup(self.panel.destroy)

    def wake(self, source=None):
        self.panel._wake_queue.put(source or self.panel.standby)
        self.panel.after_cancel(self.panel._mode_timer)
        self.panel._drain_mode_queue()
        self.root.update()

    def test_phone_request_opens_access_without_anyone_at_the_pc(self):
        panel = self.panel
        panel.enter_standby()
        self.assertIsNone(panel.host)
        self.assertEqual(panel.toggle.cget("text"), "Uzaktan erişimi kapat")
        panel.standby.ready = True
        panel.refresh_badge()
        self.assertIn("kendiliğinden açılır", panel.status.cget("text"))
        with patch.object(panel_mod.messagebox, "showerror") as dialog:
            self.wake()
        dialog.assert_not_called()
        self.assertIsNotNone(panel.host)
        self.assertIsNone(panel.standby)
        self.assertFalse(panel.capture_blocked)
        self.assertTrue(panel.host.account_control)

    def test_access_returns_to_standby_when_the_phone_leaves(self):
        panel = self.panel
        panel.enter_standby()
        self.wake()
        host, presence = panel.host, panel.host.presence
        host.session = object()
        panel.refresh_badge()
        self.assertIsNone(panel._idle_since)
        host.session = None
        panel.refresh_badge()
        self.assertIs(panel.host, host)
        panel._idle_since = time.monotonic() - panel_mod.IDLE_SECONDS - 1
        panel.refresh_badge()
        self.assertIsNone(panel.host)
        self.assertIsNotNone(panel.standby)
        self.assertFalse(presence.withdraw, "The PC must stay on the phone's list")
        self.assertTrue(panel.load_auto_share()["enabled"])

    def test_turning_access_off_wins_over_a_pending_request_and_is_remembered(self):
        panel = self.panel
        panel.enter_standby()
        old = panel.standby
        panel.toggle_access()
        self.assertIsNone(panel.standby)
        self.wake(old)
        self.assertIsNone(panel.host)
        self.assertFalse(panel.load_auto_share()["enabled"])
        panel.apply_permission_checkboxes()
        self.assertFalse(panel.load_auto_share()["enabled"])
        panel.toggle_access()
        self.assertIsNotNone(panel.standby)
        self.assertTrue(panel.load_auto_share()["enabled"])

    def test_a_pause_saved_by_an_older_version_no_longer_hides_the_pc(self):
        self.saved.write_bytes(crypt(json.dumps(
            {"enabled": False, "control": True, "mouse": True, "keyboard": False}).encode()))
        self.assertEqual(self.panel.load_auto_share(),
                         {"enabled": True, "control": True, "mouse": True, "keyboard": False})


if __name__ == "__main__":
    unittest.main()
