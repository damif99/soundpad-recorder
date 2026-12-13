"""
Soundpad Recorder  (instant-replay mode)
----------------------------------------
Always listens to whatever your PC is playing (WASAPI loopback) into a rolling
buffer. Press a hotkey to SAVE THE LAST N SECONDS:
  F9  -> last 5 seconds
  F10 -> last 10 seconds
The clip is saved as .wav, added to Soundpad, and bound to the next free hotkey
(Ctrl+Alt+1, 2, ...) that plays it through Soundpad (speakers + mic).

Requires Soundpad to be running (Steam version) - uses its remote-control pipe.
"""
import collections
import ctypes
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
import wave
import xml.etree.ElementTree as ET
from datetime import datetime
from tkinter import messagebox, ttk

import keyboard
import numpy as np
import pyaudiowpatch as pyaudio

APP_NAME = "Soundpad Recorder"
VERSION = "1.4"        # bump this before running make_update.py
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "SoundpadRecorder")
STATE_FILE = os.path.join(DATA_DIR, "settings.json")
LEGACY_STATE_FILE = os.path.join(SCRIPT_DIR, "recorder_state.json")
PIPE = r"\\.\pipe\sp_remote_control"
SOUNDPAD_STEAM_URL = "steam://rungameid/629520"


def documents_dir():
    """Real Documents folder (handles OneDrive redirection)."""
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
        return buf.value
    return os.path.join(os.path.expanduser("~"), "Documents")


DEFAULTS = {
    "clip_a_key": "f9",
    "clip_a_seconds": 5,
    "clip_b_key": "f10",
    "clip_b_seconds": 10,
    "rec_start_key": "f6",           # manual recording (same key for both = toggle)
    "rec_stop_key": "f7",
    "rec_max_seconds": 300,
    "stop_all_key": "f8",            # stops whatever Soundpad is playing
    "save_dir": os.path.join(documents_dir(), "Soundpad Recordings"),
    "seen_help": False,
    "auto_update_check": True,       # look for a newer GitHub release at startup
    "trim_silence": True,
    "play_on_mic": True,             # send to Soundpad's mic output (others hear it)
    "play_on_speakers": True,        # also hear it yourself
    "hotkey_pool": [f"ctrl+alt+{k}" for k in "1234567890qwertyuiopasdfghjklzxcvbnm"],
    "clips": [],                     # [{"path":..., "title":..., "hotkey":...}]
}
OBSOLETE_KEYS = ("record_key", "stop_key", "max_seconds")


# --------------------------------------------------------------------------- state
def load_state():
    st = dict(DEFAULTS)
    os.makedirs(DATA_DIR, exist_ok=True)
    src = STATE_FILE if os.path.exists(STATE_FILE) else (
        LEGACY_STATE_FILE if os.path.exists(LEGACY_STATE_FILE) else None)
    if src:
        try:
            with open(src, "r", encoding="utf-8") as f:
                st.update(json.load(f))
        except Exception as e:
            print("Could not read state:", e)
    for k in OBSOLETE_KEYS:
        st.pop(k, None)
    return st


def save_state(st):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------------ soundpad
class Soundpad:
    """Tiny client for Soundpad's named-pipe remote control."""

    lock = threading.Lock()

    def send(self, cmd, retries=5):
        with self.lock:
            last = None
            for _ in range(retries):
                try:
                    with open(PIPE, "r+b", buffering=0) as p:
                        p.write(cmd.encode("utf-8"))
                        return p.read(8 * 1024 * 1024).decode("utf-8", "replace")
                except OSError as e:  # pipe busy / not running
                    last = e
                    time.sleep(0.05)
            raise ConnectionError(f"Soundpad not reachable ({last}). Is Soundpad open?")

    def alive(self):
        try:
            self.send("GetSoundlist()", retries=1)
            return True
        except Exception:
            return False

    def sound_list(self):
        xml = self.send("GetSoundlist()")
        start = xml.find("<")
        if start < 0:
            return []
        root = ET.fromstring(xml[start:])
        return [(int(s.get("index")), s.get("url", ""), s.get("title", ""))
                for s in root.iter("Sound")]

    def index_of(self, path):
        want = os.path.normcase(os.path.normpath(path))
        for idx, url, _ in self.sound_list():
            if os.path.normcase(os.path.normpath(url)) == want:
                return idx
        return None

    def add(self, path):
        r = self.send(f'DoAddSound("{path}")')
        if not r.startswith("R-200"):
            raise RuntimeError(f"Soundpad refused the file: {r}")
        return r

    def play(self, index, speakers=True, mic=True):
        s, m = ("true" if speakers else "false"), ("true" if mic else "false")
        return self.send(f"DoPlaySound({index}, {s}, {m})")

    def stop(self):
        return self.send("DoStopSound()")

    def remove(self, path):
        """Remove one sound from the Soundpad list (file on disk untouched).

        Guarded: if anything other than our entry disappears, it is re-added.
        Returns True if our entry is gone afterwards.
        """
        before = self.sound_list()
        want = os.path.normcase(os.path.normpath(path))
        idx = next((i for i, u, _ in before
                    if os.path.normcase(os.path.normpath(u)) == want), None)
        if idx is None:
            return True
        if not self.send(f"DoSelectIndex({idx})").startswith("R-200"):
            return False
        self.send("DoRemoveSelectedEntries(false)")
        time.sleep(0.2)
        after_urls = {os.path.normcase(os.path.normpath(u)) for _, u, _ in self.sound_list()}
        for _, url, _ in before:
            n = os.path.normcase(os.path.normpath(url))
            if n != want and n not in after_urls:   # safety net: put back anything else
                try:
                    self.add(url)
                except Exception:
                    pass
        return want not in after_urls


# ------------------------------------------------------------------- replay buffer
class ReplayBuffer:
    """Continuously captures the default output device into a time-stamped ring buffer.

    Must be driven from a single thread with COM initialised (see App.audio_worker).
    Note: Windows only delivers loopback audio while something is playing, so
    silent gaps are skipped - "last 10 s" means the last 10 s that had sound.
    """

    def __init__(self, keep_seconds):
        self.keep = keep_seconds
        self.pa = None
        self.stream = None
        self.dev_name = None
        self.rate = 48000
        self.channels = 2
        self.chunks = collections.deque()   # (monotonic_time, bytes)
        self.lock = threading.Lock()
        self.manual = None                  # list of bytes while manually recording
        self.manual_started = 0.0

    def start_manual(self):
        with self.lock:
            self.manual = []
        self.manual_started = time.monotonic()

    def stop_manual(self):
        with self.lock:
            data, self.manual = b"".join(self.manual or []), None
        return np.frombuffer(data, dtype=np.int16).reshape(-1, self.channels)

    @property
    def manual_recording(self):
        return self.manual is not None

    def _cb(self, data, frames, t, status):
        now = time.monotonic()
        with self.lock:
            if self.manual is not None:
                self.manual.append(data)
            self.chunks.append((now, data))
            cutoff = now - self.keep
            while self.chunks and self.chunks[0][0] < cutoff:
                self.chunks.popleft()
        return (None, pyaudio.paContinue)

    def start(self):
        self.close()
        self.pa = pyaudio.PyAudio()
        dev = self.pa.get_default_wasapi_loopback()
        self.rate = int(dev["defaultSampleRate"])
        self.channels = int(dev["maxInputChannels"])
        with self.lock:
            self.chunks.clear()
        self.stream = self.pa.open(format=pyaudio.paInt16, channels=self.channels,
                                   rate=self.rate, input=True,
                                   input_device_index=dev["index"],
                                   frames_per_buffer=1024, stream_callback=self._cb)
        self.dev_name = dev["name"].replace(" [Loopback]", "")
        return self.dev_name

    def close(self):
        if self.stream:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.pa:
            try:
                self.pa.terminate()
            except Exception:
                pass
            self.pa = None

    def default_device_changed(self):
        """Cheap check using a throwaway PyAudio (device list is cached per instance)."""
        pa = pyaudio.PyAudio()
        try:
            name = pa.get_default_wasapi_loopback()["name"].replace(" [Loopback]", "")
        finally:
            pa.terminate()
        return name != self.dev_name

    @property
    def healthy(self):
        return self.stream is not None and self.stream.is_active()

    def grab(self, seconds):
        cutoff = time.monotonic() - seconds
        with self.lock:
            data = b"".join(d for t, d in self.chunks if t >= cutoff)
        return np.frombuffer(data, dtype=np.int16).reshape(-1, self.channels)

    @staticmethod
    def trim(audio, rate, thresh=200, pad=0.05):
        if audio.size == 0:
            return audio
        loud = np.where(np.abs(audio).max(axis=1) > thresh)[0]
        if loud.size == 0:
            return audio[:0]
        p = int(rate * pad)
        return audio[max(0, loud[0] - p): loud[-1] + p]

    def write_wav(self, audio, path):
        with wave.open(path, "wb") as w:
            w.setnchannels(self.channels)
            w.setsampwidth(2)
            w.setframerate(self.rate)
            w.writeframes(audio.astype(np.int16).tobytes())


# ----------------------------------------------------------------------------- app
class App:
    def __init__(self):
        self.st = load_state()
        os.makedirs(self.st["save_dir"], exist_ok=True)
        self.sp = Soundpad()
        self.ui_q = queue.Queue()
        self.hotkey_handles = []
        self.buffer = None

        self.root = tk.Tk()
        self.root.title(f"{APP_NAME}  v{VERSION}")
        ico = os.path.join(getattr(sys, "_MEIPASS", SCRIPT_DIR), "icon.ico")
        if os.path.exists(ico):
            try:
                self.root.iconbitmap(ico)
            except Exception:
                pass
        self.root.geometry("780x440")
        self.root.minsize(560, 300)
        self.build_ui()

        # All WASAPI work happens on one thread that has COM initialised,
        # otherwise PortAudio fails with "-9999 Unanticipated host error".
        self.audio_q = queue.Queue()
        threading.Thread(target=self.audio_worker, daemon=True).start()

        self.register_hotkeys()
        self.refresh_list()
        self.root.after(100, self.pump)
        self.root.after(500, self.check_soundpad)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        threading.Thread(target=self.ensure_soundpad, daemon=True).start()
        if not self.st.get("seen_help"):
            self.root.after(400, self.show_help)
        if os.environ.get("SPR_UPDATED"):
            self.set_status(f"Updated to v{VERSION} ✓", "green")
        if self.st.get("auto_update_check", True):
            self.root.after(3000, lambda: self.check_online(silent=True))

    # ------------------------------------------------------- online updates
    def check_online(self, silent=False):
        def work():
            try:
                ver, url, page = fetch_latest_release()
                if version_tuple(ver) > version_tuple(VERSION):
                    self.ui_q.put(("update_avail", ver, url, page))
                elif not silent:
                    self.ui_q.put(("info", f"You're on the latest version (v{VERSION})."))
            except Exception as e:
                if not silent:
                    self.ui_q.put(("error", f"Couldn't check for updates:\n{e}"))
        threading.Thread(target=work, daemon=True).start()

    def show_update_banner(self, ver, url, page):
        import webbrowser
        b = self.banner
        for w in b.winfo_children():
            w.destroy()
        if url:
            tk.Label(b, text=f"⬆  Update v{ver} is available", bg="#fff4c2",
                     font=("Segoe UI", 10, "bold")).pack(side="left", padx=(8, 12))
            self.install_btn = ttk.Button(b, text="Install now",
                                          command=lambda: self.install_online(ver, url))
            self.install_btn.pack(side="left")
        else:
            tk.Label(b, text=f"⬆  v{ver} is available - this one needs a full download", bg="#fff4c2",
                     font=("Segoe UI", 10, "bold")).pack(side="left", padx=(8, 12))
            ttk.Button(b, text="Download", command=lambda: webbrowser.open(page)).pack(side="left")
        ttk.Button(b, text="What's new", command=lambda: webbrowser.open(page)).pack(side="left", padx=4)
        ttk.Button(b, text="Later", command=b.pack_forget).pack(side="right", padx=8)
        b.pack(fill="x", padx=8, pady=(0, 4), before=self.mid)

    def install_online(self, ver, url):
        self.install_btn.config(state="disabled", text="Downloading...")

        def work():
            try:
                installed = install_update_file(download_update(url))
                self.ui_q.put(("update_installed", installed))
            except Exception as e:
                self.ui_q.put(("update_failed", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def restart_into_update(self, ver):
        """Returns True if the app is shutting down to restart."""
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(APP_NAME, f"Installed v{ver}. (Dev mode: restart manually.)")
            return False
        messagebox.showinfo(APP_NAME, f"Update v{ver} installed. The app will now restart.")
        import subprocess
        self.quit()
        subprocess.Popen([sys.executable, "--restart"], close_fds=True)
        return True

    def update_menu(self, button):
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Check for updates online", command=lambda: self.check_online(silent=False))
        m.add_command(label="Install from file...", command=self.install_update_dialog)
        m.add_separator()
        m.add_command(label="Open project page", command=lambda: __import__("webbrowser").open(
            f"https://github.com/{GITHUB_REPO}"))
        m.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())

    def install_update_dialog(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            parent=self.root, title="Choose a Soundpad Recorder update",
            filetypes=[("Soundpad Recorder update", "*.sprupdate"), ("All files", "*.*")])
        if not path:
            return
        try:
            ver = install_update_file(path)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"That update couldn't be installed:\n{e}")
            return
        self.restart_into_update(ver)

    def ensure_soundpad(self):
        if self.sp.alive():
            return
        import subprocess
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Soundpad.exe", "/NH"],
                                 capture_output=True, text=True,
                                 creationflags=subprocess.CREATE_NO_WINDOW).stdout
        except Exception:
            out = ""
        running = "Soundpad.exe" in out
        if not running:
            self.ui_q.put(("sp", "Soundpad: starting..."))
            try:
                os.startfile(SOUNDPAD_STEAM_URL)
            except Exception:
                pass

    def show_help(self):
        s = self.st
        messagebox.showinfo(f"{APP_NAME} - how it works", (
            "This app is always listening to whatever your PC is playing.\n\n"
            f"  {keyname(s['clip_a_key'])}  =  save the last {s['clip_a_seconds']} seconds\n"
            f"  {keyname(s['clip_b_key'])}  =  save the last {s['clip_b_seconds']} seconds\n"
            f"  {keyname(s['rec_start_key'])} / {keyname(s['rec_stop_key'])}  =  manual record start / stop\n"
            f"  {keyname(s['stop_all_key'])}  =  stop whatever Soundpad is playing\n\n"
            "Right-click a clip to play it, change its hotkey or delete it.\n\n"
            "Each saved clip is added to Soundpad automatically and gets its own "
            "hotkey (Ctrl+Alt+1, Ctrl+Alt+2, ...). Press it to play the clip through "
            "your mic in Discord / games.\n\n"
            "Needs: Soundpad (Steam) running, and Soundpad set up as your mic as usual.\n"
            "Tip: if hotkeys don't work while a game is focused, right-click the app "
            "and 'Run as administrator'.\n\n"
            f"Clips are saved to:\n{s['save_dir']}"))
        s["seen_help"] = True
        save_state(s)

    # ------------------------------------------------------- audio thread
    def keep_seconds(self):
        return max(self.st["clip_a_seconds"], self.st["clip_b_seconds"]) + 2

    def audio_worker(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        self.buffer = ReplayBuffer(self.keep_seconds())
        self._start_buffer()
        last_check = time.monotonic()
        while True:
            try:
                job = self.audio_q.get(timeout=1.0)
            except queue.Empty:
                job = False
            if job is None:
                self.buffer.close()
                self.audio_q.task_done()
                break
            if job:
                try:
                    job()
                except Exception as e:
                    self.ui_q.put(("error", str(e)))
                finally:
                    self.audio_q.task_done()
            # every ~3 s: restart if the stream died or the default output changed
            if time.monotonic() - last_check > 3 and not self.buffer.manual_recording:
                last_check = time.monotonic()
                try:
                    if not self.buffer.healthy or self.buffer.default_device_changed():
                        self._start_buffer()
                except Exception:
                    pass

    def _start_buffer(self):
        try:
            name = self.buffer.start()
            self.ui_q.put(("listen", f"● Listening: {name}", "green"))
        except Exception as e:
            self.ui_q.put(("listen", f"Not listening: {e}", "red"))

    # ---------------------------------------------------------------- ui
    def build_ui(self):
        top = ttk.Frame(self.root, padding=8)
        top.pack(fill="x")
        self.status = tk.StringVar(value="Starting...")
        self.listen = tk.StringVar(value="")
        self.sp_status = tk.StringVar(value="Soundpad: checking...")
        self.status_lbl = tk.Label(top, textvariable=self.status, font=("Segoe UI", 13, "bold"))
        self.status_lbl.pack(side="left")
        ttk.Label(top, textvariable=self.sp_status).pack(side="right")

        self.banner = tk.Frame(self.root, bg="#fff4c2", pady=4)   # shown when an update exists
        mid = ttk.Frame(self.root, padding=(8, 0))
        mid.pack(fill="x")
        self.mid = mid
        self.listen_lbl = tk.Label(mid, textvariable=self.listen, fg="green")
        self.listen_lbl.pack(side="left")

        keys = ttk.Frame(self.root, padding=(8, 4, 8, 0))
        keys.pack(fill="x")
        self.keys_lbl = ttk.Label(keys)
        self.keys_lbl.pack(side="left")
        ttk.Button(keys, text="Help", command=self.show_help).pack(side="right")
        upd = ttk.Button(keys, text="Update ▾")
        upd.config(command=lambda: self.update_menu(upd))
        upd.pack(side="right", padx=4)
        ttk.Button(keys, text="Settings", command=self.change_keys).pack(side="right", padx=4)
        self.update_keys_label()

        cols = ("title", "hotkey")
        self.tree = ttk.Treeview(self.root, columns=cols, show="headings", height=10)
        self.tree.heading("title", text="Recorded clip")
        self.tree.heading("hotkey", text="Hotkey")
        self.tree.column("title", width=360)
        self.tree.column("hotkey", width=140, anchor="center")
        self.tree.pack(fill="both", expand=True, padx=8, pady=8)
        self.tree.bind("<Double-1>", lambda e: self.play_selected())
        self.tree.bind("<Delete>", lambda e: self.delete_selected())

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Play", command=self.play_selected)
        self.menu.add_command(label="Set hotkey...", command=self.rebind_selected)
        self.menu.add_command(label="Clear hotkey", command=self.clear_selected)
        self.menu.add_command(label="Show in folder", command=self.reveal_selected)
        self.menu.add_separator()
        self.menu.add_command(label="Delete", command=self.delete_selected)

        def popup(e):
            row = self.tree.identify_row(e.y)
            if row:
                self.tree.selection_set(row)
                self.tree.focus(row)
                self.menu.tk_popup(e.x_root, e.y_root)
        self.tree.bind("<Button-3>", popup)

        btns = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        btns.pack(fill="x")
        ttk.Button(btns, text="Play", command=self.play_selected).pack(side="left")
        ttk.Button(btns, text="Set hotkey...", command=self.rebind_selected).pack(side="left", padx=4)
        ttk.Button(btns, text="Clear hotkey", command=self.clear_selected).pack(side="left")
        ttk.Button(btns, text="Delete", command=self.delete_selected).pack(side="left", padx=4)
        ttk.Button(btns, text="Open folder",
                   command=lambda: os.startfile(self.st["save_dir"])).pack(side="right")

    def update_keys_label(self):
        s = self.st
        rec = (f"Record start/stop: {keyname(s['rec_start_key'])}" if s["rec_start_key"] and s["rec_start_key"] == s["rec_stop_key"]
               else f"Record: {keyname(s['rec_start_key'])} / Stop: {keyname(s['rec_stop_key'])}")
        self.keys_lbl.config(text=f"Last {s['clip_a_seconds']}s: {keyname(s['clip_a_key'])}   "
                                  f"Last {s['clip_b_seconds']}s: {keyname(s['clip_b_key'])}   "
                                  f"{rec}   Stop playback: {keyname(s['stop_all_key'])}")
        self.status.set("Ready")

    def refresh_list(self):
        self.tree.delete(*self.tree.get_children())
        for i, c in enumerate(self.st["clips"]):
            self.tree.insert("", "end", iid=str(i), values=(c["title"], c.get("hotkey") or "-"))
        kids = self.tree.get_children()
        if kids:
            self.tree.see(kids[-1])

    def selected(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def set_status(self, text, color="black"):
        self.ui_q.put(("status", text, color))

    def pump(self):
        try:
            while True:
                msg = self.ui_q.get_nowait()
                kind = msg[0]
                if kind == "status":
                    self.status.set(msg[1])
                    self.status_lbl.config(fg=msg[2])
                elif kind == "listen":
                    self.listen.set(msg[1])
                    self.listen_lbl.config(fg=msg[2])
                elif kind == "refresh":
                    self.refresh_list()
                elif kind == "hotkeys":
                    self.register_hotkeys()
                elif kind == "sp":
                    self.sp_status.set(msg[1])
                elif kind == "error":
                    messagebox.showerror("Soundpad Recorder", msg[1])
                elif kind == "info":
                    messagebox.showinfo(APP_NAME, msg[1])
                elif kind == "update_avail":
                    self.show_update_banner(*msg[1:])
                elif kind == "update_installed":
                    self.banner.pack_forget()
                    if self.restart_into_update(msg[1]):
                        return                  # app is closing
                elif kind == "update_failed":
                    self.install_btn.config(state="normal", text="Install now")
                    messagebox.showerror(APP_NAME, f"The update couldn't be installed:\n{msg[1]}")
        except queue.Empty:
            pass
        buf = self.buffer
        if buf and buf.manual_recording:
            secs = time.monotonic() - buf.manual_started
            self.status.set(f"● REC  {int(secs) // 60}:{int(secs) % 60:02d}   "
                            + (f"({keyname(self.st['rec_stop_key'])} to stop)" if self.st["rec_stop_key"]
                               else f"(no stop key - auto-stops at {self.st['rec_max_seconds'] // 60} min)"))
            self.status_lbl.config(fg="red")
            if secs > self.st["rec_max_seconds"] and not getattr(self, "_auto_stop", False):
                self._auto_stop = True
                self.audio_q.put(self._auto_stop_manual)
        self.root.after(100, self.pump)

    def _auto_stop_manual(self):
        self._auto_stop = False
        self.stop_manual()

    def check_soundpad(self):
        def work():
            ok = self.sp.alive()
            self.ui_q.put(("sp", "Soundpad: connected ✓" if ok else "Soundpad: NOT running ✗"))
        threading.Thread(target=work, daemon=True).start()
        self.root.after(5000, self.check_soundpad)

    # ----------------------------------------------------------- hotkeys
    def register_hotkeys(self):
        self.pause_hotkeys()
        s = self.st
        self.bind_errors = []

        def add(key, fn):
            if not key:          # key set to OFF
                return
            try:
                self.hotkey_handles.append(keyboard.add_hotkey(key, fn, suppress=False))
            except Exception as e:
                self.bind_errors.append(key)
                print(f"Could not bind {key}: {e}")

        add(s["clip_a_key"], lambda: self.audio_q.put(lambda: self.save_last(s["clip_a_seconds"])))
        add(s["clip_b_key"], lambda: self.audio_q.put(lambda: self.save_last(s["clip_b_seconds"])))
        if s["rec_start_key"] and s["rec_start_key"] == s["rec_stop_key"]:
            add(s["rec_start_key"], lambda: self.audio_q.put(self.toggle_manual))
        else:
            add(s["rec_start_key"], lambda: self.audio_q.put(self.start_manual))
            add(s["rec_stop_key"], lambda: self.audio_q.put(self.stop_manual))
        add(s["stop_all_key"], lambda: threading.Thread(target=self.safe(self.sp.stop), daemon=True).start())
        for c in s["clips"]:
            if c.get("hotkey"):
                path = c["path"]
                add(c["hotkey"], lambda p=path: threading.Thread(target=self.play_path, args=(p,), daemon=True).start())

    def safe(self, fn):
        def run():
            try:
                fn()
            except Exception as e:
                self.set_status(str(e), "orange")
        return run

    def next_free_hotkey(self):
        used = {c.get("hotkey") for c in self.st["clips"]}
        used |= {self.st[k] for k, _ in self.BASE_KEYS}
        for k in self.st["hotkey_pool"]:
            if k not in used:
                return k
        return None

    # ----------------------------------------------------------- saving
    def save_last(self, seconds):
        """Runs on the audio thread."""
        self.save_audio(self.buffer.grab(seconds), "Clip",
                        "Nothing to save (no PC audio in the buffer)")

    def start_manual(self):
        if not self.buffer.healthy:
            self.set_status("Can't record: not listening to any device", "red")
            return
        if not self.buffer.manual_recording:
            self.buffer.start_manual()
            self.set_status("● REC  0:00", "red")

    def stop_manual(self):
        if self.buffer.manual_recording:
            self.save_audio(self.buffer.stop_manual(), "Rec",
                            "Nothing recorded (was anything playing?)")

    def toggle_manual(self):
        if self.buffer.manual_recording:
            self.stop_manual()
        else:
            self.start_manual()

    def save_audio(self, audio, prefix, empty_msg):
        buf = self.buffer
        if self.st["trim_silence"]:
            audio = buf.trim(audio, buf.rate)
        if len(audio) < buf.rate * 0.2:
            self.set_status(empty_msg, "orange")
            return

        stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        title = f"{prefix} {stamp}"
        path = os.path.join(self.st["save_dir"], title + ".wav")
        buf.write_wav(audio, path)

        hotkey = self.next_free_hotkey()
        self.st["clips"].append({"path": path, "title": title, "hotkey": hotkey})
        save_state(self.st)
        self.ui_q.put(("hotkeys",))
        self.ui_q.put(("refresh",))

        secs = len(audio) / buf.rate
        try:
            self.sp.add(path)
            self.set_status(f"Saved {secs:.1f}s → Soundpad  [{(hotkey or 'no hotkey').upper()}]", "green")
        except Exception as e:
            self.set_status("Saved, but Soundpad not reachable - will add on first play", "orange")
            print(e)

    # ----------------------------------------------------------- playing
    def play_path(self, path):
        try:
            idx = self.sp.index_of(path)
            if idx is None:            # removed from Soundpad (or never added) -> re-add
                self.sp.add(path)
                time.sleep(0.2)
                idx = self.sp.index_of(path)
            if idx is None:
                raise RuntimeError("Soundpad didn't accept the file")
            self.sp.play(idx, self.st["play_on_speakers"], self.st["play_on_mic"])
        except Exception as e:
            self.set_status(f"Play failed: {e}", "orange")

    def play_selected(self):
        i = self.selected()
        if i is not None:
            threading.Thread(target=self.play_path, args=(self.st["clips"][i]["path"],), daemon=True).start()

    def rebind_selected(self):
        i = self.selected()
        if i is None:
            return
        win = tk.Toplevel(self.root)
        win.title("Set hotkey")
        win.geometry("300x90")
        tk.Label(win, text="Press the new key combo now...\n(Esc to cancel)", font=("Segoe UI", 11)).pack(expand=True)

        def apply(combo):
            win.destroy()
            if combo:
                base = next((lbl for k, lbl in self.BASE_KEYS if self.st.get(k) == combo), None)
                if base:
                    messagebox.showwarning("Set hotkey", f"{keyname(combo)} is already used for "
                                           f"\"{base}\".\nPick another key, or change it in Settings.")
                else:
                    for c in self.st["clips"]:
                        if c.get("hotkey") == combo:
                            c["hotkey"] = None
                    self.st["clips"][i]["hotkey"] = combo
                    save_state(self.st)
                    self.refresh_list()
            self.register_hotkeys()
        self.capture_combo(apply)

    def clear_selected(self):
        i = self.selected()
        if i is not None:
            self.st["clips"][i]["hotkey"] = None
            save_state(self.st)
            self.register_hotkeys()
            self.refresh_list()

    def reveal_selected(self):
        i = self.selected()
        if i is None:
            return
        import subprocess
        path = self.st["clips"][i]["path"]
        if os.path.exists(path):
            subprocess.Popen(["explorer", "/select,", path])
        else:
            os.startfile(self.st["save_dir"])

    def delete_selected(self):
        i = self.selected()
        if i is None:
            return
        clip = self.st["clips"][i]
        if not messagebox.askyesno("Delete clip", f"Delete \"{clip['title']}\"?\n\n"
                                   "This removes it from Soundpad and deletes the .wav file."):
            return
        # drop from our list right away; Soundpad + file cleanup in background
        self.st["clips"].remove(clip)
        save_state(self.st)
        self.register_hotkeys()
        self.refresh_list()

        def work():
            msg, color = f"Deleted {clip['title']}", "black"
            try:
                if not self.sp.remove(clip["path"]):
                    msg, color = f"Deleted file - remove \"{clip['title']}\" from Soundpad by hand", "orange"
            except Exception:
                msg, color = "Deleted - Soundpad not reachable, remove it there by hand", "orange"
            try:
                if os.path.exists(clip["path"]):
                    os.remove(clip["path"])
            except Exception as e:
                msg, color = f"Couldn't delete file: {e}", "orange"
            self.set_status(msg, color)
        threading.Thread(target=work, daemon=True).start()

    BASE_KEYS = [("clip_a_key", "Save last clip A"),
                 ("clip_b_key", "Save last clip B"),
                 ("rec_start_key", "Manual record: START"),
                 ("rec_stop_key", "Manual record: STOP"),
                 ("stop_all_key", "Stop Soundpad playback")]

    def pause_hotkeys(self):
        """Unhook every hotkey (so pressing keys while rebinding triggers nothing)."""
        for h in self.hotkey_handles:
            try:
                keyboard.remove_hotkey(h)
            except Exception:
                pass
        self.hotkey_handles = []

    def capture_combo(self, on_done):
        """Wait (in a thread) for the user to press a key combo; Esc cancels -> None."""
        self.pause_hotkeys()

        def work():
            try:
                combo = keyboard.read_hotkey(suppress=False)
            except Exception:
                combo = "esc"
            self.root.after(0, lambda: on_done(None if combo == "esc" else combo))
        threading.Thread(target=work, daemon=True).start()

    def change_keys(self):
        win = tk.Toplevel(self.root)
        win.title("Settings")
        win.resizable(False, False)
        win.transient(self.root)
        pending = {k: self.st.get(k) or "" for k, _ in self.BASE_KEYS}
        buttons = {}
        busy = {"key": None}
        toggle = tk.BooleanVar(value=bool(pending["rec_start_key"]) and
                               pending["rec_start_key"] == pending["rec_stop_key"])

        keys_box = ttk.LabelFrame(win, text="Hotkeys  (click a button, then press the keys you want)",
                                  padding=8)
        keys_box.grid(row=0, column=0, padx=10, pady=(10, 4), sticky="we")

        def refresh_buttons():
            if toggle.get():
                pending["rec_stop_key"] = pending["rec_start_key"]
            for k, b in buttons.items():
                if busy["key"] == k:
                    b.config(text="Press keys...  (Esc = cancel)")
                else:
                    b.config(text=keyname(pending[k]))
            buttons["rec_stop_key"].config(state="disabled" if toggle.get() else "normal")
            off_btns["rec_stop_key"].config(state="disabled" if toggle.get() else "normal")

        def bind(k):
            if busy["key"]:
                return
            busy["key"] = k
            refresh_buttons()

            def done(combo):
                busy["key"] = None
                if combo and win.winfo_exists():
                    assign(k, combo)
                if win.winfo_exists():
                    refresh_buttons()
                else:
                    self.register_hotkeys()
            self.capture_combo(done)

        def assign(k, combo):
            rec_pair = {"rec_start_key", "rec_stop_key"}
            for other, label in self.BASE_KEYS:
                if other == k or pending[other] != combo:
                    continue
                if toggle.get() and {k, other} == rec_pair:
                    continue                      # start/stop sharing a key is the toggle
                pending[other] = ""
                messagebox.showinfo("Settings", f"{keyname(combo)} was used for "
                                    f"\"{label}\" - that one is now OFF.", parent=win)
            clip = next((c for c in self.st["clips"] if c.get("hotkey") == combo), None)
            if clip and not messagebox.askyesno(
                    "Settings", f"{keyname(combo)} already plays \"{clip['title']}\".\n\n"
                    "Use it here instead? (That clip will lose its hotkey.)", parent=win):
                return
            pending[k] = combo

        off_btns = {}
        for r, (k, label) in enumerate(self.BASE_KEYS):
            ttk.Label(keys_box, text=label).grid(row=r, column=0, sticky="w", pady=3)
            b = ttk.Button(keys_box, width=28, command=lambda k=k: bind(k))
            b.grid(row=r, column=1, padx=6, pady=3)
            buttons[k] = b
            o = ttk.Button(keys_box, text="Off", width=5,
                           command=lambda k=k: (pending.__setitem__(k, ""), refresh_buttons()))
            o.grid(row=r, column=2, pady=3)
            off_btns[k] = o
        ttk.Checkbutton(keys_box, text="Use the START key to stop too (press once to start, again to stop)",
                        variable=toggle, command=refresh_buttons).grid(
            row=len(self.BASE_KEYS), column=0, columnspan=3, sticky="w", pady=(6, 0))

        len_box = ttk.LabelFrame(win, text="Clip lengths (seconds)", padding=8)
        len_box.grid(row=1, column=0, padx=10, pady=4, sticky="we")
        secs = {}
        for c, (k, label) in enumerate([("clip_a_seconds", "Clip A"), ("clip_b_seconds", "Clip B")]):
            ttk.Label(len_box, text=label).grid(row=0, column=c * 2, padx=(0 if c == 0 else 16, 4))
            v = tk.StringVar(value=str(self.st[k]))
            ttk.Spinbox(len_box, from_=1, to=120, width=5, textvariable=v).grid(row=0, column=c * 2 + 1)
            secs[k] = v

        folder = tk.StringVar(value=self.st["save_dir"])
        fr = ttk.LabelFrame(win, text="Save folder", padding=8)
        fr.grid(row=2, column=0, padx=10, pady=4, sticky="we")
        ttk.Label(fr, textvariable=folder, width=48).pack(side="left")

        def browse():
            from tkinter import filedialog
            d = filedialog.askdirectory(parent=win, initialdir=folder.get())
            if d:
                folder.set(os.path.normpath(d))
        ttk.Button(fr, text="Browse...", command=browse).pack(side="left", padx=4)

        def reset():
            for k, _ in self.BASE_KEYS:
                pending[k] = DEFAULTS[k]
            for k, v in secs.items():
                v.set(str(DEFAULTS[k]))
            toggle.set(False)
            refresh_buttons()

        def close():
            win.destroy()
            if not busy["key"]:
                self.register_hotkeys()

        def save():
            for k, v in secs.items():
                try:
                    self.st[k] = max(1, min(120, int(float(v.get()))))
                except ValueError:
                    pass
            if toggle.get():
                pending["rec_stop_key"] = pending["rec_start_key"]
            for k, _ in self.BASE_KEYS:
                self.st[k] = pending[k]
                for c in self.st["clips"]:          # a base key wins over a clip hotkey
                    if pending[k] and c.get("hotkey") == pending[k]:
                        c["hotkey"] = None
            self.st["save_dir"] = folder.get()
            os.makedirs(self.st["save_dir"], exist_ok=True)
            self.st["auto_update_check"] = auto_upd.get()
            save_state(self.st)
            if self.buffer:
                self.buffer.keep = self.keep_seconds()
            self.update_keys_label()
            self.refresh_list()
            close()

        auto_upd = tk.BooleanVar(value=self.st.get("auto_update_check", True))
        ttk.Checkbutton(win, text="Check GitHub for updates when the app starts",
                        variable=auto_upd).grid(row=3, column=0, padx=12, pady=(4, 0), sticky="w")

        bottom = ttk.Frame(win, padding=(10, 6, 10, 10))
        bottom.grid(row=4, column=0, sticky="we")
        ttk.Button(bottom, text="Reset to defaults", command=reset).pack(side="left")
        ttk.Button(bottom, text="Cancel", command=close).pack(side="right")
        ttk.Button(bottom, text="Save", command=save).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        refresh_buttons()

    def quit(self):
        try:
            keyboard.unhook_all()
            self.audio_q.put(None)
            self.audio_q.join()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


UPDATE_DIR = os.path.join(DATA_DIR, "app")


def keyname(k):
    return k.upper() if k else "OFF"


def version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


GITHUB_REPO = "damif99/soundpad-recorder"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
MAX_UPDATE_BYTES = 5 * 1024 * 1024


def fetch_latest_release():
    """Ask GitHub for the newest release.
    Returns (version, sprupdate_download_url_or_None, release_page_url)."""
    import urllib.request
    req = urllib.request.Request(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
        headers={"User-Agent": "SoundpadRecorder-updater", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    ver = str(data.get("tag_name", "")).lstrip("vV")
    asset = next((a for a in data.get("assets", [])
                  if a.get("name", "").lower().endswith(".sprupdate")), None)
    return ver, (asset["browser_download_url"] if asset else None), data.get("html_url", RELEASES_PAGE)


def download_update(url):
    """Download a .sprupdate from GitHub into DATA_DIR and return its path."""
    import urllib.parse
    import urllib.request
    host = urllib.parse.urlparse(url).hostname or ""
    if not (host == "github.com" or host.endswith(".githubusercontent.com")):
        raise ValueError(f"Refusing to download an update from {host}")
    req = urllib.request.Request(url, headers={"User-Agent": "SoundpadRecorder-updater"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(MAX_UPDATE_BYTES + 1)
    if len(data) > MAX_UPDATE_BYTES:
        raise ValueError("Update file is unexpectedly large")
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "downloaded.sprupdate")
    with open(path, "wb") as f:
        f.write(data)
    return path


def install_update_file(path):
    """Validate a .sprupdate (zip: manifest.json + soundpad_recorder.py) and install it.
    Returns the installed version string. Raises on anything suspicious."""
    import zipfile
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if not {"manifest.json", "soundpad_recorder.py"} <= names:
            raise ValueError("Not a Soundpad Recorder update file.")
        man = json.loads(z.read("manifest.json"))
        if man.get("app") != "SoundpadRecorder":
            raise ValueError("Not a Soundpad Recorder update file.")
        code = z.read("soundpad_recorder.py")
    compile(code, "soundpad_recorder.py", "exec")          # must at least be valid Python
    os.makedirs(UPDATE_DIR, exist_ok=True)
    tmp = os.path.join(UPDATE_DIR, "soundpad_recorder.py.tmp")
    with open(tmp, "wb") as f:
        f.write(code)
    os.replace(tmp, os.path.join(UPDATE_DIR, "soundpad_recorder.py"))
    with open(os.path.join(UPDATE_DIR, "version.txt"), "w") as f:
        f.write(str(man["version"]))
    return str(man["version"])


_mutex = None


def already_running():
    global _mutex
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    h = k32.CreateMutexW(None, False, "Local\\SoundpadRecorderSingleInstance")
    if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle(ctypes.c_void_p(h))
        return True
    _mutex = h  # keep the handle for the life of the process
    return False


def main():
    # after "Install update" the old window may take a moment to close
    tries = 50 if "--restart" in sys.argv else 1
    for i in range(tries):
        if not already_running():
            break
        time.sleep(0.1)
    else:
        r = tk.Tk()
        r.withdraw()
        if os.environ.get("SPR_UPDATED"):
            messagebox.showinfo(APP_NAME, f"Update v{os.environ['SPR_UPDATED']} installed.\n\n"
                                "Close Soundpad Recorder and open it again to use it.")
        else:
            messagebox.showinfo(APP_NAME, "Soundpad Recorder is already running.")
        raise SystemExit
    App().run()


if __name__ == "__main__":
    main()
