"""Explicit, account-scoped discovery and one-time screen sharing tickets."""

from dataclasses import dataclass
from http.client import HTTPException
import ipaddress
import json
import re
import socket
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from spiderpot_mail import NoRedirect, configured_url, decode_enrollment
from spiderpot_support import crypt


ORIGIN = "https://super-blueviolet-weasel-67.hostingersite.com"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,192}")
NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))


class AccountError(ValueError):
    def __init__(self, code="unavailable"):
        self.code = code
        super().__init__({
            "invalid_credentials": "Kullanıcı adını veya e-postanı ve şifreni kontrol et.",
            "username_required": "Bu adres birden çok hesapta kayıtlı. Kullanıcı adınla giriş yap.",
            "account_conflict": "Google hesabı kayıtla eşleşmedi. İlk kullandığın hesapla tekrar dene.",
            "invalid_password": "Şifreni kontrol et.",
            "invalid_google_token": "Google oturumu doğrulanamadı. Tekrar giriş yap.",
            "email_verification_required": "Google adresi doğrulanamadı. Spiderpot şifrenle giriş yap.",
            "google_unavailable": "Google ile giriş şu anda kullanılamıyor.",
            "unauthorized": "Oturum geçersiz. Çıkış yapıp yeniden giriş yap.",
            "verified_account_required": "Bu adresle iPhone’da doğrulanmış hesap yok. İki cihazda aynı hesapla giriş yap.",
            "computer_busy": "Bu PC önceki oturumdan çıkıyor. Birazdan yeniden denenecek.",
            "rate_limited": "Çok fazla deneme yapıldı. Biraz bekle.",
            "network": "Wi-Fi veya özel ağ adresi bekleniyor.",
            "origin": "Hesap hizmetinin adresi doğrulanamadı.",
        }.get(code, "Hesap hizmetine ulaşılamadı. İnternet bağlantını kontrol et."))


def trusted_service():
    # A custom mail server must never receive Spiderpot account credentials.
    return (configured_url() or ORIGIN).rstrip("/") == ORIGIN


def _post(path, body, account=None, timeout=7):
    if not trusted_service():
        raise AccountError("origin")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if account:
        headers["Authorization"] = f"{account.scheme} {account.token}"
    request = Request(f"{ORIGIN}/v1/{path}", json.dumps(body).encode("utf-8"), headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = {} if response.status == 204 else json.loads(response.read(16384))
            if not isinstance(result, dict):
                raise AccountError()
            return result
    except HTTPError as error:
        with error:
            try:
                code = json.loads(error.read(4096)).get("error")
            except (OSError, ValueError, AttributeError, HTTPException):
                code = None
            if error.code == 401 and path.startswith("computers/"):
                code = "unauthorized"
            if error.code == 403 and path == "computers/consume":
                code = "invalid_ticket"
        raise AccountError(code if isinstance(code, str) else "unavailable") from None
    except (OSError, HTTPException, ValueError):
        raise AccountError() from None


@dataclass(frozen=True, repr=False)
class Account:
    label: str
    token: str
    scheme: str = "Bearer"

    def __post_init__(self):
        if (self.scheme not in ("Bearer", "Recipient") or not isinstance(self.token, str)
                or not TOKEN.fullmatch(self.token) or not isinstance(self.label, str)
                or not self.label.strip() or not self.label.isprintable() or len(self.label) > 254):
            raise AccountError()

    @classmethod
    def login(cls, identifier=None, password=None):
        if identifier is None:
            if not trusted_service():
                raise AccountError("origin")
            from spiderpot_google import google_id_token
            result = _post("auth/google", {"idToken": google_id_token()})
        else:
            result = _post("auth/login", {"identifier": identifier.strip(), "password": password})
        user = result.get("user")
        if not isinstance(user, dict):
            raise AccountError()
        # Use the authenticated username over an optional, unverified email alias.
        return cls(user.get("username") or user.get("email"), result.get("token"))

    @classmethod
    def recipient(cls, config):
        enrolled = decode_enrollment(config.get("mail_enrollment", ""))
        if enrolled and trusted_service() and enrolled["url"].rstrip("/") == ORIGIN:
            try:
                return cls(enrolled["email"], enrolled["token"], "Recipient")
            except AccountError:
                return None
        return None

    def save(self, path):
        if self.scheme not in ("Bearer", "Recipient"):
            raise ValueError("Geçersiz oturum türü.")
        data = {"origin": ORIGIN, "token": self.token, "label": self.label, "scheme": self.scheme}
        protected = crypt(json.dumps(data).encode("utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_bytes(protected)
        temp.replace(path)

    @classmethod
    def load(cls, path):
        try:
            data = json.loads(crypt(path.read_bytes(), decrypt=True))
            if data["origin"] == ORIGIN and trusted_service():
                return cls(data["label"], data["token"], data.get("scheme", "Bearer"))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def revoke(self):
        if self.scheme == "Bearer":
            try:
                _post("logout", {}, self)
            except AccountError:
                pass  # Local credentials and the listener have already been removed.


def private_addresses(candidates):
    result = []
    for value in candidates:
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            continue
        if any(address in net for net in NETWORKS) and str(address) not in result:
            result.append(str(address))
    return result[:8]


def _announcement(pin, port, addresses, **state):
    return {"pin": pin, "name": socket.gethostname()[:40], "hosts": addresses, "port": port, **state}


class Standby:
    """Signed in with access closed: stay listed and open access when this account's phone asks.

    No port is open and no screen is captured here. `on_wake` runs on this worker
    thread, so it may only hand the event over to the Tk thread.
    """

    def __init__(self, account, addresses, on_wake):
        self.account = account
        self.addresses = addresses
        self.on_wake = on_wake
        self.stopped = threading.Event()
        self.ready = False
        self.status = "Hesabına bağlanılıyor…"
        self.thread = None
        self.farewell = None

    def start(self, pin, port, publish_lock):
        self.pin, self.port, self.lock = pin, port, publish_lock
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        announce_at = 0
        while not self.stopped.is_set():
            try:
                if time.monotonic() >= announce_at:
                    # An access window opened meanwhile owns the next announcement.
                    with self.lock:
                        if self.stopped.is_set():
                            return
                        _post("computers/announce", _announcement(
                            self.pin, self.port, private_addresses(self.addresses()), standby=True), self.account)
                    announce_at = time.monotonic() + 30
                    self.ready = True
                    self.status = "PC hesabında çevrimiçi görünüyor."
                reply = _post("computers/relay/standby", {"pin": self.pin}, self.account, timeout=12)
                wake = reply.get("wake") is True
            except AccountError as error:
                if error.code == "not_found":
                    wake = True  # A service without standby needs access to be open already.
                else:
                    self.ready = False
                    self.status = str(error)
                    announce_at = 0
                    self.stopped.wait(30 if error.code in ("unauthorized", "origin") else 5)
                    continue
            except (OSError, ValueError):
                self.status = "Ağ adresleri yenilenemedi. Tekrar denenecek."
                self.stopped.wait(5)
                continue
            if wake and not self.stopped.is_set():
                self.on_wake(self)
                return

    def stop(self, withdraw=False):
        self.stopped.set()
        self.ready = False
        if withdraw and self.thread is not None:
            # The long poll may still be waiting. Leave the list without it.
            def leave():
                with self.lock:
                    try:
                        _post("computers/stop", {"pin": self.pin}, self.account)
                    except AccountError:
                        pass
            self.farewell = threading.Thread(target=leave, daemon=True)
            self.farewell.start()


class DesktopPresence:
    """One access window. The phone keeps listing the PC for two hours after the last heartbeat."""

    def __init__(self, account, addresses):
        self.account = account
        self.addresses = addresses
        self.status = "Hesabına bağlanılıyor…"
        self.stopped = threading.Event()
        self.live_until = 0
        self.withdraw = True
        self.thread = None

    @property
    def live(self):
        return not self.stopped.is_set() and time.monotonic() < self.live_until

    def consume(self, pin, ticket):
        if not self.live:
            return "account_unavailable"
        try:
            reply = _post("computers/consume", {"pin": pin, "ticket": ticket}, self.account)
        except AccountError as error:
            if error.code in ("unauthorized", "verified_account_required"):
                self.live_until = 0
                self.status = str(error)
            if error.code == "invalid_ticket":
                return "invalid_ticket"
            return "account_unavailable"
        if reply.get("ok") is not True or not self.live:
            return "account_unavailable"
        return True

    def announce(self, pin, port):
        addresses = private_addresses(self.addresses())
        data = _announcement(pin, port, addresses, relay=True)
        started = time.monotonic()
        if _post("computers/announce", data, self.account).get("ok") is not True:
            raise AccountError()
        self.live_until = started + 90
        self.status = "PC hesabına kaydedildi."

    def start(self, pin, port, publish_lock=None):
        def publish():
            # A rapid stop/start must finish the previous /stop before the next /announce.
            with publish_lock or threading.Lock():
                if not self.stopped.is_set():
                    self._run(pin, port)
        self.thread = threading.Thread(target=publish, daemon=True)
        self.thread.start()

    def _run(self, pin, port):
        try:
            while not self.stopped.is_set():
                try:
                    self.announce(pin, port)
                except AccountError as error:
                    self.status = str(error)
                    if error.code in ("unauthorized", "verified_account_required", "computer_busy", "origin"):
                        self.live_until = 0
                except (OSError, ValueError):
                    self.status = "Ağ adresleri yenilenemedi. Tekrar denenecek."
                if self.stopped.wait(30 if self.live else 5):
                    return
        finally:
            self.live_until = 0
            if self.withdraw:
                try:
                    _post("computers/stop", {"pin": pin}, self.account)
                except AccountError:
                    pass  # Lease expiry also handles network loss and process termination.

    def stop(self):
        self.stopped.set()
