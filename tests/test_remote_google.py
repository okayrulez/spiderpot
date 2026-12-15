"""Exercise the local browser handoff only. No browser, Google or identity service."""

import base64
from http.client import HTTPConnection
import json
import unittest

from spiderpot_google import CLIENT_ID, _LoginServer


class GoogleHandoffTests(unittest.TestCase):
    def setUp(self):
        self.server = _LoginServer(0)
        self.addCleanup(self.server.server_close)
        self.host = f"localhost:{self.server.server_port}"
        self.path = "/login/" + self.server.state

    def request(self, method, path, body=None, **headers):
        # Connect to IPv4 loopback directly. The browser sends a localhost Host header.
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body, {"Host": self.host, **headers})
            self.server.handle_request()
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def proof(self, **overrides):
        # Synthetic, unsigned fixture. The desktop only checks browser-session binding.
        claims = {"nonce": self.server.nonce, "aud": CLIENT_ID, **overrides}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        return "fixture." + payload + ".dummy"

    def complete(self, proof, path="/complete", **overrides):
        headers = {"Origin": self.server.origin, "Content-Type": "application/json",
                   "X-Spiderpot-State": self.server.state}
        headers.update(overrides)
        return self.request("POST", path, json.dumps({"idToken": proof}), **headers)[0]

    def test_local_page_requires_current_host_and_state(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.server.origin, "http://" + self.host)
        self.assertEqual(self.request("GET", "/login/stale")[0], 404)
        self.assertEqual(self.request("GET", self.path, Host="example.invalid")[0], 404)
        status, headers, body = self.request("GET", self.path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("nonce-" + self.server.nonce, headers["Content-Security-Policy"])
        for value in (self.server.nonce, self.server.state, CLIENT_ID):
            self.assertIn(value.encode(), body)
        self.assertIsNone(self.server.result)

    def test_rejects_wrong_origin_state_host_path_and_content_type(self):
        for changes in ({"Origin": "https://example.invalid"}, {"Origin": ""},
                        {"X-Spiderpot-State": "stale"}, {"Host": "example.invalid"},
                        {"path": "/other"}, {"Content-Type": "text/plain"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.complete(self.proof(), **changes), 403)
                self.assertIsNone(self.server.result)

    def test_nonce_and_audience_must_both_match(self):
        for changes in ({"nonce": "previous-session"}, {"aud": "other-client"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.complete(self.proof(**changes)), 403)
                self.assertIsNone(self.server.result)

    def test_malformed_or_oversized_proof_does_not_consume_session(self):
        for value in (None, "", "malformed", "fixture.A.dummy", "x" * 16385):
            self.assertEqual(self.complete(value), 400)
            self.assertIsNone(self.server.result)

    def test_matching_handoff_accepted_once_and_never_overwritten(self):
        proof = self.proof()
        self.assertEqual(self.complete(proof), 204)
        self.assertEqual(self.server.result, proof)
        self.assertEqual(self.complete(proof), 403)
        self.assertEqual(self.complete(self.proof(sub="different")), 403)
        self.assertEqual(self.server.result, proof)

    def test_native_pkce_callback_and_token_exchange(self):
        import io
        import os
        import tempfile
        from unittest.mock import patch
        import spiderpot_google as gmod
        from spiderpot_support import crypt

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SPIDERPOT_TEST_DATA": tmp}):
            with gmod._PKCEServer() as pkce:
                pending = gmod._pending_oauth_file()
                pending.parent.mkdir(parents=True, exist_ok=True)
                pending.write_bytes(crypt(json.dumps({
                    "port": pkce.server_port,
                    "state": pkce.state,
                    "secret": pkce.secret,
                }).encode("utf-8")))
                bad_uri = f"{gmod.NATIVE_REDIRECT}?code=auth1234&state=wrong"
                self.assertFalse(gmod.deliver_oauth_callback(bad_uri))
                good_uri = f"{gmod.NATIVE_REDIRECT}?code=auth1234&state={pkce.state}"
                import threading
                t = threading.Thread(target=pkce.handle_request, daemon=True)
                t.start()
                self.assertTrue(gmod.deliver_oauth_callback(good_uri))
                t.join(timeout=3)
                self.assertEqual(pkce.code, "auth1234")
                claims = {"nonce": pkce.nonce, "aud": gmod.NATIVE_CLIENT_ID}
                jwt_payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
                fake_jwt = f"hdr.{jwt_payload}.sig"
                with patch("spiderpot_google.build_opener") as opener:
                    opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(
                        json.dumps({"id_token": fake_jwt}).encode("utf-8")
                    )
                    self.assertEqual(gmod._exchange_pkce_code("auth1234", "verifier", pkce.nonce), fake_jwt)
