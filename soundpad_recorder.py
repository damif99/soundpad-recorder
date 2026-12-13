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
VERSION = "1.7.2"        # bump this before running make_update.py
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

        try:  # own taskbar identity, so Windows shows our icon rather than Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SoundpadRecorder.App")
        except Exception:
            pass
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME}  v{VERSION}")
        apply_dark_theme(self.root)
        try:  # icon embedded in this file, so updates can change it too
            self._icons = [tk.PhotoImage(data=ICON_PNG_64), tk.PhotoImage(data=ICON_PNG_32)]
            self.root.iconphoto(True, *self._icons)
        except Exception:
            pass
        self.root.geometry("800x460")
        self.root.minsize(580, 300)
        self.build_ui()
        dark_titlebar(self.root)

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
        self.root.after(900, self.announce_updates)
        threading.Thread(target=cleanup_stale_temp_dirs, daemon=True).start()
        if self.st.get("auto_update_check", True) and getattr(sys, "frozen", False):
            self.root.after(3000, lambda: self.check_online(silent=True))

    def announce_updates(self):
        """After an update, show one 'What's new' popup per new version. Never on a fresh install."""
        last = self.st.get("last_seen_version")
        if last is None:
            # First run of a version that tracks this. A brand-new user (help not seen yet)
            # gets nothing; someone who already used an older version gets this version's notes.
            todo = [VERSION] if self.st.get("seen_help") and VERSION in CHANGELOG else []
        else:
            todo = versions_to_announce(last)
        if version_tuple(last or "0") != version_tuple(VERSION):
            self.st["last_seen_version"] = VERSION
            save_state(self.st)
        self.show_whats_new(todo)

    def show_whats_new(self, versions, i=0):
        if i >= len(versions):
            return
        v, total = versions[i], len(versions)
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title(f"What's new in v{v}" + (f"  ({i + 1} of {total})" if total > 1 else ""))
        win.resizable(False, False)
        win.transient(self.root)
        self.whats_new_win = win
        ttk.Label(win, text=f"Updated to v{v}" if total == 1 else f"New in v{v}",
                  font=("Segoe UI", 13, "bold")).pack(anchor="w", padx=18, pady=(14, 6))
        ttk.Label(win, text=CHANGELOG[v], justify="left", wraplength=700).pack(anchor="w", padx=18)
        row = ttk.Frame(win)
        row.pack(fill="x", padx=18, pady=(14, 14))
        last = i + 1 >= total

        def go(skip=False):
            win.destroy()
            if not skip:
                self.show_whats_new(versions, i + 1)
        btn = ttk.Button(row, text="OK" if last else f"Next ({i + 2} of {total}) →",
                         style="Accent.TButton", command=go)
        btn.pack(side="right")
        if not last:
            ttk.Button(row, text="Skip all", command=lambda: go(skip=True)).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", lambda: go(skip=True))
        win.bind("<Return>", lambda e: go())
        win.bind("<Escape>", lambda e: go(skip=True))
        win.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = self.root.winfo_rooty() + 80
        win.geometry(f"+{x}+{y}")
        dark_titlebar(win)
        win.deiconify()
        btn.focus_set()

    def script_version_notice(self):
        """Updates only apply to the .exe; the .py script always runs its own code."""
        if getattr(sys, "frozen", False):
            return False
        messagebox.showinfo(APP_NAME, "You're running the Python script version of the app, which can't "
                            "update itself - it always runs soundpad_recorder.py as it is.\n\n"
                            "Use \"Soundpad Recorder.exe\" instead (that's what gets updates), or "
                            f"update the script with git pull from github.com/{GITHUB_REPO}.")
        return True

    # ------------------------------------------------------- online updates
    def check_online(self, silent=False):
        if not silent and self.script_version_notice():
            return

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
            tk.Label(b, text=f"⬆  Update v{ver} is available", bg=C["banner_bg"], fg=C["banner_fg"],
                     font=("Segoe UI", 10, "bold")).pack(side="left", padx=(8, 12))
            self.install_btn = ttk.Button(b, text="Install now", style="Accent.TButton",
                                          command=lambda: self.install_online(ver, url))
            self.install_btn.pack(side="left")
        else:
            tk.Label(b, text=f"⬆  v{ver} is available - this one needs a full download", bg=C["banner_bg"], fg=C["banner_fg"],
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
        # Start a fully independent copy: without this the new process reuses this one's
        # temp folder, and Windows shows "Failed to remove temporary directory" on exit.
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        subprocess.Popen([sys.executable, "--restart"], close_fds=True, env=env)
        return True

    def more_menu(self, button):
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Check for updates online", command=lambda: self.check_online(silent=False))
        m.add_command(label="Install update from file...", command=self.install_update_dialog)
        m.add_separator()
        m.add_command(label="Create desktop shortcut", command=self.create_desktop_shortcut)
        m.add_command(label="Open project page", command=lambda: __import__("webbrowser").open(
            f"https://github.com/{GITHUB_REPO}"))
        m.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())

    def create_desktop_shortcut(self):
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(APP_NAME, "Desktop shortcuts are made from the .exe version of the app.")
            return
        exe = sys.executable
        low = exe.lower()
        if "\\temp\\" in low or "\\appdata\\local\\temp" in low or ".zip" in low:
            messagebox.showwarning(APP_NAME, "The app is running from inside the zip / a temporary folder.\n\n"
                                   "Unzip it first and move \"Soundpad Recorder.exe\" somewhere permanent "
                                   "(e.g. Documents), run it from there, then make the shortcut.")
            return
        lnk = os.path.join(desktop_dir(), f"{APP_NAME}.lnk")
        import subprocess
        env = dict(os.environ, SPR_LNK=lnk, SPR_TARGET=exe, SPR_DIR=os.path.dirname(exe))
        ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:SPR_LNK);"
              "$s.TargetPath=$env:SPR_TARGET;$s.WorkingDirectory=$env:SPR_DIR;"
              "$s.IconLocation=$env:SPR_TARGET+',0';$s.Description='Soundpad Recorder';$s.Save()")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                           capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode == 0 and os.path.exists(lnk):
            messagebox.showinfo(APP_NAME, f"Shortcut added to your desktop:\n{lnk}")
        else:
            messagebox.showerror(APP_NAME, "Couldn't create the shortcut.\n\n"
                                 "Do it by hand: right-click \"Soundpad Recorder.exe\" → Show more options → "
                                 f"Send to → Desktop (create shortcut).\n\n{r.stderr.strip()[:300]}")

    def install_update_dialog(self):
        if self.script_version_notice():
            return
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
            "Right-click a clip to play it, change its hotkey or delete it. "
            "Shift/Ctrl+click (or Ctrl+A) to select several and delete them at once.\n\n"
            "Want a desktop shortcut? More ▾ → Create desktop shortcut.\n\n"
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
        self.status_lbl = tk.Label(top, textvariable=self.status, font=("Segoe UI", 13, "bold"),
                                   bg=C["bg"], fg=C["fg"])
        self.status_lbl.pack(side="left")
        ttk.Label(top, textvariable=self.sp_status, foreground=C["muted"]).pack(side="right")

        self.banner = tk.Frame(self.root, bg=C["banner_bg"], pady=4)   # shown when an update exists
        mid = ttk.Frame(self.root, padding=(8, 0))
        mid.pack(fill="x")
        self.mid = mid
        self.listen_lbl = tk.Label(mid, textvariable=self.listen, fg=C["green"], bg=C["bg"])
        self.listen_lbl.pack(side="left")

        keys = ttk.Frame(self.root, padding=(8, 6, 8, 0))
        keys.pack(fill="x")
        self.keys_lbl = ttk.Label(keys, foreground=C["muted"])
        self.keys_lbl.pack(side="left")
        ttk.Button(keys, text="Help", command=self.show_help).pack(side="right")
        more = ttk.Button(keys, text="More ▾")
        more.config(command=lambda: self.more_menu(more))
        more.pack(side="right", padx=4)
        ttk.Button(keys, text="Settings", command=self.change_keys).pack(side="right", padx=4)
        self.update_keys_label()

        cols = ("fav", "title", "hotkey")
        list_fr = ttk.Frame(self.root)
        list_fr.pack(fill="both", expand=True, padx=8, pady=8)
        self.tree = ttk.Treeview(list_fr, columns=cols, show="headings", height=10, selectmode="extended")
        for col in cols:
            self.tree.heading(col, command=lambda c=col: self.sort_by(c))
        self.tree.column("fav", width=44, minwidth=44, stretch=False, anchor="center")
        self.tree.column("title", width=380)
        self.tree.column("hotkey", width=140, anchor="center")
        self.tree.tag_configure("fav", foreground=C["banner_fg"])
        self.update_headings()

        def star_click(e):   # clicking the ★ cell toggles favorite without changing the selection
            if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
                row = self.tree.identify_row(e.y)
                if row:
                    self.toggle_favorite([int(row)])
                    return "break"
        self.tree.bind("<Button-1>", star_click)
        sb = ttk.Scrollbar(list_fr, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Delete>", lambda e: self.delete_selected())
        self.tree.bind("<Control-a>", lambda e: (self.tree.selection_set(self.tree.get_children()), "break")[1])
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_selection_ui())

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Play", command=self.play_selected)
        self.menu.add_command(label="✂ Edit clip...", command=self.edit_selected)
        self.menu.add_command(label="Set hotkey...", command=self.rebind_selected)
        self.menu.add_command(label="Clear hotkey", command=self.clear_selected)
        self.menu.add_command(label="Show in folder", command=self.reveal_selected)
        self.menu.add_command(label="★ Favorite", command=lambda: self.toggle_favorite(self.selected_all()))
        self.menu.add_separator()
        self.menu.add_command(label="Delete", command=self.delete_selected)

        def popup(e):
            row = self.tree.identify_row(e.y)
            if not row:
                return
            if row not in self.tree.selection():   # right-click outside the selection -> select just it
                self.tree.selection_set(row)
            self.tree.focus(row)
            self.update_selection_ui()
            self.menu.tk_popup(e.x_root, e.y_root)
        self.tree.bind("<Button-3>", popup)

        btns = ttk.Frame(self.root, padding=(8, 0, 8, 8))
        btns.pack(fill="x")
        self.play_btn = ttk.Button(btns, text="Play", command=self.play_selected)
        self.play_btn.pack(side="left")
        self.hk_btn = ttk.Button(btns, text="Set hotkey...", command=self.rebind_selected)
        self.hk_btn.pack(side="left", padx=4)
        ttk.Button(btns, text="Clear hotkey", command=self.clear_selected).pack(side="left")
        self.del_btn = ttk.Button(btns, text="Delete", command=self.delete_selected)
        self.del_btn.pack(side="left", padx=4)
        self.sel_lbl = ttk.Label(btns, foreground=C["muted"],
                                 text="Tip: Shift/Ctrl+click to select several, then Delete")
        self.sel_lbl.pack(side="left", padx=8)
        ttk.Button(btns, text="Open folder",
                   command=lambda: os.startfile(self.st["save_dir"])).pack(side="right")

    def on_double_click(self, e):
        """Only a double-click on a clip's name or hotkey plays it (not headers, empty space or ★)."""
        row = self.tree.identify_row(e.y)
        if self.tree.identify_region(e.x, e.y) == "cell" and row and self.tree.identify_column(e.x) != "#1":
            self.tree.selection_set(row)
            self.play_selected()
        return "break"

    def update_selection_ui(self):
        n = len(self.tree.selection())
        single = "normal" if n <= 1 else "disabled"
        self.play_btn.config(state=single)
        self.hk_btn.config(state=single)
        sel = [self.st["clips"][i] for i in self.selected_all()]
        favs = sum(1 for c in sel if c.get("fav"))
        deletable = n - favs
        self.del_btn.config(text=f"Delete {deletable}" if n > 1 else "Delete",
                            state="normal" if deletable or not n else "disabled")
        # menu positions: 0 Play, 1 Edit, 2 Set hotkey, 3 Clear hotkey, 4 Show in folder, 5 Favorite,
        #                 6 ---, 7 Delete
        self.menu.entryconfig(0, state=single)
        self.menu.entryconfig(1, state=single)
        self.menu.entryconfig(2, state=single)
        self.menu.entryconfig(3, label=f"Clear {n} hotkeys" if n > 1 else "Clear hotkey")
        all_fav = n and favs == n
        self.menu.entryconfig(5, label=("☆ Unfavorite" if all_fav else "★ Favorite")
                              + (f" {n} clips" if n > 1 else ""))
        if deletable:
            self.menu.entryconfig(7, state="normal",
                                  label=f"Delete {deletable} clips" if deletable > 1 else "Delete")
        else:
            self.menu.entryconfig(7, state="disabled", label="Delete (favorites are protected)")
        if n > 1:
            txt = f"{n} selected" + (f" - {favs} favorite{'s' if favs > 1 else ''} won't be deleted" if favs else "")
        elif favs:
            txt = "★ Favorite - unfavorite it to delete"
        else:
            txt = "Tip: Shift/Ctrl+click to select several · click ☆ to favorite · click headers to sort"
        self.sel_lbl.config(text=txt)

    # --------------------------------------------------------- favorites
    def toggle_favorite(self, idx):
        if not idx:
            return
        clips = [self.st["clips"][i] for i in idx]
        make_fav = not all(c.get("fav") for c in clips)   # mixed/none -> favorite all; all fav -> unfavorite
        for c in clips:
            c["fav"] = make_fav
        save_state(self.st)
        self.refresh_list(keep_selection=True)
        self.update_selection_ui()

    # ------------------------------------------------------------ sorting
    SORT_LABELS = {"fav": "★", "title": "Recorded clip", "hotkey": "Hotkey"}

    def sort_by(self, col):
        if self.st.get("sort_col") == col:
            self.st["sort_desc"] = not self.st.get("sort_desc", False)
        else:
            self.st["sort_col"] = col
            self.st["sort_desc"] = False
        save_state(self.st)
        self.update_headings()
        self.refresh_list(keep_selection=True)

    def update_headings(self):
        col, desc = self.st.get("sort_col"), self.st.get("sort_desc", False)
        for c, label in self.SORT_LABELS.items():
            arrow = (" ▼" if desc else " ▲") if c == col else ""
            self.tree.heading(c, text=label + arrow)

    def sort_key(self, col):
        pool = {k: n for n, k in enumerate(self.st["hotkey_pool"])}
        if col == "title":
            return lambda c: c["title"].lower()
        if col == "hotkey":
            # in the order hotkeys are handed out (Ctrl+Alt+1, 2, ... 0, Q, W ...), custom keys after
            return lambda c: (pool.get(c.get("hotkey"), len(pool)), c.get("hotkey") or "")
        if col == "fav":   # ▲ = favorites first, ▼ = favorites last (names A-Z within each)
            return lambda c: not c.get("fav")
        return None

    def update_keys_label(self):
        s = self.st
        rec = (f"Record start/stop: {keyname(s['rec_start_key'])}" if s["rec_start_key"] and s["rec_start_key"] == s["rec_stop_key"]
               else f"Record: {keyname(s['rec_start_key'])} / Stop: {keyname(s['rec_stop_key'])}")
        self.keys_lbl.config(text=f"Last {s['clip_a_seconds']}s: {keyname(s['clip_a_key'])}   "
                                  f"Last {s['clip_b_seconds']}s: {keyname(s['clip_b_key'])}   "
                                  f"{rec}   Stop playback: {keyname(s['stop_all_key'])}")
        self.status.set("Ready")

    def refresh_list(self, keep_selection=False):
        """Rebuild the list. Row ids are indexes into st["clips"], whatever the sort order."""
        keep = self.tree.selection() if keep_selection else ()
        top = self.tree.yview()[0] if keep_selection else None
        self.tree.delete(*self.tree.get_children())
        order = list(range(len(self.st["clips"])))
        key = self.sort_key(self.st.get("sort_col"))
        if key:
            no_hotkey_last = self.st.get("sort_col") == "hotkey"
            if self.st.get("sort_col") == "fav":    # stable sort: A-Z first, then group by favorite
                order.sort(key=lambda i: self.st["clips"][i]["title"].lower())
            order.sort(key=lambda i: key(self.st["clips"][i]), reverse=self.st.get("sort_desc", False))
            if no_hotkey_last:   # clips without a hotkey always at the bottom
                order.sort(key=lambda i: not self.st["clips"][i].get("hotkey"))
        for i in order:
            c = self.st["clips"][i]
            self.tree.insert("", "end", iid=str(i), tags=("fav",) if c.get("fav") else (),
                             values=("★" if c.get("fav") else "☆", c["title"], c.get("hotkey") or "-"))
        if keep:
            still = [k for k in keep if self.tree.exists(k)]
            if still:
                self.tree.selection_set(still)
            self.tree.yview_moveto(top)
        elif self.st["clips"]:
            self.tree.see(str(len(self.st["clips"]) - 1))   # newest clip

    def selected(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def selected_all(self):
        return sorted(int(i) for i in self.tree.selection())

    def set_status(self, text, color="black"):
        self.ui_q.put(("status", text, color))

    def pump(self):
        try:
            while True:
                msg = self.ui_q.get_nowait()
                kind = msg[0]
                if kind == "status":
                    self.status.set(msg[1])
                    self.status_lbl.config(fg=STATUS_COLORS.get(msg[2], msg[2]))
                elif kind == "listen":
                    self.listen.set(msg[1])
                    self.listen_lbl.config(fg=STATUS_COLORS.get(msg[2], msg[2]))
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
            self.status_lbl.config(fg=C["red"])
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
        self.register_new_clip(path, title, len(audio) / buf.rate)

    def register_new_clip(self, path, title, secs):
        """Add a saved .wav to the list + Soundpad and give it the next free hotkey.
        Safe to call from any thread."""
        hotkey = self.next_free_hotkey()
        self.st["clips"].append({"path": path, "title": title, "hotkey": hotkey})
        save_state(self.st)
        self.ui_q.put(("hotkeys",))
        self.ui_q.put(("refresh",))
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
        win.withdraw()
        win.title("Set hotkey")
        win.geometry("300x90")
        tk.Label(win, text="Press the new key combo now...\n(Esc to cancel)", font=("Segoe UI", 11)).pack(expand=True)
        dark_titlebar(win)
        win.deiconify()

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
        idx = self.selected_all()
        if not idx:
            return
        for i in idx:
            self.st["clips"][i]["hotkey"] = None
        save_state(self.st)
        self.register_hotkeys()
        self.refresh_list()

    def edit_selected(self):
        i = self.selected()
        if i is None:
            return
        path = self.st["clips"][i]["path"]
        if not os.path.exists(path):
            messagebox.showerror("Edit clip", f"The file for this clip is missing:\n{path}")
            return
        try:
            ClipEditor(self, i)
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't open this clip:\n{e}")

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
        chosen = [self.st["clips"][i] for i in self.selected_all()]
        if not chosen:
            return
        protected = [c for c in chosen if c.get("fav")]
        clips = [c for c in chosen if not c.get("fav")]
        if not clips:
            one = len(protected) == 1
            messagebox.showinfo("Delete", ("This clip is a favorite (★), so it can't be deleted.\n\n"
                                           "Unfavorite it first: click its ★ or right-click → Unfavorite."
                                           if one else
                                           "These clips are all favorites (★), so they can't be deleted.\n\n"
                                           "Unfavorite them first: click their ★ or right-click → Unfavorite."))
            return
        if protected:
            note = (f"\n\n({len(protected)} favorite{'s' if len(protected) > 1 else ''} in your selection "
                    "will be kept.)")
        else:
            note = ""
        if len(clips) == 1:
            question = f"Delete \"{clips[0]['title']}\"?"
        else:
            names = "\n".join(f"  • {c['title']}" for c in clips[:8])
            more = f"\n  ...and {len(clips) - 8} more" if len(clips) > 8 else ""
            question = f"Delete these {len(clips)} clips?\n\n{names}{more}"
        if not messagebox.askyesno("Delete", question + "\n\nThey'll be removed from Soundpad "
                                   "and the .wav files deleted." + note):
            return
        # drop from our list right away; Soundpad + file cleanup in background
        for c in clips:
            self.st["clips"].remove(c)
        save_state(self.st)
        self.register_hotkeys()
        self.refresh_list()
        self.update_selection_ui()

        def work():
            sp_left, file_errs = [], []
            for c in clips:
                try:
                    if not self.sp.remove(c["path"]):
                        sp_left.append(c["title"])
                except Exception:
                    sp_left.append(c["title"])
                try:
                    if os.path.exists(c["path"]):
                        os.remove(c["path"])
                except Exception:
                    file_errs.append(c["title"])
                try:                          # trim backup, if the clip was edited
                    if os.path.exists(original_backup_path(c["path"])):
                        os.remove(original_backup_path(c["path"]))
                except Exception:
                    pass
            what = clips[0]["title"] if len(clips) == 1 else f"{len(clips)} clips"
            if file_errs:
                self.set_status(f"Deleted {what}, but {len(file_errs)} file(s) couldn't be removed", "orange")
            elif sp_left:
                self.set_status(f"Deleted {what} - remove {len(sp_left)} from Soundpad by hand", "orange")
            else:
                self.set_status(f"Deleted {what}", "black")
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
        win.withdraw()                 # build hidden, then show with a dark title bar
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
        dark_titlebar(win)
        win.deiconify()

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


# Shown once after updating, one popup per version the user skipped (oldest first).
CHANGELOG = {
    "1.4": "• The app now checks GitHub for updates by itself\n"
           "• A yellow bar appears when a new version is out - click Install now",
    "1.5": "• Dark mode\n"
           "• New app logo\n"
           "• Shift/Ctrl+click to select several clips and delete them at once\n"
           "• More → Create desktop shortcut",
    "1.6": "• Sort the list: click the ★, Recorded clip or Hotkey header (click again to flip ▲/▼)\n"
           "• Favorites: click a clip's ☆ to make it ★\n"
           "• Favorites are protected - they can't be deleted until you unfavorite them",
    "1.7": "• Clip editor: right-click a clip → ✂ Edit clip...\n"
           "   - drag the red handles to trim, click/drag the waveform to scrub\n"
           "   - Space plays/stops, [ and ] set start/end at the cursor\n"
           "   - Save trim (original is backed up - Restore original undoes it)\n"
           "   - or Save as new clip to keep the original\n"
           "• Double-clicking only plays when you double-click an actual clip",
    "1.7.1": "• Fixed the \"Failed to remove temporary directory\" warning after updates\n"
             "• The app now cleans up its own leftover temp files",
    "1.7.2": "• After an update, the app shows what's new (these popups!)\n"
             "   - one per version if you skipped a few",
}


def versions_to_announce(last_seen, current=None):
    """Changelog versions newer than last_seen, up to the running version, oldest first."""
    cur = version_tuple(current or VERSION)
    lo = version_tuple(last_seen)
    return sorted((v for v in CHANGELOG if lo < version_tuple(v) <= cur), key=version_tuple)


def version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


# ---------------------------------------------------------------- dark theme
C = {
    "bg": "#17181b",        # window
    "panel": "#222327",     # list, inputs, buttons
    "panel_hi": "#2e3036",  # hover / headings
    "border": "#34363d",
    "fg": "#e9e9ec",
    "muted": "#9a9da6",
    "accent": "#e5383b",    # logo red
    "accent_hi": "#f25255",
    "sel": "#5a1f22",       # selected rows
    "green": "#4ade80",
    "orange": "#fbbf24",
    "red": "#f87171",
    "banner_bg": "#3a2f12",
    "banner_fg": "#fcd34d",
}
STATUS_COLORS = {"black": C["fg"], "green": C["green"], "orange": C["orange"], "red": C["red"]}


def apply_dark_theme(root):
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=C["bg"], foreground=C["fg"], fieldbackground=C["panel"],
                bordercolor=C["border"], lightcolor=C["panel"], darkcolor=C["panel"],
                troughcolor=C["panel"], selectbackground=C["sel"], selectforeground=C["fg"],
                insertcolor=C["fg"], font=("Segoe UI", 9))
    s.configure("TButton", background=C["panel"], padding=(10, 4), focuscolor=C["panel"])
    s.map("TButton", background=[("disabled", C["bg"]), ("pressed", C["border"]), ("active", C["panel_hi"])],
          foreground=[("disabled", C["muted"])])
    s.configure("Accent.TButton", background=C["accent"], foreground="#ffffff")
    s.map("Accent.TButton", background=[("disabled", C["panel"]), ("active", C["accent_hi"])])
    s.configure("Treeview", background=C["panel"], fieldbackground=C["panel"], foreground=C["fg"],
                rowheight=24, borderwidth=0)
    s.map("Treeview", background=[("selected", C["sel"])], foreground=[("selected", "#ffffff")])
    s.configure("Treeview.Heading", background=C["panel_hi"], foreground=C["muted"], relief="flat",
                font=("Segoe UI", 9, "bold"))
    s.map("Treeview.Heading", background=[("active", C["border"])])
    s.configure("TLabelframe", background=C["bg"], bordercolor=C["border"])
    s.configure("TLabelframe.Label", background=C["bg"], foreground=C["muted"])
    s.configure("TCheckbutton", background=C["bg"], indicatorbackground=C["panel"],
                indicatorforeground=C["accent"])
    s.map("TCheckbutton", background=[("active", C["bg"])])
    s.configure("TSpinbox", fieldbackground=C["panel"], arrowcolor=C["fg"], background=C["panel"])
    s.configure("Vertical.TScrollbar", background=C["panel"], arrowcolor=C["muted"])
    root.configure(bg=C["bg"])
    # plain tk widgets (Labels, Menus, Toplevels) created after this
    root.option_add("*Background", C["bg"])
    root.option_add("*Foreground", C["fg"])
    root.option_add("*Menu.background", C["panel"])
    root.option_add("*Menu.foreground", C["fg"])
    root.option_add("*Menu.activeBackground", C["accent"])
    root.option_add("*Menu.activeForeground", "#ffffff")
    root.option_add("*Menu.relief", "flat")


def dark_titlebar(win):
    """Ask Windows 10/11 for a dark title bar on this window (silently ignored elsewhere)."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new id, then pre-20H1 id)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), ctypes.sizeof(on)) == 0:
                break
    except Exception:
        pass


def desktop_dir():
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and buf.value:
        return buf.value                      # CSIDL_DESKTOPDIRECTORY (handles OneDrive)
    return os.path.join(os.path.expanduser("~"), "Desktop")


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



# ------------------------------------------------------------------ clip editor
ORIG_DIR = os.path.join(DATA_DIR, "originals")


def original_backup_path(path):
    """Where the untrimmed original of a clip is kept (so a trim can be undone)."""
    import hashlib
    h = hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()[:10]
    return os.path.join(ORIG_DIR, f"{os.path.splitext(os.path.basename(path))[0]} [{h}].wav")


def read_wav16(path):
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("Only 16-bit WAV clips can be edited.")
        ch, rate, n = w.getnchannels(), w.getframerate(), w.getnframes()
        audio = np.frombuffer(w.readframes(n), dtype=np.int16).reshape(-1, ch)
    return audio, rate


def write_wav16(path, audio, rate):
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(audio.shape[1])
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.ascontiguousarray(audio, dtype=np.int16).tobytes())
    try:
        os.replace(tmp, path)
    except PermissionError:
        os.remove(tmp)
        raise PermissionError("The file is in use (is Soundpad playing it?). "
                              "Stop playback with your stop key and try again.")


def cleanup_stale_temp_dirs():
    """Remove leftover _MEI* folders from earlier runs of *this* app (each is ~40 MB).
    Only touches folders that contain our audio library + icon, aren't the current run's,
    and are over a minute old. Folders still in use simply fail to delete and are skipped."""
    if not getattr(sys, "frozen", False):
        return 0
    import glob
    import shutil
    import tempfile
    me = os.path.normcase(os.path.abspath(getattr(sys, "_MEIPASS", "")))
    removed = 0
    for d in glob.glob(os.path.join(tempfile.gettempdir(), "_MEI*")):
        try:
            if os.path.normcase(os.path.abspath(d)) == me or not os.path.isdir(d):
                continue
            ours = os.path.exists(os.path.join(d, "icon.ico")) and glob.glob(os.path.join(d, "_portaudiowpatch*"))
            if not ours or time.time() - os.path.getmtime(d) < 60:
                continue
            shutil.rmtree(d, ignore_errors=True)
            removed += not os.path.exists(d)
        except Exception:
            pass
    return removed


def fmt_time(sec):
    sec = max(0.0, sec)
    return f"{int(sec // 60)}:{sec % 60:05.2f}"


class EditorPlayer:
    """Plays part of a clip to the default speakers on its own thread (never through Soundpad).
    Keeps one output stream open so scrubbing can fire short snippets quickly."""

    CHUNK = 512

    def __init__(self, audio, rate):
        self.audio, self.rate = audio, rate
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.req = None
        self.pos = None          # frame being played, None when idle
        self.playing = False
        self.alive = True
        self.error = None
        threading.Thread(target=self._run, daemon=True).start()

    def play(self, start, end):
        with self.lock:
            self.req = (int(start), int(end))
        self.wake.set()

    def stop(self):
        with self.lock:
            self.req = ("stop",)
        self.wake.set()

    def close(self):
        self.alive = False
        self.stop()

    def set_audio(self, audio):
        self.stop()
        self.audio = audio

    def _run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        pa = pyaudio.PyAudio()
        stream = None
        try:
            dev = pa.get_default_output_device_info()
            out_ch = max(1, min(2, int(dev.get("maxOutputChannels") or 2)))
            stream = pa.open(format=pyaudio.paInt16, channels=out_ch, rate=self.rate, output=True,
                             frames_per_buffer=self.CHUNK)
            i = end = 0
            while self.alive:
                with self.lock:
                    req, self.req = self.req, None
                if req:
                    if req[0] == "stop":
                        self.playing, self.pos = False, None
                    else:
                        i, end = req
                        self.playing = True
                if self.playing and i < end:
                    j = min(end, i + self.CHUNK)
                    block = self.audio[i:j]
                    if block.shape[1] != out_ch:     # mono <-> stereo
                        mono = block.mean(axis=1, keepdims=True)
                        block = np.repeat(mono, out_ch, axis=1)
                    stream.write(np.ascontiguousarray(block, dtype=np.int16).tobytes())
                    i = j
                    self.pos = i
                    if i >= end:
                        self.playing, self.pos = False, None
                else:
                    self.wake.wait(0.05)
                    self.wake.clear()
        except Exception as e:
            self.error = str(e)
        finally:
            try:
                if stream:
                    stream.stop_stream()
                    stream.close()
            finally:
                pa.terminate()


class ClipEditor:
    W, H = 760, 170
    GRAB = 8                      # px tolerance for grabbing a trim handle

    def __init__(self, app, idx):
        self.app = app
        self.clip = app.st["clips"][idx]
        self.path = self.clip["path"]
        self.audio, self.rate = read_wav16(self.path)
        self.player = EditorPlayer(self.audio, self.rate)
        self.drag = None
        self.was_playing = False
        self.last_snip = 0.0
        self.reset_marks()

        self.win = win = tk.Toplevel(app.root)
        win.withdraw()
        win.title(f"Edit clip - {self.clip['title']}")
        win.resizable(False, False)
        win.transient(app.root)

        ttk.Label(win, text=self.clip["title"], font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=12, pady=(10, 2))
        ttk.Label(win, foreground=C["muted"],
                  text="Drag the red handles to trim  ·  click / drag the waveform to scrub  ·  "
                       "Space = play / stop  ·  [ and ] = set start / end at the cursor").pack(anchor="w", padx=12)

        self.cv = tk.Canvas(win, width=self.W, height=self.H, bg=C["panel"], highlightthickness=1,
                            highlightbackground=C["border"], cursor="hand2")
        self.cv.pack(padx=12, pady=8)
        self.compute_peaks()

        self.times = ttk.Label(win, font=("Consolas", 10))
        self.times.pack(anchor="w", padx=12)

        row1 = ttk.Frame(win)
        row1.pack(fill="x", padx=12, pady=(8, 4))
        for text, cmd in [("▶ Play trimmed", self.play_selection), ("▶ From cursor", self.play_from_cursor),
                          ("■ Stop", self.stop), ("[ Start at cursor", self.start_at_cursor),
                          ("] End at cursor", self.end_at_cursor), ("Reset", self.reset_trim)]:
            ttk.Button(row1, text=text, command=cmd, takefocus=0).pack(side="left", padx=(0, 4))

        row2 = ttk.Frame(win)
        row2.pack(fill="x", padx=12, pady=(4, 12))
        self.restore_btn = ttk.Button(row2, text="↺ Restore original", command=self.restore, takefocus=0)
        self.restore_btn.pack(side="left")
        ttk.Button(row2, text="Close", command=self.close, takefocus=0).pack(side="right")
        ttk.Button(row2, text="Save as new clip", command=self.save_as_new, takefocus=0).pack(side="right", padx=4)
        ttk.Button(row2, text="Save trim", style="Accent.TButton", command=self.save_trim,
                   takefocus=0).pack(side="right")

        self.cv.bind("<Button-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_drag)
        self.cv.bind("<ButtonRelease-1>", self.on_release)
        self.cv.bind("<Motion>", self.on_hover)
        for w in (win, self.cv):
            w.bind("<space>", lambda e: (self.toggle_play(), "break")[1])
            w.bind("<bracketleft>", lambda e: self.start_at_cursor())
            w.bind("<bracketright>", lambda e: self.end_at_cursor())
            w.bind("<Escape>", lambda e: self.close())
        win.protocol("WM_DELETE_WINDOW", self.close)

        self.update_restore_btn()
        self.redraw()
        dark_titlebar(win)
        win.deiconify()
        self.cv.focus_set()
        self.tick()

    # ------------------------------------------------------------ model
    @property
    def n(self):
        return len(self.audio)

    def reset_marks(self):
        self.start, self.end, self.cursor = 0, len(self.audio), 0

    def compute_peaks(self):
        mono = self.audio.astype(np.float32).mean(axis=1) if self.audio.shape[1] > 1 else self.audio[:, 0].astype(np.float32)
        if len(mono) == 0:
            mono = np.zeros(1, dtype=np.float32)
        parts = np.array_split(mono, self.W)
        self.peaks = [(float(p.min()) if len(p) else 0.0, float(p.max()) if len(p) else 0.0) for p in parts]
        top = max(1.0, max(max(abs(a), abs(b)) for a, b in self.peaks))
        self.scale = (self.H / 2 - 6) / top

    def x_of(self, frame):
        return frame / max(1, self.n) * self.W

    def frame_of(self, x):
        return int(max(0, min(self.W, x)) / self.W * self.n)

    # ------------------------------------------------------------- drawing
    def redraw(self):
        cv, mid = self.cv, self.H / 2
        cv.delete("all")
        xs, xe = self.x_of(self.start), self.x_of(self.end)
        cv.create_rectangle(0, 0, xs, self.H, fill="#121316", width=0)          # cut regions darker
        cv.create_rectangle(xe, 0, self.W, self.H, fill="#121316", width=0)
        cv.create_line(0, mid, self.W, mid, fill=C["border"])
        for x, (lo, hi) in enumerate(self.peaks):
            inside = xs <= x <= xe
            cv.create_line(x, mid - hi * self.scale, x, mid - lo * self.scale + 1,
                           fill=C["accent"] if inside else "#4a4c54")
        for x in (xs, xe):                                                       # trim handles
            cv.create_line(x, 0, x, self.H, fill=C["accent_hi"], width=2)
            cv.create_rectangle(x - 6, 0, x + 6, 12, fill=C["accent_hi"], width=0)
        self.head = cv.create_line(0, 0, 0, self.H, fill="#ffffff", width=2)
        self.move_head()
        self.update_times()

    def move_head(self):
        f = self.player.pos if self.player.pos is not None else self.cursor
        x = self.x_of(f)
        self.cv.coords(self.head, x, 0, x, self.H)

    def update_times(self):
        r = self.rate
        self.times.config(text=f"Start {fmt_time(self.start / r)}   End {fmt_time(self.end / r)}   "
                               f"Length {fmt_time((self.end - self.start) / r)}   "
                               f"Cursor {fmt_time(self.cursor / r)}   (full clip {fmt_time(self.n / r)})")

    def tick(self):
        if not self.win.winfo_exists():
            return
        self.move_head()
        if self.player.error:
            err, self.player.error = self.player.error, None
            messagebox.showerror("Edit clip", f"Couldn't play audio:\n{err}", parent=self.win)
        self.win.after(30, self.tick)

    # -------------------------------------------------------------- mouse
    def on_hover(self, e):
        near = min(abs(e.x - self.x_of(self.start)), abs(e.x - self.x_of(self.end))) <= self.GRAB
        self.cv.config(cursor="sb_h_double_arrow" if near else "hand2")

    def on_press(self, e):
        self.cv.focus_set()
        xs, xe = self.x_of(self.start), self.x_of(self.end)
        if abs(e.x - xs) <= self.GRAB and abs(e.x - xs) <= abs(e.x - xe):
            self.drag = "start"
        elif abs(e.x - xe) <= self.GRAB:
            self.drag = "end"
        else:
            self.drag = "cursor"
            self.was_playing = self.player.playing
            self.cursor = self.frame_of(e.x)
            self.snippet()
        self.on_drag(e)

    def on_drag(self, e):
        f = self.frame_of(e.x)
        min_len = int(self.rate * 0.05)
        if self.drag == "start":
            self.start = min(f, self.end - min_len)
            self.cursor = self.start
        elif self.drag == "end":
            self.end = max(f, self.start + min_len)
            self.cursor = max(self.start, self.end - int(self.rate * 0.5))
        elif self.drag == "cursor":
            self.cursor = f
            self.snippet()
        self.redraw()

    def on_release(self, e):
        if self.drag == "cursor":
            if self.was_playing:
                self.player.play(self.cursor, self.end if self.cursor < self.end else self.n)
            else:
                self.player.stop()
        self.drag = None

    def snippet(self):
        """Scrub preview: a short burst of audio at the cursor."""
        now = time.monotonic()
        if now - self.last_snip > 0.05:
            self.last_snip = now
            self.player.play(self.cursor, min(self.n, self.cursor + int(self.rate * 0.09)))

    # ------------------------------------------------------------ buttons
    def play_selection(self):
        self.cursor = self.start
        self.player.play(self.start, self.end)

    def play_from_cursor(self):
        self.player.play(self.cursor, self.end if self.cursor < self.end else self.n)

    def stop(self):
        self.player.stop()

    def toggle_play(self):
        if self.player.playing:
            self.stop()
        else:
            self.play_from_cursor()

    def start_at_cursor(self):
        if self.cursor < self.end - int(self.rate * 0.05):
            self.start = self.cursor
            self.redraw()

    def end_at_cursor(self):
        if self.cursor > self.start + int(self.rate * 0.05):
            self.end = self.cursor
            self.redraw()

    def reset_trim(self):
        self.start, self.end = 0, self.n
        self.redraw()

    def update_restore_btn(self):
        self.restore_btn.config(state="normal" if os.path.exists(original_backup_path(self.path)) else "disabled")

    def reload(self, audio):
        self.audio = audio
        self.player.set_audio(audio)
        self.reset_marks()
        self.compute_peaks()
        self.update_restore_btn()
        self.redraw()

    def save_trim(self):
        if self.start == 0 and self.end == self.n:
            messagebox.showinfo("Edit clip", "Nothing to trim yet - drag the red handles first.", parent=self.win)
            return
        self.player.stop()
        trimmed = self.audio[self.start:self.end].copy()
        try:
            backup = original_backup_path(self.path)
            if not os.path.exists(backup):           # keep the very first original only
                os.makedirs(ORIG_DIR, exist_ok=True)
                import shutil
                shutil.copy2(self.path, backup)
            write_wav16(self.path, trimmed, self.rate)
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't save:\n{e}", parent=self.win)
            return
        self.reload(trimmed)
        self.app.set_status(f"Trimmed {self.clip['title']} to {fmt_time(len(trimmed) / self.rate)}", "green")

    def save_as_new(self):
        self.player.stop()
        part = self.audio[self.start:self.end].copy()
        base = f"{self.clip['title']} (edit)"
        title, n = base, 2
        while os.path.exists(os.path.join(self.app.st["save_dir"], title + ".wav")):
            title, n = f"{base} {n}", n + 1
        path = os.path.join(self.app.st["save_dir"], title + ".wav")
        try:
            write_wav16(path, part, self.rate)
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't save:\n{e}", parent=self.win)
            return
        self.app.register_new_clip(path, title, len(part) / self.rate)
        self.close()

    def restore(self):
        backup = original_backup_path(self.path)
        if not os.path.exists(backup):
            return
        if not messagebox.askyesno("Edit clip", "Put back the original, untrimmed clip?", parent=self.win):
            return
        self.player.stop()
        try:
            audio, _ = read_wav16(backup)
            write_wav16(self.path, audio, self.rate)
            os.remove(backup)
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't restore:\n{e}", parent=self.win)
            return
        self.reload(audio)
        self.app.set_status(f"Restored original {self.clip['title']}", "green")

    def close(self):
        self.player.close()
        if self.win.winfo_exists():
            self.win.destroy()


# ---- embedded app icon (generated from logo; used for window + taskbar) ----
ICON_PNG_32 = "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"
ICON_PNG_64 = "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"


if __name__ == "__main__":
    main()
