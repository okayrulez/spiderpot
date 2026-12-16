"""Unified Spiderpot control panel: desktop modes, persistent account, and remote screen/input."""

import ctypes
import io
import ipaddress
import json
from queue import Empty, SimpleQueue
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import ImageGrab, ImageTk
import psutil
import qrcode

from spiderpot_account import Account, DesktopPresence, ORIGIN, Standby
from spiderpot_guide_art import guide_scene
from spiderpot_mail import MailClient, MailError
from spiderpot_remote import DirectHost, PORT, checked_host, encode_pairing, host_identity
from spiderpot_router import RouterMapping, miniupnpc
from spiderpot_support import circular_icon, crypt, data_dir, resource, shortcut_label
from spiderpot_tutorial import ACCENT, BACKGROUND, BORDER, MODES, MUTED, TEXT, button, label

REMOTE_MODES = {
    "ctrl+1": "spider",
    "ctrl+2": "black",
    "ctrl+3": "invisible",
    "f12": "off",
}
# Access opened by the phone closes again after this long without a viewer.
IDLE_SECONDS = 600
MODE_NAMES = {
    "spider": "Duvar kâğıdı",
    "black": "Siyah ekran",
    "invisible": "Canlı masaüstü",
}
SPECIAL_KEYS = {
    "enter": "enter",
    "backspace": "backspace",
    "delete": "delete",
    "escape": "esc",
    "esc": "esc",
    "tab": "tab",
    "space": "space",
    "home": "home",
    "end": "end",
    "page_up": "page_up",
    "page_down": "page_down",
    "left": "left",
    "right": "right",
    "up": "up",
    "down": "down",
    "win": "cmd",
    "cmd": "cmd",
    "volume_up": "media_volume_up",
    "volume_down": "media_volume_down",
    "volume_mute": "media_volume_mute",
    **{f"f{n}": f"f{n}" for n in range(1, 13)},
}
MODIFIER_KEYS = {
    "ctrl": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "win": "cmd",
}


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
        super().__init__(app.root, bg=BACKGROUND)
        self.app = app
        self.host = None
        self.standby = None
        self._idle_since = None
        self._keep_open = False
        self.badge = None
        self.qr_expiry = None
        self.badge_timer = None
        self._mode_timer = None
        self.image = None
        self.capture_blocked = True
        self.mapping = None
        self.mapping_job = None
        self.mapping_timer = None
        self.publish_lock = threading.Lock()
        self._mouse_held = False
        self.session_path = data_dir() / "direct-remote" / "account.bin"
        self.auto_share_path = data_dir() / "direct-remote" / "auto-share.bin"
        self.account = Account.load(self.session_path)
        saved_prefs = self.load_auto_share()
        default_mouse = True if saved_prefs is None else bool(saved_prefs.get("mouse", True))
        default_keyboard = True if saved_prefs is None else bool(saved_prefs.get("keyboard", True))
        self._mouse_enabled = default_mouse
        self._keyboard_enabled = default_keyboard
        self._mode_queue = SimpleQueue()
        self._wake_queue = SimpleQueue()
        self.login_job = None
        self.displayed_session = None

        self.title("Spiderpot · Kontrol paneli")
        self.iconbitmap(str(resource("Assets/spiderpot.ico")))
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.hide)

        scale = min(float(self.tk.call("tk", "scaling")) * 0.75, (self.winfo_screenwidth() - 80) / 650)
        box = tk.Frame(self, bg=BACKGROUND, padx=20, pady=14)
        box.pack(fill="both", expand=True)

        # --- Unified Top Header & Desktop Modes ---
        header = tk.Frame(box, bg=BACKGROUND)
        header.pack(fill="x")
        is_active = bool(getattr(app, "is_active", False))
        self.logo = ImageTk.PhotoImage(circular_icon(30, active=is_active), master=self)
        self.logo_label = label(header, image=self.logo)
        self.logo_label.pack(side="left")
        label(header, text="Spiderpot", bold=True, size=14).pack(side="left", padx=(7, 10))
        self.mode_state_label = label(header, text="", color=ACCENT, bold=True, size=10)
        self.mode_state_label.pack(side="left")

        if hasattr(app, "open_settings"):
            button(header, "Ayarlar", app.open_settings).pack(side="right")
        if hasattr(app, "open_tutorial"):
            button(header, "Kullanımı gör", app.open_tutorial).pack(side="right", padx=(0, 5))
        if hasattr(app, "open_check"):
            button(header, "Çıkmadan önce dene", app.open_check).pack(side="right", padx=(0, 5))
        if hasattr(app, "open_gallery"):
            button(header, "Fotoğraflar", app.open_gallery, primary=True).pack(side="right", padx=(0, 5))

        cards = tk.Frame(box, bg=BACKGROUND)
        cards.pack(fill="x", pady=(10, 0))
        slides = getattr(getattr(app, "viewer", None), "slide_paths", None) or [
            str(resource("Assets/spiderpot-wallpaper.jpg"))
        ]
        for i, (mode, key, title, _) in enumerate(MODES):
            cards.columnconfigure(i, weight=1)
            tile = tk.Frame(cards, bg="white", highlightthickness=1, highlightbackground="#DEDADB")
            tile.grid(row=0, column=i, padx=(0, 8 if i < 2 else 0), sticky="nsew")
            art = guide_scene(mode, (round(176 * scale), round(62 * scale)), slides)
            photo = ImageTk.PhotoImage(art, master=self)
            thumbnail = tk.Label(tile, image=photo, bg="white", bd=0)
            thumbnail.image = photo
            thumbnail.pack(padx=6, pady=(6, 4))
            row_info = tk.Frame(tile, bg="white")
            row_info.pack(fill="x", padx=8, pady=(0, 6))
            info_left = tk.Frame(row_info, bg="white")
            info_left.pack(side="left")
            label(info_left, text=title, bg="white", size=10, bold=True).pack(anchor="w")
            shortcut_val = getattr(app, key, str(i + 1))
            label(info_left, text=shortcut_label(shortcut_val, mode=True), bg="white", color=MUTED, size=9).pack(anchor="w")
            tk.Button(
                row_info, text="Modu aç", font=("Segoe UI", 9, "bold"), bd=0, cursor="hand2",
                bg="#F9EFF2", fg=ACCENT, activebackground="#F1DDE3", activeforeground=ACCENT,
                padx=8, pady=3, command=lambda m=mode: app.start_system(m)
            ).pack(side="right", anchor="center")

        meta_row = tk.Frame(box, bg=BACKGROUND)
        meta_row.pack(fill="x", pady=(8, 10))
        self.meta_label = label(meta_row, text="", color=MUTED, size=9)
        self.meta_label.pack(side="left")
        self.stop_mode_btn = tk.Button(
            meta_row, text="Aktif modu kapat (F12)", font=("Segoe UI", 9, "bold"),
            bg=ACCENT, fg="white", activebackground="#91213B", activeforeground="white",
            bd=0, padx=10, pady=3, cursor="hand2", command=lambda: app.stop_system()
        )

        # --- Unified Bottom Section: iPhone Live Screen & Remote Mouse/Keyboard Control ---
        remote_card = tk.Frame(box, bg="white", highlightthickness=1, highlightbackground=BORDER)
        remote_card.pack(fill="x")

        banner = tk.Frame(remote_card, bg="#112539", padx=14, pady=10)
        banner.pack(fill="x")
        banner_top = tk.Frame(banner, bg="#112539")
        banner_top.pack(fill="x")
        tk.Label(
            banner_top, text="iPhone Canlı Ekran ve Uzaktan Kontrol",
            font=("Segoe UI", 12, "bold"), bg="#112539", fg="white"
        ).pack(side="left")
        self.legacy_button = tk.Button(
            banner_top, text="QR seçenekleri ▾", command=self.toggle_legacy,
            font=("Segoe UI", 9), bg="#1D3752", fg="#D9ECFA", activebackground="#274768",
            activeforeground="white", bd=0, padx=9, pady=3, cursor="hand2"
        )
        self.legacy_button.pack(side="right")
        self.toggle = tk.Button(
            banner_top, text="Uzaktan erişimi aç", command=self.toggle_access,
            font=("Segoe UI", 9, "bold"), bg="#287050", fg="white", activebackground="#1E583E",
            activeforeground="white", bd=0, padx=11, pady=3, cursor="hand2"
        )
        self.toggle.pack(side="right", padx=(0, 6))
        self.revoke = tk.Button(
            banner_top, text="Kontrolü kapat", command=self.revoke_control,
            font=("Segoe UI", 9), bg="#6B2D39", fg="#FFD9DF", activebackground="#843645",
            activeforeground="white", bd=0, padx=9, pady=3, cursor="hand2"
        )

        self.status = tk.Label(
            banner, text="Erişim kapalı", anchor="w", justify="left", wraplength=540,
            font=("Segoe UI", 10, "bold"), bg="#112539", fg="#9EE6C1"
        )
        self.status.pack(fill="x", pady=(5, 0))
        self.badge_text = self.status
        self.presence_status = tk.Label(
            banner, text="", anchor="w", justify="left", wraplength=540,
            font=("Segoe UI", 9), bg="#112539", fg="#C9E2ED"
        )
        self.presence_status.pack(fill="x", pady=(2, 0))

        body = tk.Frame(remote_card, bg="white", padx=14, pady=12)
        body.pack(fill="x")

        self.account_area = tk.Frame(body, bg="white")
        self.account_area.pack(fill="x")

        tk.Frame(body, bg="#EAE7E6", height=1).pack(fill="x", pady=10)

        tk.Label(
            body, text="Uzaktan Kontrol Ayarları (Aynı Hesap)",
            font=("Segoe UI", 10, "bold"), bg="white", fg=TEXT
        ).pack(anchor="w", pady=(0, 4))

        self.allow_mouse = tk.BooleanVar(self, default_mouse)
        self.allow_keyboard = tk.BooleanVar(self, default_keyboard)
        self.account_grant = tk.BooleanVar(self, False)

        self.mouse_option = tk.Checkbutton(
            body,
            text="Uzaktan fare kontrolüne izin ver (Sol/sağ/çift tık, sürükle-bırak, kaydırma)",
            variable=self.allow_mouse, command=self.apply_permission_checkboxes,
            bg="white", activebackground="white", fg=TEXT, selectcolor="white",
            font=("Segoe UI", 9), anchor="w"
        )
        self.mouse_option.pack(fill="x")

        self.keyboard_option = tk.Checkbutton(
            body,
            text="Uzaktan klavye ve ekran modlarına izin ver (Yazma, kısayollar, Ctrl+1/2/3, F12)",
            variable=self.allow_keyboard, command=self.apply_permission_checkboxes,
            bg="white", activebackground="white", fg=TEXT, selectcolor="white",
            font=("Segoe UI", 9), anchor="w"
        )
        self.keyboard_option.pack(fill="x")

        # Keep compatibility reference for programmatic callers/tests
        self.account_option = self.mouse_option

        self.control = tk.BooleanVar(self, False)
        self.control_option = tk.Checkbutton(
            body, text="QR ile bağlı telefona bu oturum için geçici kontrol izni ver",
            variable=self.control, command=self.update_control, state="disabled",
            bg="white", activebackground="white", fg=TEXT, selectcolor="white",
            font=("Segoe UI", 9), anchor="w"
        )
        self.control_note = tk.Label(
            body,
            text="Ayarların bu PC’de kaydedilir; pencereyi kapatsan bile sistem tepsisinde bağlantı ve oturum açık kalır.",
            bg="white", fg=MUTED, font=("Segoe UI", 8), anchor="w", justify="left", wraplength=540
        )
        self.control_note.pack(anchor="w", pady=(4, 0))

        self.legacy = legacy = ttk.Frame(body, padding=(0, 10, 0, 0))
        self.legacy_access = ttk.Button(
            legacy, text="Hesapsız QR erişimini aç", command=lambda: self.toggle_host(qr_only=True)
        )
        self.legacy_address = ttk.Label(legacy, text="Doğrudan bağlantı adresi (isteğe bağlı)")
        self.legacy_address.pack(anchor="w")
        self.external = ttk.Entry(legacy, width=55)
        self.external.pack(fill="x", pady=(3, 5))
        ttk.Label(
            legacy, text=f"Mobil veri için erişilebilir IP veya DNS adı · TCP {PORT}", foreground="#505865"
        ).pack(anchor="w")
        row = ttk.Frame(legacy)
        row.pack(fill="x", pady=8)
        self.pair = ttk.Button(row, text="QR oluştur", command=self.make_qr, state="disabled")
        self.pair.pack(side="left")
        self.remove = ttk.Button(row, text="QR eşleşmesini kaldır", command=self.forget, state="disabled")
        self.remove.pack(side="left", padx=6)
        self.internet = ttk.Button(
            legacy, text="Ev modeminde 15 dk dış erişim aç", command=self.open_internet, state="disabled"
        )
        if miniupnpc is not None:
            self.internet.pack(anchor="w", pady=(0, 8))
        self.qr = ttk.Label(legacy, anchor="center")
        self.qr.pack(fill="x")

        self.refresh_dashboard_state()
        self.show_account()
        if not self.account:
            self.status.configure(text="Erişim kapalı · Başlamak için iPhone’daki hesabınla giriş yap", fg="#FFD580")
        self._mode_timer = self.after(40, self._drain_mode_queue)

    def destroy(self):
        for attr in ("badge_timer", "_mode_timer", "qr_expiry", "mapping_timer"):
            timer = getattr(self, attr, None)
            if timer is not None:
                try:
                    self.after_cancel(timer)
                except Exception:
                    pass
                setattr(self, attr, None)
        super().destroy()

    def _drain_mode_queue(self):
        self._mode_timer = None
        if not self.winfo_exists():
            return
        setter = getattr(self.app, "set_remote_mode", None)
        while True:
            try:
                target_mode = self._mode_queue.get_nowait()
            except Empty:
                break
            if setter is not None:
                setter(target_mode)
        while True:
            try:
                source = self._wake_queue.get_nowait()
            except Empty:
                break
            # Ignore a request that arrived while access was being turned off.
            if source is self.standby:
                self.open_host(quiet=True)
        self._mode_timer = self.after(40, self._drain_mode_queue)

    def set_permission_flags(self, mouse_ok, keyboard_ok):
        self._mouse_enabled = bool(mouse_ok)
        self._keyboard_enabled = bool(keyboard_ok)
        self.allow_mouse.set(self._mouse_enabled)
        self.allow_keyboard.set(self._keyboard_enabled)

    def refresh_dashboard_state(self):
        is_active = bool(getattr(self.app, "is_active", False))
        pending = getattr(self.app, "pending_mode", None)
        active_mode = getattr(self.app, "active_mode", None)
        self.logo = ImageTk.PhotoImage(circular_icon(30, active=is_active), master=self)
        self.logo_label.configure(image=self.logo)
        if is_active:
            mode_title = MODE_NAMES.get(active_mode, "Mod")
            self.mode_state_label.configure(text=f"● {mode_title} etkin")
            self.stop_mode_btn.pack(side="right")
        elif pending:
            self.mode_state_label.configure(text="● Geri sayım sürüyor…")
            self.stop_mode_btn.pack(side="right")
        else:
            self.mode_state_label.configure(text="Mod seçmeye hazır")
            self.stop_mode_btn.pack_forget()
        camera = "açık" if getattr(self.app, "camera_enabled", False) else "kapalı"
        mail = "doğrulandı" if getattr(self.app, "mailer", None) else "kapalı"
        summary = getattr(self.app, "last_summary", "")
        meta = f"Kamera {camera}  ·  E-posta {mail}"
        if summary:
            meta += f"  ·  Son oturum: {summary}"
        self.meta_label.configure(text=meta)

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
        can_toggle = bool(self.account or self.host)
        enabled = bool(self.host or self.standby)
        self.toggle.configure(
            state="normal" if can_toggle else "disabled",
            text="Uzaktan erişimi kapat" if enabled else "Uzaktan erişimi aç",
            bg="#8B3042" if enabled else "#287050",
            activebackground="#6E2332" if enabled else "#1E583E",
        )
        self.legacy_access.pack_forget()
        if not (self.account or self.host or self.login_job):
            self.legacy_access.pack(before=self.legacy_address, anchor="w", pady=(0, 8))
        for child in section.winfo_children():
            child.destroy()
        if self.account:
            top = tk.Frame(section, bg="white")
            top.pack(fill="x")
            tk.Label(
                top, text=f"● {self.account.label}", bg="white", fg="#1D6846",
                font=("Segoe UI", 10, "bold")
            ).pack(side="left")
            tk.Label(
                top, text="· Kalıcı oturum açık", bg="white", fg=MUTED, font=("Segoe UI", 9)
            ).pack(side="left", padx=(6, 0))
            ttk.Button(top, text="Hesaptan çık", command=self.sign_out).pack(side="right")
            return
        if self.host:
            tk.Label(
                section, text="QR erişimi açık. Hesaba geçmek için önce erişimi kapat.",
                bg="white", fg=TEXT, wraplength=520
            ).pack(anchor="w")
            return
        if self.login_job:
            tk.Label(
                section, text="Tarayıcıda Google oturumu açılıyor…",
                bg="white", fg="#1760BC", font=("Segoe UI", 10, "bold")
            ).pack(anchor="w")
            return
        row = tk.Frame(section, bg="white")
        row.pack(fill="x")
        tk.Button(
            row, text="Google ile devam et", command=self.login, font=("Segoe UI", 10, "bold"),
            bg="#1760bc", fg="white", activebackground="#12478b", activeforeground="white",
            borderwidth=0, padx=14, pady=6, cursor="hand2"
        ).pack(side="left", padx=(0, 6))
        ttk.Button(row, text="E-posta koduyla", command=self.email_dialog).pack(side="left", fill="y", padx=(0, 6))
        ttk.Button(row, text="Şifreyle giriş", command=self.password_dialog).pack(side="left", fill="y")
        recipient = Account.recipient(getattr(self.app, "config", {}))
        if recipient:
            tk.Label(
                section, text=f"Doğrulanmış adres · {recipient.label}", bg="white", fg=MUTED
            ).pack(anchor="w", pady=(8, 0))
            ttk.Button(
                section, text="Bu adresle devam et", command=lambda: self.use_recipient(recipient)
            ).pack(anchor="w", pady=(4, 0))

    def _activate_after_signin(self):
        self.set_permission_flags(True, True)
        self.enter_standby()

    def use_recipient(self, account):
        if self.host or self.login_job:
            return
        self.account = account
        try:
            account.save(self.session_path)
        except OSError:
            pass
        self.show_account()
        self._activate_after_signin()

    def email_dialog(self):
        if self.host or self.login_job or self.account:
            return
        dialog = tk.Toplevel(self)
        dialog.title("Spiderpot · E-posta koduyla bağla")
        dialog.transient(self)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="iPhone’da giriş yaptığın Gmail / e-posta adresi").pack(anchor="w")
        email_entry = ttk.Entry(body, width=38)
        email_entry.pack(fill="x", pady=(3, 8))
        state = {"challenge": "", "email": ""}
        info = ttk.Label(body, text="Bu adrese 6 haneli doğrulama kodu gönderilir.", wraplength=320, foreground="#345773")
        info.pack(anchor="w", pady=(0, 8))
        code_label = ttk.Label(body, text="6 haneli kod")
        code_entry = ttk.Entry(body, width=18, state="disabled")
        send_btn = ttk.Button(body, text="Kod gönder")
        verify_btn = ttk.Button(body, text="Doğrula ve bağla", state="disabled")

        def run_async(fn, on_ok):
            q = SimpleQueue()
            send_btn.configure(state="disabled")
            verify_btn.configure(state="disabled")

            def worker():
                try:
                    q.put((True, fn()))
                except (MailError, ValueError) as err:
                    q.put((False, str(err)))
                except Exception:
                    q.put((False, "İşlem tamamlanamadı. Bağlantını kontrol et."))

            def check():
                if not dialog.winfo_exists():
                    return
                try:
                    ok, val = q.get_nowait()
                except Empty:
                    dialog.after(80, check)
                    return
                send_btn.configure(state="normal")
                if state["challenge"]:
                    verify_btn.configure(state="normal")
                if ok:
                    on_ok(val)
                else:
                    info.configure(text=val)

            threading.Thread(target=worker, daemon=True).start()
            dialog.after(80, check)

        def send_code(event=None):
            addr = email_entry.get().strip()
            if not addr:
                info.configure(text="E-posta adresini gir.")
                return
            info.configure(text="Kod gönderiliyor…")
            client = MailClient(ORIGIN)

            def sent(challenge):
                state["challenge"] = challenge
                state["email"] = addr
                code_entry.configure(state="normal")
                code_entry.delete(0, "end")
                verify_btn.configure(state="normal")
                info.configure(text="Kod gönderildi! Gmail gelen kutusundaki 6 haneli kodu gir.")
                code_entry.focus_set()

            run_async(lambda: client.request_code(addr), sent)

        def verify_code(event=None):
            code = code_entry.get().strip()
            if len(code) != 6 or not code.isdigit():
                info.configure(text="6 haneli sayısal kodu gir.")
                return
            info.configure(text="Doğrulanıyor…")
            client = MailClient(ORIGIN)

            def confirmed(token):
                acct = Account(state["email"], token, "Recipient")
                dialog.destroy()
                self.account = acct
                try:
                    acct.save(self.session_path)
                except OSError:
                    pass
                self.show_account()
                self._activate_after_signin()

            run_async(lambda: client.confirm(state["challenge"], code), confirmed)

        send_btn.configure(command=send_code)
        verify_btn.configure(command=verify_code)
        send_btn.pack(fill="x", pady=(0, 8))
        code_label.pack(anchor="w")
        code_entry.pack(fill="x", pady=(3, 8))
        verify_btn.pack(fill="x")
        email_entry.bind("<Return>", send_code)
        code_entry.bind("<Return>", verify_code)
        dialog.grab_set()
        email_entry.focus_set()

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
        self.status.configure(
            text="Tarayıcıda Google girişini tamamla…" if identifier is None else "Giriş yapılıyor…",
            fg="#FFD580",
        )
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
                except OSError:
                    pass
                self.show_account()
                self._activate_after_signin()
                return
            self.show_account()
            self.status.configure(text=message, fg="#FFB4BD")

        threading.Thread(target=work, daemon=True).start()
        self.after(120, finish)

    def sign_out(self, *, confirm=True):
        if self.account and confirm:
            if not messagebox.askyesno(
                "Spiderpot · Hesaptan çık",
                f"{self.account.label} hesabından çıkış yapılsın mı?\n"
                "Çıkış yapmadığın sürece Spiderpot bu hesaptan asla otomatik çıkmaz.",
                parent=self,
            ):
                return
        self.stop(preserve_auto=True)
        account, self.account = self.account, None
        self.show_account()
        try:
            self.session_path.unlink(missing_ok=True)
            self.auto_share_path.unlink(missing_ok=True)
        except OSError:
            self.status.configure(
                text="Oturum dosyası silinemedi. Bu PC’nin dosya izinlerini kontrol et.", fg="#FFB4BD"
            )
        else:
            self.status.configure(text="Hesaptan çıkış yapıldı.", fg="#FFD580")
        if account and account.scheme == "Bearer":
            threading.Thread(target=account.revoke, daemon=True).start()

    def save_auto_share(self, enabled):
        try:
            if not self.account:
                self.auto_share_path.unlink(missing_ok=True)
                return
            mouse_ok = bool(self.allow_mouse.get())
            keyboard_ok = bool(self.allow_keyboard.get())
            self._mouse_enabled = mouse_ok
            self._keyboard_enabled = keyboard_ok
            payload = {
                "enabled": bool(enabled),
                # Older versions also stored a pause here. Only this version's
                # explicit off switch keeps the PC closed to the phone.
                "explicit": True,
                "control": bool(mouse_ok or keyboard_ok),
                "mouse": mouse_ok,
                "keyboard": keyboard_ok,
            }
            self.auto_share_path.parent.mkdir(parents=True, exist_ok=True)
            self.auto_share_path.write_bytes(crypt(json.dumps(payload).encode("utf-8")))
        except OSError:
            pass

    @classmethod
    def load_auto_share(cls):
        path = data_dir() / "direct-remote" / "auto-share.bin"
        try:
            data = json.loads(crypt(path.read_bytes(), decrypt=True))
            if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
                fallback = bool(data.get("control", True))
                mouse_ok = bool(data.get("mouse", fallback))
                keyboard_ok = bool(data.get("keyboard", fallback))
                return {
                    "enabled": data["enabled"] or data.get("explicit") is not True,
                    "control": bool(mouse_ok or keyboard_ok),
                    "mouse": mouse_ok,
                    "keyboard": keyboard_ok,
                }
        except (OSError, ValueError, TypeError):
            pass
        return None

    def hide(self):
        self.clear_qr()
        self.withdraw()

    def toggle_access(self):
        """The one switch on this PC. While it is on, the phone opens access by itself."""
        if self.host is not None or self.standby is not None:
            self.stop()
        else:
            self.enter_standby()

    def enter_standby(self):
        if self.login_job or not self.account or self.host is not None or self.standby is not None:
            return
        try:
            _, pin = host_identity(data_dir() / "direct-remote", crypt)
        except (OSError, ValueError) as error:
            self.status.configure(text=f"Bağlantı kimliği hazırlanamadı. {error}", fg="#FFB4BD")
            return
        self.standby = Standby(self.account, lambda: available_hosts(False)[1], self._wake_queue.put)
        self.save_auto_share(True)
        self.standby.start(pin, PORT, self.publish_lock)
        self.pair.configure(state="normal")
        self.show_account()
        self.show_badge()
        if hasattr(self.app, "update_tray_icon"):
            self.app.update_tray_icon()

    def toggle_host(self, qr_only=False):
        if self.host is not None:
            self.stop()
        else:
            self._keep_open = True
            self.open_host(qr_only)

    def open_host(self, qr_only=False, *, quiet=False):
        if self.login_job or self.host is not None or not (self.account or qr_only):
            return
        if self.standby is not None:
            self.standby.stop()
            self.standby = None
        self._idle_since = None
        presence = DesktopPresence(self.account, lambda: available_hosts(False)[1]) if self.account else None
        try:
            self.host = DirectHost(
                data_dir() / "direct-remote", crypt, self.capture, self.input_event,
                presence=presence, mode_state=self.current_mode,
            )
        except (OSError, ValueError) as error:
            self._keep_open = False
            # Nobody is at the PC to dismiss a dialog when the phone asked for access.
            if not quiet:
                messagebox.showerror("Spiderpot", f"Uzaktan erişim açılamadı.\n{error}", parent=self)
            self.enter_standby()
            self.status.configure(text=f"Uzaktan erişim açılamadı. {error}", fg="#FFB4BD")
            return
        self.remove.configure(state="normal")
        self.pair.configure(state="normal" if self.host.listener else "disabled")
        if self.host.listener and self.mapping_job is None and miniupnpc is not None:
            self.internet.configure(state="normal")
        if self.host.listener is None:
            self.status.configure(
                text="Yerel bağlantı noktası meşgul · İnternet aktarımı üzerinden hazır", fg="#FFD580"
            )
        elif presence:
            self.status.configure(text="Hesap bağlantısı hazırlanıyor…", fg="#9EE6C1")
        else:
            self.status.configure(text=f"QR erişimi açık · TCP {PORT}", fg="#9EE6C1")
        self.show_account()
        self.after_idle(self._enable_capture_and_permissions)
        self.show_badge()
        if presence:
            self.save_auto_share(True)
            presence.start(self.host.pin, self.host.port, self.publish_lock)
            self.host.start_relay()
        if hasattr(self.app, "update_tray_icon"):
            self.app.update_tray_icon()

    def _enable_capture_and_permissions(self):
        self.allow_capture()
        if self.host is not None and self.host.presence is not None:
            self.apply_permission_checkboxes()

    def show_badge(self):
        # Single-window design: status updates render inside the unified Dashboard (no floating mini-window).
        if self.badge_timer is not None:
            self.after_cancel(self.badge_timer)
            self.badge_timer = None
        self.refresh_badge()

    def refresh_badge(self):
        self.refresh_dashboard_state()
        if self.host is None:
            if self.standby is not None:
                ready = self.standby.ready
                self.status.configure(
                    text="Hazır · iPhone’dan bağlandığında erişim kendiliğinden açılır" if ready
                    else "Hesap sunucusuna bağlanılıyor…", fg="#9EE6C1" if ready else "#FFD580")
                self.presence_status.configure(text=self.standby.status)
                self.badge_timer = self.after(1000, self.refresh_badge)
            return
        if self._idle_expired():
            self.stop(preserve_auto=True, standby=True)
            return
        with self.host.lock:
            previous_session = self.displayed_session
            self.displayed_session = self.host.session
            relayed = self.host.relayed
            control = self.host.control
            account_grant = self.host.account_control
            account_viewer = self.host.account_viewer
            state = self.host.screen_state
        connected = self.displayed_session is not None
        if previous_session is not None and not connected:
            self._release_held_mouse()
        presence = self.host.presence
        relay = self.host.relay
        private = self.private()
        qr_viewer = connected and not account_viewer
        if control and private:
            self.revoke_control()
            account_grant = control = False

        self.account_grant.set(account_grant)
        self.control.set(control and qr_viewer)
        perms_enabled = self.host.presence is not None and not qr_viewer
        for cb in (self.mouse_option, self.keyboard_option):
            cb.configure(state="normal" if perms_enabled else "disabled")
        if qr_viewer:
            self.control_option.pack(anchor="w", before=self.control_note)
            self.control_option.configure(state="disabled" if private else "normal")
        else:
            self.control_option.pack_forget()

        if control or account_grant:
            self.revoke.pack(side="right", padx=(0, 6))
        else:
            self.revoke.pack_forget()

        perm_parts = []
        if self.allow_mouse.get():
            perm_parts.append("Fare")
        if self.allow_keyboard.get():
            perm_parts.append("Klavye")
        perm_summary = (" · " + "+".join(perm_parts) + " kontrolü açık") if (account_grant and perm_parts) else (
            " · Yalnızca görüntüleme" if presence else ""
        )

        if presence:
            extra = " " + relay.status if relay and presence.live and not connected else ""
            self.presence_status.configure(text=(presence.status + extra).strip())

        if self.image is None:
            if connected:
                route = "İnternet aktarımı" if relayed else "Yerel Wi-Fi"
                if private:
                    detail = "Paylaşım geçici duraklatıldı"
                elif state == "unavailable":
                    detail = "Ekran alınamadı · Windows oturumunu kontrol et"
                elif state == "waiting":
                    detail = "İlk görüntü gönderiliyor…"
                else:
                    detail = "Canlı görüntü aktif" + (" · Uzaktan kontrol aktif" if control else " · İzleme modu")
                    active_trap = MODE_NAMES.get(self.current_mode())
                    if active_trap:
                        detail += f" · {active_trap}"
                self.status.configure(text=f"iPhone bağlı ({route}) · {detail}", fg="#9EE6C1")
            elif presence:
                if not presence.live:
                    self.status.configure(text="Hesap sunucusuna bağlanılıyor…", fg="#FFD580")
                elif relay and relay.ready:
                    busy_note = " (Yerel port meşgul)" if self.host.listener is None else ""
                    self.status.configure(text=f"Mobil bağlantı hazır{busy_note}{perm_summary}", fg="#9EE6C1")
                else:
                    self.status.configure(text=f"Mobil bağlantı hazırlanıyor…{perm_summary}", fg="#FFD580")

        if hasattr(self.app, "update_tray_icon"):
            self.app.update_tray_icon()
        if self.badge_timer is not None:
            try:
                self.after_cancel(self.badge_timer)
            except Exception:
                pass
        self.badge_timer = self.after(400, self.refresh_badge)

    def _idle_expired(self):
        host = self.host
        if (self._keep_open or host.presence is None or host.connected
                or self.image is not None or self.mapping is not None or self.mapping_job is not None):
            self._idle_since = None
            return False
        now = time.monotonic()
        if self._idle_since is None:
            self._idle_since = now
        return now - self._idle_since >= IDLE_SECONDS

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
        self.capture_blocked = self.host is None or self.image is not None or bool(self.login_job)
        if not self.capture_blocked and self.host is not None and self.host.presence is not None:
            self._mouse_enabled = bool(self.allow_mouse.get())
            self._keyboard_enabled = bool(self.allow_keyboard.get())
            want = bool(self._mouse_enabled or self._keyboard_enabled)
            self.account_grant.set(self.host.set_account_control(want))

    def make_qr(self):
        if self.host is None and self.standby is not None:
            self._keep_open = True
            self.open_host()
        if self.host is None or self.host.listener is None:
            return
        if self.host.connected:
            self.status.configure(text="Önce mevcut bağlantıyı sonlandır.", fg="#FFD580")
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
            self.status.configure(text="Ağ adresi bulunamadı.", fg="#FFB4BD")
            return
        self.clear_qr()
        local_only = not (outside or mapped or public)
        payload = encode_pairing(
            addresses, self.host.port, socket.gethostname(), self.host.pin,
            self.host.pairing_code(), local_only=local_only,
        )
        bitmap = qrcode.make(payload, box_size=4, border=4).convert("RGB")
        self.capture_blocked = True
        self.image = ImageTk.PhotoImage(bitmap, master=self)
        self.qr.configure(image=self.image)
        network = "Bu QR yerel ağ için." if local_only else "Dış adres QR’a eklendi."
        self.status.configure(text=f"QR kodunu 2 dakika içinde iPhone ile okut. {network}", fg="#FFD580")
        self.qr_expiry = self.after(120000, self.expire_qr)

    def open_internet(self):
        if (self.host is None or self.host.listener is None or miniupnpc is None
                or self.mapping_job is not None or self.mapping is not None):
            return
        if not messagebox.askyesno(
            "Spiderpot · Dış erişim",
            f"Ev modeminde TCP {self.host.port} için en fazla 15 dakikalık "
            "UPnP yönlendirmesi açılsın mı? Duraklat düğmesi erişimi kapatır.",
            parent=self,
        ):
            return
        public, local = available_hosts(False)
        port = self.host.port
        cancelled = threading.Event()
        result = SimpleQueue()
        self.mapping_job = cancelled
        self.internet.configure(state="disabled")
        self.status.configure(text="Ev modemi ve WAN adresi denetleniyor…", fg="#FFD580")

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
                if self.host is not None and self.host.listener is not None:
                    self.internet.configure(state="normal")
                return
            if mapping is None:
                self.status.configure(text=problem or "Modemde dış erişim açılamadı.", fg="#FFB4BD")
                self.internet.configure(state="normal")
                return
            self.mapping = mapping
            self.mapping_timer = self.after(
                max(0, int((mapping.expires_at - time.monotonic()) * 1000)), self.expire_mapping
            )
            self.make_qr()

        threading.Thread(target=work, daemon=True).start()
        self.after(100, finish)

    @staticmethod
    def release_mapping(mapping):
        def release():
            try:
                mapping.close()
            except Exception:
                pass

        threading.Thread(target=release, daemon=True).start()

    def expire_mapping(self):
        self.mapping_timer = None
        self.stop(preserve_auto=True, standby=True)
        self.presence_status.configure(text="Modemdeki dış erişimin süresi doldu.")

    def expire_qr(self):
        self.qr_expiry = None
        self.clear_qr()
        self.status.configure(text="QR süresi doldu. Gerekirse yeni bir kod oluştur.", fg="#FFD580")

    def forget(self):
        if self.host is not None:
            self.host.forget_phone()
        self.clear_qr()
        self.status.configure(text="QR telefon eşleşmesi kaldırıldı.", fg="#FFD580")

    def update_control(self):
        if self.host is None or self.displayed_session is None or self.host.account_viewer:
            self.control.set(False)
            return
        requested = self.control.get() and not self.private()
        self.control.set(self.host.set_control(requested, session=self.displayed_session))

    def apply_permission_checkboxes(self):
        self._mouse_enabled = bool(self.allow_mouse.get())
        self._keyboard_enabled = bool(self.allow_keyboard.get())
        want = bool(self._mouse_enabled or self._keyboard_enabled)
        if not want:
            self._release_held_mouse()
        if self.host is not None and self.host.presence is not None:
            allowed = want and not self.private()
            self.account_grant.set(self.host.set_account_control(allowed))
            self.save_auto_share(True)
        else:
            self.account_grant.set(False)
            if self.account:
                self.save_auto_share(self.standby is not None)

    def update_account_control(self):
        want = bool(self.account_grant.get())
        self.set_permission_flags(want, want)
        if self.host is None:
            self.account_grant.set(False)
            return
        requested = want and not self.private()
        self.account_grant.set(self.host.set_account_control(requested))
        if self.host.presence:
            self.save_auto_share(True)

    def revoke_control(self):
        self._release_held_mouse()
        if self.host is not None:
            self.host.revoke_control()
        self.set_permission_flags(False, False)
        self.account_grant.set(False)
        self.control.set(False)
        self.revoke.pack_forget()
        if self.standby is not None or (self.host is not None and self.host.presence):
            self.save_auto_share(True)

    def _release_held_mouse(self):
        if not self._mouse_held:
            return
        self._mouse_held = False
        try:
            from pynput import mouse
            mouse.Controller().release(mouse.Button.left)
        except Exception:
            pass

    def shutdown(self):
        """Closing the app: nothing is left to answer the phone, so leave its list."""
        presence = self.host.presence if self.host is not None else None
        standby = self.standby
        self.stop(preserve_auto=True)
        worker = presence.thread if presence is not None else standby.farewell if standby is not None else None
        if worker is not None:
            worker.join(timeout=2)

    def stop(self, *, preserve_auto=False, standby=False):
        self._release_held_mouse()
        self._keep_open = False
        self._idle_since = None
        if not preserve_auto:
            self.save_auto_share(False)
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
        if self.standby is not None:
            self.standby.stop(withdraw=True)
            self.standby = None
        if self.host is not None:
            if standby and self.host.presence is not None:
                self.host.presence.withdraw = False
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
        self.revoke.pack_forget()
        self.displayed_session = None
        for widget in (self.pair, self.remove, self.control_option, self.internet):
            widget.configure(state="disabled")
        for cb in (self.mouse_option, self.keyboard_option):
            cb.configure(state="normal")
        self.status.configure(text="Uzaktan erişim kapalı · Telefonundan bağlanılamaz", fg="#FFD580")
        self.presence_status.configure(text="")
        self.show_account()
        if standby:
            self.enter_standby()
        if hasattr(self.app, "update_tray_icon"):
            self.app.update_tray_icon()

    def private(self):
        return bool(self.capture_blocked)

    def trap_active(self):
        return bool(getattr(self.app, "is_active", False) or getattr(self.app, "pending_mode", None))

    def current_mode(self):
        return getattr(self.app, "active_mode", None) or getattr(self.app, "pending_mode", None) or "off"

    def apply_remote_mode(self, mode):
        if mode not in ("spider", "black", "invisible", "off"):
            return False
        app_queue = getattr(self.app, "remote_mode_events", None)
        if app_queue is not None:
            app_queue.put(mode)
            return True
        panel_queue = getattr(self, "_mode_queue", None)
        root = getattr(self.app, "root", None)
        if panel_queue is not None and root is not None:
            panel_queue.put(mode)
            return True
        setter = getattr(self.app, "set_remote_mode", None)
        if setter is None:
            return False
        setter(mode)
        return True

    def capture(self):
        if self.private():
            return b""
        try:
            with ImageGrab.grab(all_screens=False) as screenshot:
                host = self.host
                preview = host is not None and host.relayed and host.screen_state != "sent"
                screenshot.thumbnail((960, 600) if preview else (1280, 800))
                image = io.BytesIO()
                screenshot.save(image, format="JPEG", quality=56 if preview else 67)
                return b"" if self.private() else image.getvalue()
        except OSError:
            return b""

    def _mouse_permitted(self):
        host = getattr(self, "host", None)
        if host is not None and not getattr(host, "account_viewer", True):
            return True
        flag = getattr(self, "_mouse_enabled", None)
        if flag is not None:
            return bool(flag)
        return True

    def _keyboard_permitted(self):
        host = getattr(self, "host", None)
        if host is not None and not getattr(host, "account_viewer", True):
            return True
        flag = getattr(self, "_keyboard_enabled", None)
        if flag is not None:
            return bool(flag)
        return True

    def input_event(self, message):
        if self.private():
            return False
        action = message.get("action")
        if action == "mode":
            return RemotePanel._keyboard_permitted(self) and self.apply_remote_mode(message.get("mode"))
        if action in REMOTE_MODES:
            return RemotePanel._keyboard_permitted(self) and self.apply_remote_mode(REMOTE_MODES[action])

        trapped = self.trap_active()
        from pynput import keyboard, mouse

        if action in ("move", "click", "right-click", "middle-click", "double-click",
                      "mouse-down", "mouse-up", "scroll"):
            if not RemotePanel._mouse_permitted(self):
                return False
            x, y = message.get("x"), message.get("y")
            if type(x) not in (int, float) or type(y) not in (int, float) or not (0 <= x <= 1 and 0 <= y <= 1):
                return False
            dy = message.get("dy", 0)
            dx = message.get("dx", 0)
            if action == "scroll":
                if type(dy) is not int or type(dx) is not int:
                    return False
                if (dy == 0 and dx == 0) or abs(dy) > 20 or abs(dx) > 20:
                    return False
            if trapped:
                return True
            metrics = ctypes.windll.user32.GetSystemMetrics
            pointer = mouse.Controller()
            pointer.position = (round(x * max(1, metrics(0) - 1)), round(y * max(1, metrics(1) - 1)))
            if action == "scroll":
                pointer.scroll(dx, dy)
            elif action == "click":
                pointer.click(mouse.Button.left)
            elif action == "double-click":
                pointer.click(mouse.Button.left, 2)
            elif action == "right-click":
                pointer.click(mouse.Button.right)
            elif action == "middle-click":
                pointer.click(mouse.Button.middle)
            elif action == "mouse-down":
                if not self._mouse_held:
                    pointer.press(mouse.Button.left)
                    self._mouse_held = True
            elif action == "mouse-up":
                pointer.release(mouse.Button.left)
                self._mouse_held = False
            return True

        if not RemotePanel._keyboard_permitted(self):
            return False

        if action == "text":
            value = message.get("text")
            if isinstance(value, str) and 0 < len(value) <= 200 and all(
                ch.isprintable() or ch in ("\n", "\t") for ch in value
            ):
                if trapped:
                    return True
                controller = keyboard.Controller()
                try:
                    if "\n" not in value and "\t" not in value:
                        controller.type(value)
                    else:
                        for ch in value:
                            if ch == "\n":
                                controller.tap(keyboard.Key.enter)
                            elif ch == "\t":
                                controller.tap(keyboard.Key.tab)
                            else:
                                controller.type(ch)
                except keyboard.Controller.InvalidCharacterException:
                    return False
                return True
            return False

        if action == "hotkey":
            mods = message.get("modifiers")
            raw_key = message.get("key")
            if (not isinstance(mods, list) or len(mods) > 4 or not isinstance(raw_key, str)
                    or not all(isinstance(m, str) and m in MODIFIER_KEYS for m in mods)):
                return False
            key_name = raw_key.lower()
            mod_set = set(mods)
            if mod_set == {"ctrl"} and key_name in ("1", "2", "3"):
                return self.apply_remote_mode(REMOTE_MODES[f"ctrl+{key_name}"])
            if not mod_set and key_name == "f12":
                return self.apply_remote_mode("off")
            if len(key_name) == 1 and key_name.isascii() and key_name.isalnum():
                target = key_name
            elif key_name in SPECIAL_KEYS:
                target = getattr(keyboard.Key, SPECIAL_KEYS[key_name], None)
                if target is None:
                    return False
            else:
                return False
            if trapped:
                return True
            controller = keyboard.Controller()
            resolved_mods = []
            for m in dict.fromkeys(mods):
                k = getattr(keyboard.Key, MODIFIER_KEYS[m], None)
                if k is None:
                    return False
                resolved_mods.append(k)
            pressed = []
            try:
                for mod_key in resolved_mods:
                    controller.press(mod_key)
                    pressed.append(mod_key)
                controller.tap(target)
            finally:
                for mod_key in reversed(pressed):
                    try:
                        controller.release(mod_key)
                    except Exception:
                        pass
            return True

        key_lookup = message.get("key") if action == "key" else action
        if isinstance(key_lookup, str) and key_lookup.lower() in SPECIAL_KEYS:
            key_id = key_lookup.lower()
            if key_id == "f12":
                return self.apply_remote_mode("off")
            if trapped:
                return True
            key_attr = SPECIAL_KEYS[key_id]
            key_obj = getattr(keyboard.Key, key_attr, None)
            if key_obj is None:
                return False
            keyboard.Controller().tap(key_obj)
            return True
        return False
