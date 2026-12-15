import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
import uuid

import Spiderpot
from Assets import Spiderpot_Core as core
import spiderpot_upgrade as upgrade


class PhoneWindowTests(unittest.TestCase):
    def setUp(self):
        # Never signal an installed copy, access its settings, or create a real window.
        prefix = "Local\\Spiderpot.Test." + uuid.uuid4().hex
        for change in (patch.object(upgrade, "PHONE_EVENT", prefix + ".Phone", create=True),
                       patch.object(upgrade, "RUNTIME_MUTEXES", (prefix + ".Runtime",)),
                       patch.object(Spiderpot, "config_path"),
                       patch.object(Spiderpot, "load_config", return_value={}),
                       patch.object(core, "set_dpi_awareness"),
                       patch.object(Spiderpot.tk, "Tk"),
                       patch.object(Spiderpot.messagebox, "showinfo")):
            change.start()
            self.addCleanup(change.stop)
        Spiderpot.config_path.return_value.is_file.return_value = True
        self.root = Spiderpot.tk.Tk.return_value
        self.root.after_idle.side_effect = lambda callback, *args: callback(*args)

    def app(self):
        app = core.SpiderpotApp.__new__(core.SpiderpotApp)
        app.root = self.root
        app.closed = app.is_active = False
        app.pending_mode = None
        app.remote_panel = Mock()
        app.remote_panel.winfo_exists.return_value = True
        app.remote_panel.attributes.return_value = False
        app.stop_system = Mock()
        return app

    def test_first_launch_opens_only_panel(self):
        app = self.app()
        panel, app.remote_panel = app.remote_panel, None
        Spiderpot.config_path.return_value.is_file.return_value = False
        with patch.object(core, "SpiderpotApp", return_value=app), \
                patch("spiderpot_remote_panel.RemotePanel", return_value=panel) as constructor, \
                patch.object(sys, "argv", ["Spiderpot", "--phone"]):
            Spiderpot.main()
            constructor.assert_called_once_with(app)
        app.remote_panel.deiconify.assert_called_once()
        app.remote_panel.lift.assert_called_once()
        app.remote_panel.focus_force.assert_called_once()
        app.remote_panel.toggle_host.assert_not_called()
        app.remote_panel.login.assert_not_called()
        app.remote_panel.update_account_control.assert_not_called()
        app.stop_system.assert_not_called()

    def test_another_process_can_only_request_a_local_window(self):
        self.assertTrue(upgrade.PHONE_EVENT.startswith("Local\\"))
        with upgrade.PhoneSignal() as signal:
            subprocess.run([sys.executable, "-B", "-c",
                            "import sys, spiderpot_upgrade as api; api.PHONE_EVENT = sys.argv[1]; "
                            "sys.exit(0 if api.PhoneSignal.request() else 1)", upgrade.PHONE_EVENT],
                           check=True, timeout=20)
            self.assertTrue(signal.take())
            self.assertFalse(signal.take())
        self.assertFalse(upgrade.PhoneSignal.request())

    def test_running_app_gets_one_local_signal_and_preserves_privacy(self):
        app = self.app()
        lock = upgrade.RuntimeLock()
        self.addCleanup(lock.close)
        with upgrade.PhoneSignal() as signal:
            self.assertFalse(signal.take())
            with patch.object(core, "SpiderpotApp") as second, patch.object(sys, "argv", ["Spiderpot", "--phone"]):
                Spiderpot.main()
                second.assert_not_called()
                Spiderpot.load_config.assert_not_called()
                Spiderpot.messagebox.showinfo.assert_not_called()
            app.is_active = True
            app.poll_phone(signal)
            app.is_active, app.pending_mode = False, "black"
            app.poll_phone(signal)
            app.stop_system.assert_not_called()
            app.remote_panel.deiconify.assert_not_called()
            app.pending_mode = None
            app.poll_phone(signal)
            app.poll_phone(signal)
            app.remote_panel.deiconify.assert_called_once()
            app.remote_panel.lift.assert_called_once()
            app.remote_panel.focus_force.assert_called_once()
            self.assertFalse(signal.take())
            app.remote_panel.toggle_host.assert_not_called()

    def test_regular_run_does_not_open_panel(self):
        app = self.app()
        with patch.object(core, "SpiderpotApp", return_value=app), patch.object(sys, "argv", ["Spiderpot", "--run"]):
            Spiderpot.main()
        app.remote_panel.deiconify.assert_not_called()
        app.remote_panel.toggle_host.assert_not_called()
