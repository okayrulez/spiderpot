"""Interactive Google sign-in for the visible Windows sharing panel."""
import base64
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, build_opener
import webbrowser
import winreg

from spiderpot_mail import NoRedirect
from spiderpot_support import crypt, data_dir


# Public Web client ID. The account service verifies the signed token and its audience.
CLIENT_ID = "942639326530-10vmvet8h7213jp5jtkcosg8dov7e5hv.apps.googleusercontent.com"
# Public RFC 8252 Native OAuth client ID (PKCE + reversed custom URI scheme, no JS origin restriction).
NATIVE_CLIENT_ID = "942639326530-jo2025dhb1tfi4th7i4uqn9mvsodaom7.apps.googleusercontent.com"
NATIVE_SCHEME = "com.googleusercontent.apps.942639326530-jo2025dhb1tfi4th7i4uqn9mvsodaom7"
NATIVE_REDIRECT = NATIVE_SCHEME + ":/oauthredirect"
PORT = 49757
PAGE = """<!doctype html><html lang="tr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Spiderpot | Bilgisayarını bağla</title>
<style nonce="@nonce">
body{margin:0;background:#101116;color:#fff;font:16px/1.55 system-ui;display:grid;place-items:center;min-height:100vh}
main{max-width:398px;padding:32px;border-radius:24px;background:#1a1b22;margin:16px}
strong{color:#ff5263}h1{font-size:27px;line-height:1.2;letter-spacing:-.6px}
p{color:#c3c5ce}#button{min-height:44px}small{color:#adb0b9}
</style><main><strong>◉ Spiderpot</strong>
<h1>Bilgisayarını hesabına bağla</h1>
<p id="state">iPhone’da kullandığın Google hesabını seç. Ekranın yalnızca Windows’ta erişimi açtığında paylaşılır.</p>
<div id="button"></div><small>Giriş için 3 dakikan var. Şifreni yalnızca Google’a gir.</small></main>
<script nonce="@nonce">
const statusText = document.getElementById("state");
function failed(){statusText.textContent="Giriş tamamlanamadı. Spiderpot’a dönüp tekrar dene."}
async function receive(result){
  try{
    const response = await fetch("/complete", {method:"POST",credentials:"omit",redirect:"error",
      headers:{"Content-Type":"application/json","X-Spiderpot-State":"@state"},
      body:JSON.stringify({idToken:result.credential})});
    if(!response.ok) return failed();
    document.querySelector("#button").replaceChildren();
    document.querySelector("small").hidden=true;
    statusText.textContent="Google yanıtı alındı. Sonucu görmek için Windows’ta Spiderpot’a dön. Bu sekmeyi kapatabilirsin.";
  }catch(e){failed()}
}
function start(){
  google.accounts.id.initialize({client_id:"@client",nonce:"@nonce",callback:receive,auto_select:false});
  google.accounts.id.renderButton(document.getElementById("button"),
    {theme:"outline",size:"large",shape:"pill",text:"continue_with",locale:"tr"});
}
const sdk=document.createElement("script");
sdk.onload=start;sdk.onerror=failed;sdk.src="https://accounts.google.com/gsi/client?hl=tr";
document.head.appendChild(sdk);
</script></html>"""


class _LoginServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), _LoginPage)
        self.origin = f"http://localhost:{self.server_port}"
        self.state = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(32)
        self.result = None
        self.timeout = 1

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def handle_error(self, request, client_address):
        # Do not log requests, credentials or one-time URLs.
        pass


class _LoginPage(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _local(self):
        return self.headers.get("Host") == f"localhost:{self.server.server_port}"

    def _reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                         f"script-src 'nonce-{self.server.nonce}' https://accounts.google.com/gsi/client; "
                         f"style-src 'nonce-{self.server.nonce}' https://accounts.google.com/gsi/style; "
                         "frame-src https://accounts.google.com/gsi/; "
                         "connect-src 'self' https://accounts.google.com/gsi/")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if not self._local() or self.path != "/login/" + self.server.state:
            return self._reply(404)
        page = PAGE.replace("@client", CLIENT_ID).replace("@nonce", self.server.nonce)
        self._reply(200, page.replace("@state", self.server.state).encode())

    def do_POST(self):
        if (not self._local() or self.path != "/complete" or self.headers.get("Origin") != self.server.origin
                or self.headers.get("X-Spiderpot-State") != self.server.state
                or self.headers.get_content_type() != "application/json"
                or self.headers.get("Transfer-Encoding") or self.server.result is not None):
            return self._reply(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 17000:
                return self._reply(400)
            token = json.loads(self.rfile.read(length))["idToken"]
            if len(token) > 16384 or not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
                return self._reply(400)
            # Bind to this browser interaction. Signature and identity are verified
            # independently by /v1/auth/google, never by trusting this decoded JSON.
            claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
            if claims["nonce"] != self.server.nonce or claims["aud"] != CLIENT_ID:
                return self._reply(403)
        except (ValueError, KeyError, TypeError, RecursionError):
            return self._reply(400)
        self.server.result = token
        self._reply(204)


def _pending_oauth_file():
    return data_dir() / "direct-remote" / "oauth-pending.bin"


def _callback_command():
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable, "--oauth-callback", "%1"])
    entry = Path(__file__).resolve().with_name("Spiderpot.py")
    return subprocess.list2cmdline([sys.executable, str(entry), "--oauth-callback", "%1"])


def _register_scheme():
    base = rf"Software\Classes\{NATIVE_SCHEME}"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Spiderpot Google OAuth")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as cmd:
        winreg.SetValueEx(cmd, "", 0, winreg.REG_SZ, _callback_command())


def _unregister_scheme():
    base = rf"Software\Classes\{NATIVE_SCHEME}"
    for sub in (r"\shell\open\command", r"\shell\open", r"\shell", ""):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, base + sub)
        except OSError:
            pass


class _PKCECallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if (self.path != "/oauth-code"
                or self.headers.get("X-Spiderpot-Secret") != self.server.secret
                or self.server.code is not None):
            self.send_response(403)
            self.end_headers()
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            code = payload.get("code", "")
            if payload.get("state") != self.server.state or not isinstance(code, str) or not 4 <= len(code) <= 2048:
                raise ValueError
        except (ValueError, TypeError):
            self.send_response(400)
            self.end_headers()
            return
        self.server.code = code
        self.send_response(204)
        self.end_headers()


class _PKCEServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _PKCECallbackHandler)
        self.state = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(32)
        self.secret = secrets.token_urlsafe(32)
        self.code = None
        self.timeout = 1


def deliver_oauth_callback(raw_uri):
    """Receive the OS custom-URI callback and hand the one-time code to the local listener."""
    try:
        parsed = urlsplit(raw_uri)
        if parsed.scheme.lower() != NATIVE_SCHEME.lower() or parsed.path != "/oauthredirect":
            return False
        params = parse_qs(parsed.query)
        code = (params.get("code") or [""])[0]
        state = (params.get("state") or [""])[0]
        if not code or not state:
            return False
        pending = json.loads(crypt(_pending_oauth_file().read_bytes(), decrypt=True))
        if pending.get("state") != state:
            return False
        conn = HTTPConnection("127.0.0.1", int(pending["port"]), timeout=3)
        try:
            body = json.dumps({"code": code, "state": state}).encode("utf-8")
            conn.request("POST", "/oauth-code", body, {
                "Content-Type": "application/json",
                "X-Spiderpot-Secret": pending["secret"],
            })
            resp = conn.getresponse()
            resp.read()
            return resp.status == 204
        finally:
            conn.close()
    except Exception:
        return False


def _exchange_pkce_code(code, verifier, expected_nonce):
    form = urlencode({
        "grant_type": "authorization_code",
        "client_id": NATIVE_CLIENT_ID,
        "redirect_uri": NATIVE_REDIRECT,
        "code": code,
        "code_verifier": verifier,
    }).encode("utf-8")
    req = Request("https://oauth2.googleapis.com/token", form, {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    })
    with build_opener(NoRedirect()).open(req, timeout=12) as resp:
        data = json.loads(resp.read(32768))
    token = data.get("id_token", "")
    if not isinstance(token, str) or len(token) > 16384 or not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
        raise ValueError("Google kimlik yanıtı doğrulanamadı.")
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
    if claims.get("aud") != NATIVE_CLIENT_ID or claims.get("nonce") != expected_nonce:
        raise ValueError("Google oturum eşleşmesi doğrulanamadı.")
    return token


def google_id_token():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    pending_file = _pending_oauth_file()
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        _register_scheme()
        with _PKCEServer() as server:
            pending_data = {"port": server.server_port, "state": server.state, "secret": server.secret}
            pending_file.write_bytes(crypt(json.dumps(pending_data).encode("utf-8")))
            auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
                "client_id": NATIVE_CLIENT_ID,
                "redirect_uri": NATIVE_REDIRECT,
                "response_type": "code",
                "scope": "openid email",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": server.state,
                "nonce": server.nonce,
                "prompt": "select_account",
            })
            if not webbrowser.open(auth_url, new=2):
                raise ValueError("Google giriş sayfası açılamadı.")
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                server.handle_request()
                if server.code:
                    return _exchange_pkce_code(server.code, verifier, server.nonce)
    except OSError:
        raise ValueError("Yerel giriş penceresi açılamadı. E-posta koduyla giriş seçeneğini de kullanabilirsin.") from None
    finally:
        pending_file.unlink(missing_ok=True)
        _unregister_scheme()
    raise ValueError("Google girişinin süresi doldu. Tarayıcıda uygulama açma onayı sorulduysa Aç’a bas veya E-posta koduyla giriş yap.")
