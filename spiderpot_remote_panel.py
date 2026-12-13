"""Local consent, session status and capture/input adapters for screen sharing."""

import ctypes
import io
import ipaddress
from queue import Empty, SimpleQueue
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import ImageGrab, ImageTk
import psutil
import qrcode

from spiderpot_account import Account, DesktopPresence
from spiderpot_remote import DirectHost, PORT, checked_host, encode_pairing
from spiderpot_support import crypt, data_dir, resource

try:
    from spiderpot_router import RouterMapping
except ModuleNotFoundError as error:
    if error.name != "miniupnpc":
        raise
    RouterMapping = None


def available_hosts(supports_ipv6):
    public = []
    local = []
    stats = psutil.net_if_stats()
    for interface, entries in psutil.net_if_addrs().items():
        if interface not in stats or not stats[interface].isup:
            continue
        for entry in entries:
            if entry.family != socket.AF_INET and not (supports_ipv6 and entry.family == socket.AF_INET6):
                continue
            address = ipaddress.ip_address(entry.address.split("%")[0])
            if address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified:
                continue
            if address.is_global and not address.is_reserved:
                public.append(str(address))
            elif address.version == 4:
                local.append(str(address))
    return list(dict.fromkeys(public)), list(dict.fromkeys(local))


class RemotePanel(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.host = None
        self.badge = None
        self.qr_expiry = None
        self.badge_timer = None
        self.image = None
        self.capture_blocked = True
        self.mapping = None
        self.mapping_job = None
        self.mapping_timer = None
        self.publish_lock = threading.Lock()
        self.session_path = data_dir() / "direct-remote" / "account.bin"
        self.account = Account.load(self.session_path)
        self.login_job = None
        self.displayed_session = None
        self.title("Spiderpot · Telefon eşleştir")
        self.iconbitmap(str(resource("Assets/spiderpot.ico")))
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.hide)
        body = ttk.Frame(self, padding=20)
        body.pack(fill="both", expand=True)
        header = tk.Frame(body, bg="#112539", padx=16, pady=12)
        header.pack(fill="x", pady=(0, 14))
        tk.Label(header, text="iPhone’da canlı ekran", font=("Segoe UI", 16, "bold"),
                 bg="#112539", fg="white").pack(anchor="w")
        tk.Label(header, text="Telefondaki hesabınla giriş yap ve erişimi aç. iPhone’da "
                 "Bilgisayarlar listesinden bu PC’yi seç. Farklı ağlarda da bağlanabilirsin.",
                 justify="left", bg="#112539", fg="#c9e2ed", wraplength=404).pack(anchor="w", pady=(4, 0))
        self.account_area = ttk.Frame(body)
        self.account_area.pack(fill="x")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=12)
        self.toggle = ttk.Button(row, text="Erişimi aç", command=self.toggle_host)
        self.toggle.pack(side="left")
        self.legacy_button = ttk.Button(row, text="QR seçenekleri ▾", command=self.toggle_legacy)
        self.legacy_button.pack(side="right")
        self.status = ttk.Label(body, text="Erişim kapalı", wraplength=440, font=("Segoe UI", 10, "bold"))
        self.status.pack(anchor="w")
        self.presence_status = ttk.Label(body, text="", wraplength=440, foreground="#345773")
        self.presence_status.pack(anchor="w")
        ttk.Separator(body).pack(fill="x", pady=12)
        self.account_grant = tk.BooleanVar(self, False)
        self.account_option = ttk.Checkbutton(body, text="Bu erişim süresince aynı hesaba fare ve klavye izni ver",
                                              variable=self.account_grant, command=self.update_account_control,
                                              state="disabled")
        self.account_option.pack(anchor="w")
        self.control = tk.BooleanVar(self, False)
        self.control_option = ttk.Checkbutton(body, text="QR ile bağlı telefona bu oturum için kontrol izni ver",
                                              variable=self.control, command=self.update_control, state="disabled")
        self.control_note = ttk.Label(body, text="İzin isteğe bağlıdır. Durdur’a bastığında tüm izinler sıfırlanır.",
                                      foreground="#505865", wraplength=440)
        self.control_note.pack(anchor="w", pady=(3, 0))
        self.legacy = legacy = ttk.Frame(body, padding=(0, 8, 0, 0))
        self.legacy_access = ttk.Button(legacy, text="Hesapsız QR erişimini aç",
                                        command=lambda: self.toggle_host(qr_only=True))
        self.legacy_address = ttk.Label(legacy, text="Doğrudan bağlantı adresi (isteğe bağlı)")
        self.legacy_address.pack(anchor="w")
        self.external = ttk.Entry(legacy, width=55)
        self.external.pack(fill="x", pady=(3, 5))
        ttk.Label(legacy, text=f"Mobil veri için erişilebilir IP veya DNS adı · TCP {PORT}", foreground="#505865").pack(anchor="w")
        row = ttk.Frame(legacy)
        row.pack(fill="x", pady=8)
        self.pair = ttk.Button(row, text="QR oluştur", command=self.make_qr, state="disabled")
        self.pair.pack(side="left")
        self.remove = ttk.Button(row, text="QR eşleşmesini kaldır", command=self.forget, state="disabled")
        self.remove.pack(side="left", padx=6)
        self.internet = ttk.Button(legacy, text="Ev modeminde 15 dk dış erişim aç",
                                   command=self.open_internet, state="disabled")
        if RouterMapping is not None:
            self.internet.pack(anchor="w", pady=(0, 8))
        self.qr = ttk.Label(legacy, anchor="center")
        self.qr.pack(fill="x")
        self.show_account()

    def toggle_legacy(self):
        if self.legacy.winfo_manager():
            self.clear_qr()
            self.legacy.pack_forget()
            self.legacy_button.configure(text="QR seçenekleri ▾")
        else:
            self.legacy.pack(fill="x")
            self.legacy_button.configure(text="QR seçenekleri ▴")

    def show_account(self):
        section = self.account_area
        self.toggle.configure(state="normal" if self.account or self.host else "disabled")
        self.legacy_access.pack_forget()
        if not (self.account or self.host or self.login_job):
            self.legacy_access.pack(before=self.legacy_address, anchor="w", pady=(0, 8))
        for child in section.winfo_children():
            child.destroy()
        if self.account:
            if not self.host:
                ttk.Label(section, text="Erişimi açtığında PC adı ve yerel ağ adresleri bu hesapta görünür.",
                          wraplength=440, foreground="#505865").pack(side="bottom", anchor="w", pady=(6, 0))
            ttk.Label(section, text="Hesap bağlı" if self.host else self.account.label, wraplength=310,
                      font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 8))
            ttk.Button(section, text="Çıkış yap", command=self.sign_out).pack(side="right")
            return
        if self.host:
            ttk.Label(section, text="QR erişimi açık. Hesaba geçmek için önce erişimi kapat.",
                      wraplength=420).pack(anchor="w")
            return
        if self.login_job:
            ttk.Label(section, text="Oturum açılıyor…", foreground="#345773").pack(anchor="w")
            return
        row = ttk.Frame(section)
        row.pack(fill="x")
        tk.Button(row, text="Google ile devam et", command=self.login, font=("Segoe UI", 10, "bold"),
                  bg="#1760bc", fg="white", activebackground="#12478b", activeforeground="white",
                  borderwidth=0, padx=16, pady=6).pack(side="left", padx=(0, 8))
        ttk.Button(row, text="Şifreyle giriş", command=self.password_dialog).pack(side="left", fill="y")
        recipient = Account.recipient(self.app.config)
        if recipient:
            ttk.Label(section, text=f"Doğrulanmış adres · {recipient.label}", wraplength=420).pack(anchor="w", pady=(8, 0))
            ttk.Button(section, text="Bu adresle devam et",
                       command=lambda: self.use_recipient(recipient)).pack(anchor="w", pady=(4, 0))

    def use_recipient(self, account):
        if self.host or self.login_job:
            return
        self.account = account
        self.show_account()
        self.status.configure(text="Hesap seçildi. Erişimi açtığında adres sunucuda doğrulanır.")

    def password_dialog(self):
        if self.host or self.login_job:
            return
        dialog = tk.Toplevel(self)
        dialog.title("Spiderpot · Giriş yap")
        dialog.transient(self)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Kullanıcı adı veya e-posta").pack(anchor="w")
        name = ttk.Entry(body, width=38)
        name.pack(fill="x", pady=(3, 8))
        ttk.Label(body, text="Spiderpot şifresi").pack(anchor="w")
        password = ttk.Entry(body, show="•")
        password.pack(fill="x", pady=(3, 10))

        def submit(event=None):
            identifier, secret = name.get().strip(), password.get()
            if not identifier or not secret:
                messagebox.showwarning("Spiderpot", "İki alanı da doldur.", parent=dialog)
                return
            dialog.destroy()
            self.login(identifier, secret)

        ttk.Button(body, text="Giriş yap", command=submit).pack(fill="x")
        dialog.bind("<Return>", submit)
        dialog.grab_set()
        name.focus_set()

    def login(self, identifier=None, password=None):
        if self.host or self.login_job or self.account:
            return
        queue = SimpleQueue()
        self.login_job = queue
        self.toggle.configure(state="disabled")
        self.status.configure(text="Tarayıcıda Google girişini tamamla." if identifier is None else "Giriş yapılıyor…")
        self.show_account()

        def work():
            try:
                queue.put((Account.login(identifier, password), ""))
            except ValueError as error:
                queue.put((None, str(error)))
            except Exception:
                queue.put((None, "Giriş tamamlanamadı. Tekrar dene."))

        def finish():
            try:
                account, message = queue.get_nowait()
            except Empty:
                self.after(120, finish)
                return
            self.login_job = None
            if account:
                self.account = account
                try:
                    account.save(self.session_path)
                    message = "Giriş yapıldı. Bağlanmak için erişimi aç."
                except OSError:
                    message = "Giriş yapıldı. Oturum bu PC’ye kaydedilemedi."
            self.show_account()
            self.status.configure(text=message)

        threading.Thread(target=work, daemon=True).start()
        self.after(120, finish)

    def sign_out(self):
        self.stop()
        account, self.account = self.account, None
        self.show_account()
        if account and account.scheme == "Bearer":
            try:
                self.session_path.unlink(missing_ok=True)
            except OSError:
                self.status.configure(text="Oturum dosyası silinemedi. Bu PC’nin dosya izinlerini kontrol et.")
            threading.Thread(target=account.revoke, daemon=True).start()

    def hide(self):
        self.clear_qr()
        self.withdraw()

    def toggle_host(self, qr_only=False):
        if self.login_job or not (self.host or self.account or qr_only):
            return
        if self.host is not None:
            self.stop()
            return
        presence = DesktopPresence(self.account, lambda: available_hosts(False)[1]) if self.account else None
        try:
            self.host = DirectHost(data_dir() / "direct-remote", crypt, self.capture, self.input_event,
                                   presence=presence)
        except (OSError, ValueError) as error:
            messagebox.showerror("Spiderpot", f"Uzaktan erişim açılamadı.\n{error}", parent=self)
            return
        self.toggle.configure(text="Erişimi kapat")
        for widget in (self.pair, self.remove):
            widget.configure(state="normal")
        if self.mapping_job is None and RouterMapping is not None:
            self.internet.configure(state="normal")
        self.status.configure(text=f"Erişim açık · TCP {PORT}")
        self.show_account()
        self.show_badge()
        self.after_idle(self.allow_capture)
        if presence:
            presence.start(self.host.pin, self.host.port, self.publish_lock)
            self.host.start_relay()

    def show_badge(self):
        self.badge = tk.Toplevel(self.app.root, bg="#101721")
        self.badge.title("Spiderpot · Uzaktan erişim")
        self.badge.attributes("-topmost", True)
        self.badge.resizable(False, False)
        self.badge.protocol("WM_DELETE_WINDOW", self.stop)
        self.badge.geometry("+24+74")
        row = tk.Frame(self.badge, bg="#101721", padx=12, pady=8)
        row.pack()
        self.badge_text = tk.Label(row, bg="#101721", fg="white", font=("Segoe UI", 10, "bold"))
        self.badge_text.pack(side="left", padx=(0, 10))
        ttk.Button(row, text="Durdur", command=self.stop).pack(side="right")
        self.revoke = ttk.Button(row, text="Kontrolü kapat", command=self.revoke_control)
        self.refresh_badge()

    def refresh_badge(self):
        if self.host is None:
            return
        if self.host.presence:
            relay = self.host.relay
            extra = " " + relay.status if relay and self.host.presence.live else ""
            self.presence_status.configure(text=self.host.presence.status + extra)
        with self.host.lock:
            self.displayed_session = self.host.session
            relayed = self.host.relayed
            control = self.host.control
            account_grant = self.host.account_control
            account_viewer = self.host.account_viewer
        connected = self.displayed_session is not None
        private = self.private()
        qr_viewer = connected and not account_viewer
        if control and private:
            self.revoke_control()
            account_grant = control = False
        self.account_grant.set(account_grant)
        self.control.set(control and qr_viewer)
        account_allowed = self.host.presence is not None and not private and not qr_viewer
        self.account_option.configure(state="normal" if account_allowed or account_grant else "disabled")
        if qr_viewer:
            self.control_option.pack(anchor="w", before=self.control_note)
            self.control_option.configure(state="disabled" if private else "normal")
        else:
            self.control_option.pack_forget()
        if control or account_grant:
            self.revoke.pack(side="right", padx=(0, 6))
        else:
            self.revoke.pack_forget()
        if connected:
            if self.image is not None:
                self.clear_qr()
                self.status.configure(text="Telefon bağlı. Paylaşımı bitirmek için Durdur’a bas.")
            route = "İnternet aktarımı" if relayed else "Doğrudan"
            mode = "Paylaşım duraklatıldı" if private else ("Kontrol izni açık" if control else "Ekran paylaşımı")
            text = f"Telefon bağlı · {route} · {mode}"
            if qr_viewer and account_grant:
                text += " · Hesap izni açık"
        else:
            text = "Telefon bağlantısı bekleniyor"
            if account_grant:
                text += " · Kontrol izni açık"
        self.badge_text.configure(text=text, fg="#ffcc75" if control or account_grant else "white")
        if self.badge.state() == "iconic":
            self.badge.deiconify()
        self.badge_timer = self.after(400, self.refresh_badge)

    def clear_qr(self):
        if self.qr_expiry is not None:
            self.after_cancel(self.qr_expiry)
            self.qr_expiry = None
        if self.host is not None:
            self.host.cancel_pairing()
        self.qr.configure(image="")
        self.image = None
        self.after_idle(self.allow_capture)

    def allow_capture(self):
        # Let Tk remove sign-in information and the short-lived QR before capture resumes.
        self.capture_blocked = self.host is None or self.image is not None or bool(self.login_job)

    def make_qr(self):
        if self.host is None:
            return
        if self.host.connected:
            self.status.configure(text="Önce mevcut bağlantıyı sonlandır.")
            return
        try:
            outside = checked_host(self.external.get())
        except ValueError as error:
            messagebox.showwarning("Spiderpot", str(error), parent=self)
            return
        public, local = available_hosts(self.host.supports_ipv6)
        mapped = [self.mapping.address] if self.mapping else []
        addresses = list(dict.fromkeys(([outside] if outside else []) + mapped + public + local))[:8]
        if not addresses:
            self.status.configure(text="Ağ adresi bulunamadı.")
            return
        self.clear_qr()
        local_only = not (outside or mapped or public)
        payload = encode_pairing(addresses, self.host.port, socket.gethostname(), self.host.pin,
                                 self.host.pairing_code(), local_only=local_only)
        bitmap = qrcode.make(payload, box_size=4, border=4).convert("RGB")
        self.capture_blocked = True
        self.image = ImageTk.PhotoImage(bitmap, master=self)
        self.qr.configure(image=self.image)
        network = "Bu QR yerel ağ için. Mobil veri için dış erişim aç." if local_only else (
            "Dış adres QR’a eklendi. Mobil veriden erişim iPhone’da sınanır."
        )
        self.status.configure(text=f"QR kodunu 2 dakika içinde iPhone ile okut. {network}")
        self.qr_expiry = self.after(120000, self.expire_qr)

    def open_internet(self):
        if self.host is None or self.mapping_job is not None or self.mapping is not None:
            return
        if not messagebox.askyesno("Spiderpot · Dış erişim",
                                   f"Ev modeminde TCP {self.host.port} için en fazla 15 dakikalık "
                                   "UPnP yönlendirmesi açılsın mı? Durdur düğmesi erişimi kapatır.",
                                   parent=self):
            return
        public, local = available_hosts(False)
        port = self.host.port
        cancelled = threading.Event()
        result = SimpleQueue()
        self.mapping_job = cancelled
        self.internet.configure(state="disabled")
        self.status.configure(text="Ev modemi ve WAN adresi denetleniyor…")

        def work():
            try:
                mapping = RouterMapping.open(port, public + local, cancelled)
                if mapping is not None and cancelled.is_set():
                    mapping.close()
                    mapping = None
                result.put((mapping, ""))
            except ValueError as error:
                result.put((None, str(error)))
            except Exception:
                result.put((None, "Modem UPnP isteğine yanıt vermedi veya yönlendirmeyi reddetti."))

        def finish():
            try:
                mapping, problem = result.get_nowait()
            except Empty:
                self.after(100, finish)
                return
            self.mapping_job = None
            if cancelled.is_set() or self.host is None:
                if mapping is not None:
                    self.release_mapping(mapping)
                if self.host is not None:
                    self.internet.configure(state="normal")
                return
            if mapping is None:
                self.status.configure(text=problem or "Modemde dış erişim açılamadı.")
                self.internet.configure(state="normal")
                return
            self.mapping = mapping
            self.mapping_timer = self.after(max(0, int((mapping.expires_at - time.monotonic()) * 1000)),
                                            self.expire_mapping)
            self.make_qr()

        threading.Thread(target=work, daemon=True).start()
        self.after(100, finish)

    @staticmethod
    def release_mapping(mapping):
        def release():
            try:
                mapping.close()
            except Exception:
                pass  # The router lease will expire even when it is unreachable.

        threading.Thread(target=release, daemon=True).start()

    def expire_mapping(self):
        self.mapping_timer = None
        self.stop()
        self.status.configure(text="Dış erişim süresi doldu. Yeniden başlatmak için Erişimi aç.")

    def expire_qr(self):
        self.qr_expiry = None
        self.clear_qr()
        self.status.configure(text="QR süresi doldu. Gerekirse yeni bir kod oluştur.")

    def forget(self):
        self.host.forget_phone()
        self.clear_qr()
        self.status.configure(text="Telefon eşleşmesi kaldırıldı.")

    def update_control(self):
        if self.host is None or self.displayed_session is None or self.host.account_viewer:
            self.control.set(False)
            return
        requested = self.control.get() and not self.private()
        self.control.set(self.host.set_control(requested, session=self.displayed_session))

    def update_account_control(self):
        if self.host is None:
            self.account_grant.set(False)
            return
        requested = self.account_grant.get() and not self.private()
        self.account_grant.set(self.host.set_account_control(requested))

    def revoke_control(self):
        if self.host is not None:
            self.host.revoke_control()
        self.account_grant.set(False)
        self.control.set(False)

    def stop(self):
        self.capture_blocked = True
        self.clear_qr()
        if self.mapping_job is not None:
            self.mapping_job.set()
        if self.mapping_timer is not None:
            self.after_cancel(self.mapping_timer)
            self.mapping_timer = None
        if self.mapping is not None:
            self.release_mapping(self.mapping)
            self.mapping = None
        if self.host is not None:
            self.host.close()
            self.host = None
        if self.badge_timer is not None:
            self.after_cancel(self.badge_timer)
            self.badge_timer = None
        if self.badge is not None:
            self.badge.destroy()
            self.badge = None
        self.control.set(False)
        self.account_grant.set(False)
        self.control_option.pack_forget()
        self.displayed_session = None
        self.toggle.configure(text="Erişimi aç")
        for widget in (self.pair, self.remove, self.control_option, self.account_option, self.internet):
            widget.configure(state="disabled")
        self.status.configure(text="Erişim kapalı")
        self.presence_status.configure(text="")
        self.show_account()

    def private(self):
        return self.capture_blocked or self.app.is_active or self.app.pending_mode

    def capture(self):
        if self.private():
            return b""
        try:
            with ImageGrab.grab(all_screens=False) as screenshot:
                screenshot.thumbnail((1280, 800))
                image = io.BytesIO()
                screenshot.save(image, format="JPEG", quality=67)
                return b"" if self.private() else image.getvalue()
        except OSError:
            return b""

    def input_event(self, message):
        if self.private():
            return False
        from pynput import keyboard, mouse
        action = message.get("action")
        if action in ("move", "click", "right-click", "scroll"):
            x, y = message.get("x"), message.get("y")
            if type(x) not in (int, float) or type(y) not in (int, float) or not (0 <= x <= 1 and 0 <= y <= 1):
                return False
            dy = message.get("dy")
            if action == "scroll" and (type(dy) is not int or not 1 <= abs(dy) <= 12):
                return False
            metrics = ctypes.windll.user32.GetSystemMetrics
            pointer = mouse.Controller()
            pointer.position = (round(x * (metrics(0) - 1)), round(y * (metrics(1) - 1)))
            if action == "scroll":
                pointer.scroll(0, dy)
            elif action != "move":
                pointer.click(mouse.Button.left if action == "click" else mouse.Button.right)
            return True
        if action == "text":
            value = message.get("text")
            if isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable():
                try:
                    keyboard.Controller().type(value)
                except keyboard.Controller.InvalidCharacterException:
                    return False
                return True
        if action in ("enter", "backspace", "escape", "tab", "left", "right", "up", "down"):
            key = getattr(keyboard.Key, "esc" if action == "escape" else action)
            keyboard.Controller().tap(key)
            return True
        return False
