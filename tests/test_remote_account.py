import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from spiderpot_account import Account, AccountError, DesktopPresence, ORIGIN, _post, private_addresses
from spiderpot_mail import NoRedirect, encode_enrollment


class AccountTests(unittest.TestCase):
    def setUp(self):
        service = patch("spiderpot_account.configured_url", return_value=ORIGIN)
        self.origin = service.start()
        self.addCleanup(service.stop)
        self.session = Account("user", "S"*43)

    def test_login_and_windows_protected_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "direct-remote" / "session.bin"
            with patch("spiderpot_account._post", return_value={
                "token": self.session.token, "user": {"username": "user", "email": "alias@example.org"}
            }) as submit:
                account = Account.login(" user ", " fixture ")
                submit.assert_called_once_with("auth/login", {"identifier": "user", "password": " fixture "})
            self.assertEqual(account, self.session)
            account.save(path)
            self.assertNotIn(account.token.encode(), path.read_bytes())
            self.assertEqual(account, Account.load(path))
            self.origin.return_value = ORIGIN + ".invalid"
            self.assertIsNone(Account.load(path))
            self.origin.return_value = ORIGIN
            path.write_bytes(b"unreadable")
            self.assertIsNone(Account.load(path))

    def test_google_uses_the_backend_verified_identity(self):
        with patch("spiderpot_google.google_id_token", return_value="test-proof"), \
                patch("spiderpot_account._post", return_value={
                    "user": {"email": "user@example.org"}, "token": self.session.token
                }) as submit:
            account = Account.login()
            submit.assert_called_once_with("auth/google", {"idToken": "test-proof"})
            self.assertEqual(account.label, "user@example.org")
            self.assertEqual(account.scheme, "Bearer")
            account.revoke()
            submit.assert_called_with("logout", {}, account)

    def test_only_enrolled_mail_on_trusted_origin_is_accepted(self):
        data = {"email": "verified@example.org", "token": "T"*43, "url": ORIGIN}
        def from_data(**changes):
            return Account.recipient({"mail_enrollment": encode_enrollment({**data, **changes})})
        self.assertIsNone(Account.recipient({}))
        self.assertIsNone(from_data(url="https://example.org"))
        self.assertIsNone(from_data(token=""))
        self.assertEqual(from_data().scheme, "Recipient")
        with patch("spiderpot_account._post") as submit:
            from_data().revoke()
            submit.assert_not_called()
        self.origin.return_value = "https://example.org"
        self.assertIsNone(from_data())
        with patch("spiderpot_account.build_opener") as opener, self.assertRaises(AccountError):
            Account.login("user", "fixture")
        opener.assert_not_called()

    def test_credentials_never_follow_redirects(self):
        self.origin.return_value = ""
        with patch("spiderpot_account.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(ORIGIN, 307, "redirect", {}, io.BytesIO(b""))
            with self.assertRaises(AccountError):
                _post("computers/stop", {"pin": "a"*64}, self.session)
            handler = opener.call_args.args[0]
            self.assertIsInstance(handler, NoRedirect)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, ORIGIN + "/v1/computers/stop")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + self.session.token)
            self.assertIsNone(handler.redirect_request(request, None, 307, "", {}, "https://example.org"))

    def test_forbidden_ticket_never_returns_a_remote_error_body(self):
        with patch("spiderpot_account.build_opener") as opener:
            body = json.dumps({"error": "not_displayable"}).encode()
            opener.return_value.open.side_effect = HTTPError(ORIGIN, 403, "", {}, io.BytesIO(body))
            presence = DesktopPresence(self.session, lambda: [])
            presence.live_until = time.monotonic() + 90
            self.assertEqual(presence.consume("a"*64, "T"*43), "invalid_ticket")

    def test_address_scope_and_presence_lifecycle(self):
        candidates = ["1.1.1.1", "::1", "127.0.0.1", "0.0.0.0", "192.168.1.2", "169.254.1.2",
                      "192.168.1.2", "100.64.12.10", "example.org", "10.0.0.7", "172.20.0.2",
                      "100.128.0.2", "172.32.0.1", "224.0.0.1"]
        expected = ["192.168.1.2", "100.64.12.10", "10.0.0.7", "172.20.0.2"]
        self.assertEqual(private_addresses(candidates), expected)
        presence = DesktopPresence(self.session, lambda: candidates)
        pin = "a"*64
        self.assertFalse(presence.live)
        with patch("spiderpot_account._post", return_value={"ok": True}) as submit, \
                patch("spiderpot_account.socket.gethostname", return_value="test-pc"):
            presence.announce(pin, 49756)
            self.assertTrue(presence.live)
            submit.assert_called_once_with("computers/announce", {
                "pin": pin, "name": "test-pc", "port": 49756, "hosts": expected, "relay": True
            }, self.session)
            presence.stop()
            self.assertFalse(presence.live)
            self.assertEqual(presence.consume(pin, "T"*43), "account_unavailable")
            submit.assert_called_once()

    def test_relay_announcement_without_private_ipv4(self):
        presence = DesktopPresence(self.session, lambda: ["::1", "192.0.2.1"])
        with patch("spiderpot_account._post", return_value={"ok": True}) as submit, \
                patch("spiderpot_account.socket.gethostname", return_value="test-pc"):
            presence.announce("a"*64, 49756)
            data = submit.call_args.args[1]
            self.assertEqual(data["hosts"], [])
            self.assertIs(data["relay"], True)
            self.assertTrue(presence.live)

    def test_heartbeat_stops_on_user_request(self):
        presence = DesktopPresence(self.session, lambda: ["10.0.0.1"])
        with patch("spiderpot_account._post", return_value={"ok": True}) as submit, \
                patch.object(presence.stopped, "wait", return_value=True) as wait:
            presence._run("a"*64, 49756)
            wait.assert_called_once_with(30)
            self.assertFalse(presence.live)
            self.assertEqual([item.args[0] for item in submit.call_args_list], ["computers/announce", "computers/stop"])
