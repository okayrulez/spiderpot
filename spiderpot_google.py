"""Interactive Google sign-in for the visible Windows sharing panel."""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import socket
import time
import webbrowser


# Public Web client ID. The account service verifies the signed token and its audience.
CLIENT_ID = "942639326530-10vmvet8h7213jp5jtkcosg8dov7e5hv.apps.googleusercontent.com"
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


def google_id_token():
    try:
        with _LoginServer(PORT) as server:
            if not webbrowser.open(server.origin + "/login/" + server.state, new=2):
                raise ValueError("Google giriş sayfası açılamadı.")
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                server.handle_request()
                if server.result:
                    return server.result
    except OSError:
        raise ValueError("Yerel giriş penceresi açılamadı. Açık Google girişini tamamlayıp tekrar dene.") from None
    raise ValueError("Google girişinin süresi doldu. Tekrar dene.")
