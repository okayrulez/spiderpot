"""Carry a single account-authenticated Spiderpot TLS session over HTTPS."""

from http.client import HTTPException, HTTPSConnection
import json
import select
import socket
import threading
import time
from urllib.parse import urlsplit

from spiderpot_account import ORIGIN, TOKEN, trusted_service

_SERVICE = urlsplit(ORIGIN).hostname
_CHUNK = 256 * 1024
_FAILURES = (OSError, HTTPException, ValueError)


class _Channel:
    """One persistent connection per direction. Never resend ambiguous writes."""

    def __init__(self, account, timeout=12):
        self.connection = HTTPSConnection(_SERVICE, timeout=timeout)
        self.account = account

    def post(self, operation, *, pin=None, relay=None, data=b""):
        if not trusted_service() or operation not in ("accept", "send", "poll", "close"):
            raise ValueError("Invalid relay configuration")
        headers = {"Authorization": f"{self.account.scheme} {self.account.token}",
                   "X-Spiderpot-Role": "publisher", "Cache-Control": "no-store"}
        if operation == "accept":
            headers["Content-Type"] = "application/json"
            data = json.dumps({"pin": pin}).encode()
        else:
            if not isinstance(relay, str) or not TOKEN.fullmatch(relay):
                raise ValueError("Invalid relay")
            headers["X-Spiderpot-Relay"] = relay
            if operation == "send":
                if not 0 < len(data) <= _CHUNK:
                    raise ValueError("Invalid relay packet")
                headers["Content-Type"] = "application/octet-stream"
        self.connection.request("POST", "/v1/computers/relay/" + operation, data, headers)
        with self.connection.getresponse() as response:
            if response.status == 204:
                response.read()
                return None
            if response.status != 200 or operation not in ("accept", "poll"):
                raise ConnectionError("Relay unavailable")
            if operation == "poll":
                if response.headers.get_content_type() != "application/octet-stream":
                    raise ValueError("Invalid relay packet")
                chunk = response.read(_CHUNK + 1)
                if not 0 < len(chunk) <= _CHUNK:
                    raise ValueError("Invalid relay size")
                return chunk
            payload = json.loads(response.read(1024))
            if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not TOKEN.fullmatch(payload["id"]):
                raise ValueError("Invalid relay response")
            return payload["id"]

    def interrupt(self):
        sock = self.connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.connection.close()


class PublisherRelay:
    def __init__(self, host):
        self.host = host
        self.presence = host.presence
        self.stopped = threading.Event()
        self.listener = _Channel(self.presence.account)
        self.active = None
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.status = "İnternet aktarımı kontrol ediliyor…"
        self._ready_until = 0

    @property
    def ready(self):
        return (not self.stopped.is_set() and self.presence.live
                and time.monotonic() < self._ready_until)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.listener.interrupt()
        active = self.active
        if active is not None:
            active.stop()

    def _accept(self):
        try:
            while not self.stopped.is_set():
                if not self.presence.live or self.host.connected:
                    self._ready_until = 0
                    self.stopped.wait(0.4)
                    continue
                try:
                    relay_id = self.listener.post("accept", pin=self.host.pin)
                    self._ready_until = time.monotonic() + 12
                    self.status = "iPhone’da Bilgisayarlarım listesini yenileyip bu PC’yi seç."
                    if relay_id is None:
                        continue
                    try:
                        if not self.stopped.is_set() and self.presence.live and not self.host.connected:
                            self.active = _Session(self, relay_id)
                            self.active.run()
                    finally:
                        self.active = None
                        self._ready_until = 0
                        self.status = "İnternet aktarımı kontrol ediliyor…"
                        # A broken send/receive channel must not swallow the close signal,
                        # and closing an old room must not delay re-arming /accept.
                        def close_room(room=relay_id, account=self.presence.account):
                            closing = _Channel(account, timeout=3)
                            try:
                                closing.post("close", relay=room)
                            except _FAILURES:
                                pass
                            finally:
                                closing.close()
                        if self.stopped.is_set():
                            close_room()
                        else:
                            threading.Thread(target=close_room, daemon=True).start()
                except _FAILURES:
                    self._ready_until = 0
                    self.listener.close()
                    self.status = "İnternet üzerinden bağlantı yenileniyor…"
                    self.stopped.wait(2)
        finally:
            self.listener.close()


class _Session:
    """The only plaintext endpoint is DirectHost's pinned, ticket-only TLS handler."""

    def __init__(self, owner, relay_id):
        self.owner = owner
        self.relay_id = relay_id
        self.reader = _Channel(owner.presence.account)
        self.writer = _Channel(owner.presence.account, timeout=7)
        self.done = threading.Event()
        self.server, self.stream = socket.socketpair(socket.AF_INET)
        for sock in (self.server, self.stream):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.stream.settimeout(20)

    @property
    def live(self):
        return (not self.done.is_set() and not self.owner.stopped.is_set()
                and self.owner.presence.live)

    def stop(self):
        self.done.set()
        try:
            self.stream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.reader.interrupt()
        self.writer.interrupt()

    def _receive(self):
        try:
            while self.live:
                data = self.reader.post("poll", relay=self.relay_id)
                if data and self.live:
                    self.stream.sendall(data)
        except _FAILURES:
            pass
        finally:
            self.stop()
            self.reader.close()

    def run(self):
        host = self.owner.host
        incoming = threading.Thread(target=self._receive, daemon=True)
        handler = None
        try:
            if not self.live or not host.workers.acquire(blocking=False):
                self.server.close()
                return
            try:
                handler = threading.Thread(target=host._handle, args=(self.server,),
                                           kwargs={"relayed": True}, daemon=True)
                handler.start()
            except RuntimeError:
                self.server.close()
                host.workers.release()
                raise
            incoming.start()
            while self.live:
                data = bytearray(self.stream.recv(_CHUNK))
                if not data:
                    break
                # Combine adjacent TLS records from one JPEG into a bounded HTTP request.
                while len(data) < _CHUNK and select.select([self.stream], [], [], 0.003)[0]:
                    more = self.stream.recv(_CHUNK - len(data))
                    if not more:
                        break
                    data.extend(more)
                if self.live:
                    self.writer.post("send", relay=self.relay_id, data=bytes(data))
        except _FAILURES:
            pass
        finally:
            self.stop()
            self.stream.close()
            self.writer.close()
            if incoming.ident is not None:
                incoming.join(timeout=0.5)
            if handler is not None and handler.ident is not None:
                handler.join(timeout=1.0)
