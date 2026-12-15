"""Offline, packaged release entry point. Original three trap modes remain in Assets."""
import argparse
import tkinter as tk
from tkinter import messagebox
from spiderpot_support import config_path, load_config, show_captures


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--configure", action="store_true")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--tutorial", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--captures", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--startup", action="store_true")
    parser.add_argument("--phone", action="store_true", help="Telefon eşleştir penceresini aç")
    parser.add_argument("--oauth-callback", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.oauth_callback:
        from spiderpot_google import deliver_oauth_callback
        deliver_oauth_callback(args.oauth_callback)
        return
    from spiderpot_upgrade import PhoneSignal, RuntimeLock
    open_panel = args.phone or not any((
        args.setup, args.configure, args.captures, args.run, args.startup, args.tutorial, args.check
    ))
    if args.phone and PhoneSignal.request():
        return
    from Assets.Spiderpot_Core import set_dpi_awareness
    set_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    if args.captures:
        show_captures(root)
        root.deiconify()
        root.mainloop()
        return
    first_setup = not config_path().is_file()
    if not args.phone and (args.setup or args.configure or first_setup):
        if args.startup:
            root.destroy()  # Startup never prompts before first-run setup.
            return
        from Spiderpot_Kurulum import SpiderpotBuilderApp
        SpiderpotBuilderApp(root, setup_finish=args.setup or first_setup)
        root.deiconify()
        root.mainloop()
        return
    runtime = RuntimeLock()
    if runtime.already_running:
        if open_panel:
            if not PhoneSignal.request(wait=True):
                messagebox.showinfo("Spiderpot", "Açık sürüm Kontrol panelini açamadı. "
                                    "Spiderpot’u güncel sürümle yeniden başlatın.", parent=root)
        elif not args.startup:
            messagebox.showinfo("Spiderpot", "Spiderpot zaten açık. Sağ alttaki kırmızı daire simgesinden ayarlara ulaşabilirsiniz.", parent=root)
        runtime.close()
        root.destroy()
        return
    try:
        with PhoneSignal(initial=open_panel) as phone:
            from Assets.Spiderpot_Core import SpiderpotApp
            app = SpiderpotApp(root, load_config())
            def callback_error(kind, error, trace):
                app.stop_system()
                messagebox.showerror("Spiderpot", "Tuzak durduruldu.\n" + str(error), parent=root)
            root.report_callback_exception = callback_error
            root.protocol("WM_DELETE_WINDOW", app.real_quit)
            root.after_idle(app.poll_phone, phone)
            if args.tutorial and not args.phone:
                root.after_idle(app.open_tutorial)
            elif args.check and not args.phone:
                root.after_idle(app.open_check)
            root.mainloop()
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
