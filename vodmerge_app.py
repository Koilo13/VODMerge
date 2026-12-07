"""
VODMerge - watch Twitch VODs with chat on the side and the muted sound restored from YouTube.
"""
import multiprocessing
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import vodmerge_core as core


def resource(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit in ("GB", "TB") else f"{n:.0f} {unit}"
        n /= 1024.0


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = core.load_config()
        self.q = queue.Queue()
        self.job = None
        self.busy_tools = False

        root.title(f"{core.APP} {core.VERSION}")
        self._icons = []
        try:
            root.iconbitmap(default=resource("icon.ico"))
        except Exception:
            pass
        try:
            for size in (256, 128, 64, 48, 40, 32, 24, 20, 16):
                self._icons.append(tk.PhotoImage(file=resource(f"icons/icon{size}.png")))
            root.iconphoto(True, *self._icons)
        except Exception:
            pass
        self.k = max(1.0, root.winfo_fpixels("1i") / 96.0)   # display scaling factor
        root.minsize(int(720 * self.k), int(560 * self.k))
        style = ttk.Style()
        try:
            style.theme_use("vista" if core.IS_WIN else "clam")
        except Exception:
            pass
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"))
        style.configure("Big.TButton", font=("Segoe UI", 10, "bold"), padding=6)

        main = ttk.Frame(root, padding=12)
        main.pack(fill="both", expand=True)

        ttk.Label(main, text="VODMerge", style="Title.TLabel").pack(anchor="w")
        ttk.Label(main, text="Twitch VOD + Twitch chat + the muted sound brought back from YouTube").pack(anchor="w")

        # --- new stream
        box = ttk.LabelFrame(main, text=" New stream ", padding=10)
        box.pack(fill="x", pady=(10, 6))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Twitch VOD link:").grid(row=0, column=0, sticky="w", pady=3)
        self.tw = ttk.Entry(box)
        self.tw.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=3)
        ttk.Label(box, text="YouTube VOD link:").grid(row=1, column=0, sticky="w", pady=3)
        self.yt = ttk.Entry(box)
        self.yt.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=3)
        for e in (self.tw, self.yt):
            self._add_paste_menu(e)

        btns = ttk.Frame(box)
        btns.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.start_btn = ttk.Button(btns, text="Start", style="Big.TButton", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Label(btns, text="You can stop anytime - press Start with the same links later to continue.",
                  foreground="gray").pack(side="left", padx=6)

        self.status = ttk.Label(box, text="Ready.")
        self.status.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 2))
        self.bar = ttk.Progressbar(box, mode="determinate", maximum=100)
        self.bar.grid(row=4, column=0, columnspan=2, sticky="ew")
        style.configure("StatCap.TLabel", font=("Segoe UI", 8), foreground="gray")
        style.configure("StatVal.TLabel", font=("Segoe UI", 13, "bold"))
        stats = ttk.Frame(box)
        stats.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.stat = {}
        for i, (key, cap) in enumerate((("progress", "PROGRESS"), ("done", "DOWNLOADED"),
                                        ("speed", "SPEED"), ("eta", "TIME LEFT"))):
            stats.columnconfigure(i, weight=1, uniform="stat")
            cell = ttk.Frame(stats)
            cell.grid(row=0, column=i, sticky="w")
            ttk.Label(cell, text=cap, style="StatCap.TLabel").pack(anchor="w")
            v = ttk.Label(cell, text="\u2013", style="StatVal.TLabel")
            v.pack(anchor="w")
            self.stat[key] = v
        self.detail = ttk.Label(box, text="", foreground="gray")
        self.detail.grid(row=6, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # --- library
        lib = ttk.LabelFrame(main, text=" Your streams ", padding=10)
        lib.pack(fill="both", expand=True, pady=6)
        cols = ("size", "note")
        self.tree = ttk.Treeview(lib, columns=cols, height=7, selectmode="browse")
        self.tree.heading("#0", text="Stream")
        self.tree.heading("size", text="Size on disk")
        self.tree.heading("note", text="")
        self.tree.column("#0", width=int(220 * self.k))
        self.tree.column("size", width=int(110 * self.k), anchor="e")
        self.tree.column("note", width=int(260 * self.k))
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(lib, orient="vertical", command=self.tree.yview)
        sb.pack(side="left", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", lambda e: self.watch(False))

        side = ttk.Frame(lib)
        side.pack(side="left", fill="y", padx=(10, 0))
        ttk.Button(side, text="Watch", style="Big.TButton", command=lambda: self.watch(False)).pack(fill="x")
        ttk.Button(side, text="Watch (chat on video)", command=lambda: self.watch(True)).pack(fill="x", pady=(6, 0))
        ttk.Button(side, text="Open folder", command=self.open_folder).pack(fill="x", pady=(18, 0))
        ttk.Button(side, text="Free up space", command=self.free_space).pack(fill="x", pady=(6, 0))
        ttk.Button(side, text="Delete stream", command=self.delete).pack(fill="x", pady=(6, 0))

        # --- bottom bar
        bottom = ttk.Frame(main)
        bottom.pack(fill="x", pady=(6, 0))
        ttk.Label(bottom, text="Streams folder:").pack(side="left")
        self.lib_lbl = ttk.Label(bottom, text=self.cfg["library"], foreground="gray")
        self.lib_lbl.pack(side="left", padx=4)
        ttk.Button(bottom, text="Change...", command=self.change_library).pack(side="left", padx=4)
        self.log_btn = ttk.Button(bottom, text="Show details", command=self.toggle_log)
        self.log_btn.pack(side="right")
        self.tools_btn = ttk.Button(bottom, text="Update tools", command=self.update_tools)
        self.tools_btn.pack(side="right", padx=6)

        self.logbox = ScrolledText(main, height=10, font=("Consolas", 9), state="disabled")
        self.log_visible = False

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh()
        self.root.after(100, self.poll)
        self.root.after(300, self.first_run_check)

    # ---------------------------------------------------------------- small helpers
    def _add_paste_menu(self, entry):
        m = tk.Menu(entry, tearoff=0)
        m.add_command(label="Paste", command=lambda: entry.event_generate("<<Paste>>"))
        m.add_command(label="Clear", command=lambda: entry.delete(0, "end"))
        entry.bind("<Button-3>", lambda e: m.tk_popup(e.x_root, e.y_root))

    def emit(self, *msg):
        self.q.put(msg)

    def log(self, s):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", s + "\n")
        lines = int(self.logbox.index("end-1c").split(".")[0])
        if lines > 3000:
            self.logbox.delete("1.0", f"{lines - 3000}.0")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def toggle_log(self):
        if self.log_visible:
            self.logbox.pack_forget()
            self.log_btn.configure(text="Show details")
        else:
            self.logbox.pack(fill="both", expand=False, pady=(6, 0))
            self.log_btn.configure(text="Hide details")
        self.log_visible = not self.log_visible

    def set_busy(self, busy):
        self.start_btn.configure(state="disabled" if busy else "normal")
        self.stop_btn.configure(state="normal" if busy and self.job else "disabled")
        self.tools_btn.configure(state="disabled" if busy else "normal")
        for e in (self.tw, self.yt):
            e.configure(state="disabled" if busy else "normal")

    def selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo(core.APP, "Select a stream in the list first.")
            return None
        return sel[0]

    def flash(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(500, lambda: self.root.attributes("-topmost", False))
            self.root.bell()
        except Exception:
            pass

    # ---------------------------------------------------------------- tools
    def first_run_check(self):
        miss = core.missing_tools()
        if not miss:
            return
        if not core.IS_WIN:
            self.status.configure(text="Tools missing: " + ", ".join(miss))
            return
        if messagebox.askyesno(core.APP, "Welcome!\n\nVODMerge needs to download a few free tools the first time "
                               "(yt-dlp, FFmpeg, Deno, TwitchDownloader, mpv - about 250 MB).\n\nDownload them now?"):
            self.update_tools()
        else:
            self.status.configure(text="The tools are needed before you can start. Press 'Update tools'.")

    def update_tools(self):
        if not core.IS_WIN:
            messagebox.showinfo(core.APP, "Automatic tool download only works on Windows.")
            return
        self.busy_tools = True
        self.set_busy(True)
        self.status.configure(text="Downloading tools ...")
        self.bar.configure(mode="determinate", value=0)

        def work():
            try:
                core.install_tools(lambda s: self.emit("log", s), lambda p: self.emit("progress", p))
                self.emit("tools_ok")
            except Exception as e:
                self.emit("tools_err", str(e))

        threading.Thread(target=work, daemon=True).start()

    # ---------------------------------------------------------------- job control
    def start(self):
        if core.missing_tools():
            messagebox.showwarning(core.APP, "The tools aren't downloaded yet. Press 'Update tools' first.")
            return
        tw, yt = self.tw.get().strip(), self.yt.get().strip()
        if not tw or not yt:
            messagebox.showwarning(core.APP, "Paste both links first: the Twitch VOD and the YouTube VOD "
                                   "of the same stream.")
            return
        self.bar.configure(value=0)
        self.job = core.Job(tw, yt, self.cfg["library"], self.emit)
        self.set_busy(True)
        self.status.configure(text="Starting ...")
        self.log(f"=== New job: {tw}")
        self.job.start()

    def stop(self):
        if self.job and messagebox.askyesno(core.APP, "Stop processing?\n\nFinished steps are kept. Press Start "
                                            "with the same links later to continue."):
            self.status.configure(text="Stopping ...")
            self.stop_btn.configure(state="disabled")
            threading.Thread(target=self.job.stop, daemon=True).start()

    def on_close(self):
        if self.job and self.job.is_alive():
            if not messagebox.askyesno(core.APP, "A stream is still being processed. Stop it and quit?\n\n"
                                       "You can continue it later with the same links."):
                return
            self.job.stop()
        self.root.destroy()

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log(msg[1])
                elif kind == "progress":
                    if msg[1] is None:
                        self.bar.configure(mode="indeterminate")
                        self.bar.start(15)
                    else:
                        if str(self.bar.cget("mode")) != "determinate":
                            self.bar.stop()
                            self.bar.configure(mode="determinate")
                        self.bar.configure(value=msg[1])
                elif kind == "step":
                    self.status.configure(text=f"Step {msg[1] + 1} of 5: {msg[2]} ...")
                    self.clear_stats()
                elif kind == "stats":
                    st = msg[1]
                    for key, lbl in self.stat.items():
                        if key in st:
                            lbl.configure(text=st[key])
                    self.detail.configure(text=st.get("text", ""))
                elif kind == "folder":
                    self.log(f"Saving to folder: {msg[1]}")
                elif kind == "done":
                    self.finish()
                    name = os.path.basename(msg[1])
                    self.status.configure(text=f"Done! {name} is ready (took {msg[2]}).")
                    self.refresh(select=name)
                    self.flash()
                    messagebox.showinfo(core.APP, f"Stream {name} is ready (took {msg[2]}).\n\n"
                                        "Select it in the list and press Watch.")
                elif kind == "stopped":
                    self.finish()
                    self.status.configure(text="Stopped. Press Start with the same links to continue later.")
                elif kind == "error":
                    self.finish()
                    self.status.configure(text="Something went wrong - see the message.")
                    self.flash()
                    messagebox.showerror(core.APP, msg[1] + "\n\nPress 'Show details' to see the full log. "
                                         "You can press Start again to continue where it stopped.")
                elif kind == "tools_ok":
                    self.busy_tools = False
                    self.set_busy(False)
                    self.bar.configure(value=100)
                    self.status.configure(text="Tools are ready. Paste the two links and press Start.")
                elif kind == "tools_err":
                    self.busy_tools = False
                    self.set_busy(False)
                    self.status.configure(text="Downloading the tools failed.")
                    messagebox.showerror(core.APP, "Downloading the tools failed:\n\n" + msg[1] +
                                         "\n\nCheck your internet connection and press 'Update tools' to retry.")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def clear_stats(self):
        for lbl in self.stat.values():
            lbl.configure(text="\u2013")
        self.detail.configure(text="")

    def finish(self):
        self.clear_stats()
        self.bar.stop()
        self.bar.configure(mode="determinate")
        self.job = None
        self.set_busy(False)

    # ---------------------------------------------------------------- library
    def refresh(self, select=None):
        self.tree.delete(*self.tree.get_children())
        for s in core.list_streams(self.cfg["library"]):
            note = "processing files can be removed" if s["cleanable"] else ""
            self.tree.insert("", "end", iid=s["path"], text=s["name"], values=(human_size(s["size"]), note))
        if select:
            p = os.path.join(self.cfg["library"], select)
            if self.tree.exists(p):
                self.tree.selection_set(p)
                self.tree.see(p)

    def watch(self, overlay):
        p = self.selected()
        if p:
            try:
                core.watch(p, overlay)
            except Exception as e:
                messagebox.showerror(core.APP, f"Could not start the player:\n{e}")

    def open_folder(self):
        p = self.tree.selection()[0] if self.tree.selection() else self.cfg["library"]
        os.makedirs(p, exist_ok=True)
        if core.IS_WIN:
            os.startfile(p)
        else:
            subprocess.Popen(["xdg-open", p])

    def free_space(self):
        p = self.selected()
        if p and messagebox.askyesno(core.APP, "Delete the files that were only needed for processing "
                                     "(the original downloads)?\n\nThe stream stays watchable."):
            core.free_space(p)
            self.refresh(select=os.path.basename(p))

    def delete(self):
        p = self.selected()
        if p and messagebox.askyesno(core.APP, f"Delete {os.path.basename(p)} completely?\n\n"
                                     "This can't be undone.", icon="warning"):
            shutil.rmtree(p, ignore_errors=True)
            self.refresh()

    def change_library(self):
        if self.job:
            messagebox.showinfo(core.APP, "Wait until the current stream is finished.")
            return
        d = filedialog.askdirectory(title="Choose the folder for your streams", initialdir=self.cfg["library"])
        if d:
            self.cfg["library"] = os.path.normpath(d)
            core.save_config(self.cfg)
            self.lib_lbl.configure(text=self.cfg["library"])
            self.refresh()


def main():
    multiprocessing.freeze_support()
    core.setup_env()
    if core.IS_WIN:
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VODMerge.App")
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)   # sharp text and icons on scaled displays
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
