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
import re
import shutil
import subprocess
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
VERSION = "1.16"        # bump this before running make_update.py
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
    "stop_all_key": "f8",            # stops whatever is playing
    "save_dir": os.path.join(documents_dir(), "Soundpad Recordings"),
    "seen_help": False,
    "auto_update_check": True,       # look for a newer GitHub release at startup
    "trim_silence": True,
    "auto_normalize": False,         # level every new clip to about -1 dB peak
    "rec_source": "all",             # "all" | "only" (one app) | "except" (all but one app)
    "rec_app": "",                   # e.g. "Discord.exe"
    "close_to_tray": True,           # X hides to the tray; hotkeys keep working
    "notify_popup": True,            # small "Clip saved - hotkey ..." box in the corner
    "notify_sound": True,            # short chime when a clip is saved
    "play_on_mic": True,             # send to Soundpad's mic output (others hear it)
    "play_on_speakers": True,        # also hear it yourself
    "player": "auto",                # "auto" (built-in when a virtual mic exists) | "builtin" | "soundpad"
    "vmic_everywhere": False,        # the virtual mic is Windows' default mic (every app hears sounds)
    "vmic_asked": False,             # asked once whether to do that
    "vmic_prev_default": "",         # the default mic before that (put back when switched off)
    "vmic_prev_roles": {},           # {"0"/"1"/"2": device id} - each Windows mic role before the switch
    "real_mic": "",                  # your real mic, passed through into a virtual cable
    "vol_me": 100,                   # % - sounds in your headphones
    "listen_device": "",             # where YOU hear sounds ("" = whatever Windows' speaker is)
    "vol_mic": 100,                  # % - sounds others hear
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


# ------------------------------------------------------------------------ audio library
# PortAudio's start-up / shut-down isn't thread-safe and several threads use it (recorder,
# built-in player, clip editor): starting two at once crashes the whole app. One lock for all.
_PA_LOCK = threading.Lock()


def new_pyaudio():
    with _PA_LOCK:
        return pyaudio.PyAudio()


def end_pyaudio(inst):
    with _PA_LOCK:
        inst.terminate()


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

    def __init__(self, keep_seconds, source_fn=lambda: ("all", "")):
        self.keep = keep_seconds
        self.source_fn = source_fn          # -> (mode, app exe): mode "all" | "only" | "except"
        self.active = None                  # source the running capture was started with
        self.proc = None                    # ProcessCapture when recording one app / all but one
        self.target_pid = None
        self.waiting = False                # "only" mode, app not running yet
        self.mute_until = 0.0               # drop audio until then (our own chime)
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

    def _push(self, data):
        now = time.monotonic()
        if now < self.mute_until:            # our own "saved" chime: keep it out of future clips
            data = bytes(len(data))
        with self.lock:
            if self.manual is not None:
                self.manual.append(data)
            self.chunks.append((now, data))
            cutoff = now - self.keep
            while self.chunks and self.chunks[0][0] < cutoff:
                self.chunks.popleft()

    def _cb(self, data, frames, t, status):
        self._push(data)
        return (None, pyaudio.paContinue)

    def start(self):
        """Start capturing. Returns (label, colour) for the status line.
        Raises AppNotRunning when set to record only an app that isn't open."""
        self.close()
        self.pa = new_pyaudio()
        dev = self.pa.get_default_wasapi_loopback()
        self.dev_name = dev["name"].replace(" [Loopback]", "")
        mode, app = self.active = tuple(self.source_fn())
        self.waiting = False
        with self.lock:
            self.chunks.clear()
        note = ""
        if mode in ("only", "except") and app:
            pid = find_app_root_pid(app)
            if pid:
                try:
                    self.rate, self.channels = int(dev["defaultSampleRate"]), 2
                    self.proc = ProcessCapture(pid, mode == "only", self.rate, self.channels, self._push)
                    self.target_pid = pid
                    return (f"only {app}" if mode == "only" else f"everything except {app}"), "green"
                except Exception as e:
                    self.proc = None
                    note = f"  (couldn't filter {app}: {e} - recording everything)"
            elif mode == "only":
                self.waiting = True
                raise AppNotRunning(f"Waiting for {app} to open (set to record only that app)")
            else:
                note = f"  ({app} isn't running)"
        self.rate = int(dev["defaultSampleRate"])
        self.channels = int(dev["maxInputChannels"])
        self.stream = self.pa.open(format=pyaudio.paInt16, channels=self.channels,
                                   rate=self.rate, input=True,
                                   input_device_index=dev["index"],
                                   frames_per_buffer=1024, stream_callback=self._cb)
        return self.dev_name + note, ("orange" if "couldn't" in note else "green")

    def should_restart(self):
        """Polled every few seconds by the audio thread."""
        if tuple(self.source_fn()) != self.active:
            return True                                    # settings changed
        mode, app = self.active
        if self.proc:
            return not self.proc.alive or not pid_alive(self.target_pid)
        if self.waiting:
            return find_app_root_pid(app) is not None      # the app has opened
        if mode == "except" and app and find_app_root_pid(app):
            return True                                    # app opened - start excluding it
        return not (self.stream and self.stream.is_active()) or self.default_device_changed()

    def close(self):
        if self.proc:
            self.proc.close()
            self.proc = None
        if self.stream:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.pa:
            try:
                end_pyaudio(self.pa)
            except Exception:
                pass
            self.pa = None

    def default_device_changed(self):
        """Cheap check using a throwaway PyAudio (device list is cached per instance)."""
        pa = new_pyaudio()
        try:
            name = pa.get_default_wasapi_loopback()["name"].replace(" [Loopback]", "")
        finally:
            end_pyaudio(pa)
        return name != self.dev_name

    @property
    def healthy(self):
        if self.proc:
            return self.proc.alive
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
        self._closing = False
        self.meta = {}             # path -> (mtime, (seconds, added)) for the Length / Added columns
        self.sp_keys = []          # [(label, {key ids})] hotkeys Soundpad itself uses
        self.sp_ok = False         # Soundpad answered the last check
        self.vmic = None           # virtual mic found on this PC (see find_virtual_mic)
        try:
            self.vmic = find_virtual_mic()
        except Exception as e:
            print("virtual mic check:", e)
        self.player = Player(on_error=lambda m: self.set_status(m, "orange"))
        self.undo_sonar_route()
        self.apply_player()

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
        self.root.geometry("940x520")
        self.root.minsize(580, 300)
        self.build_ui()
        dark_titlebar(self.root)

        # All WASAPI work happens on one thread that has COM initialised,
        # otherwise PortAudio fails with "-9999 Unanticipated host error".
        self.audio_q = queue.Queue()
        self.audio_thread = threading.Thread(target=self.audio_worker, daemon=True)
        self.audio_thread.start()

        self.register_hotkeys()
        self.refresh_list()
        self.root.after(100, self.pump)
        self.root.after(500, self.check_soundpad)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.tray = None
        try:
            self.tray = TrayIcon(f"{APP_NAME} v{VERSION} - hotkeys active",
                                 on_open=lambda: self.ui_q.put(("show",)),
                                 on_quit=lambda: self.ui_q.put(("quit",)))
        except Exception as e:
            print("No tray icon:", e)
        try:
            enable_file_drop(self.root, lambda paths: self.ui_q.put(("import", paths)))
        except Exception as e:
            print("No drag & drop:", e)
        if self.player_mode() == "soundpad":
            threading.Thread(target=self.ensure_soundpad, daemon=True).start()
        else:
            self.root.after(1500, self.startup_vmic)
        if not self.st.get("seen_help"):
            self.root.after(400, self.show_help)
        if os.environ.get("SPR_UPDATED"):
            self.set_status(f"Updated to v{VERSION} ✓", "green")
        self.root.after(900, self.announce_updates)
        threading.Thread(target=cleanup_stale_temp_dirs, daemon=True).start()
        self.root.after(20000, self.watch_runtime)
        self.start_freeze_watchdog()
        self.toast = SavedToast(self.root)
        try:
            if getattr(sys, "frozen", False) and get_autostart() not in (None, autostart_command()):
                set_autostart(True)                     # the exe was moved: point Windows at the new place
        except Exception:
            pass
        if "--tray" in sys.argv:              # restarted itself while hidden in the tray: stay hidden
            self.root.after(500, lambda: self.root.withdraw() if self.tray and self.tray.working else None)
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

        if not runtime_intact():
            self.self_restart()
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

    def watch_runtime(self):
        """If Windows (or anything) deletes this run's unpacked files, the app slowly breaks
        (update checks fail, etc.). Notice it and restart fresh - hotkeys come straight back."""
        if not runtime_intact():
            if self.buffer and self.buffer.manual_recording:
                self.root.after(5000, self.watch_runtime)      # don't cut a recording short
            else:
                self.self_restart()
            return
        self.root.after(20000, self.watch_runtime)

    def self_restart(self):
        hidden = self.root.state() == "withdrawn"
        self.quit()
        spawn_fresh_copy(hidden)

    def start_freeze_watchdog(self):
        """If the window stops responding for about a minute, write where every thread was stuck
        to hang.log and restart the app, so hotkeys come back without killing it by hand.
        A message box being open does NOT count: the window still answers then."""
        if not getattr(sys, "frozen", False) and not os.environ.get("SPR_TEST_WATCHDOG"):
            return
        import faulthandler
        try:
            _u32.GetParent.argtypes, _u32.GetParent.restype = [c_void_p], c_void_p
            _u32.SendMessageTimeoutW.argtypes = [c_void_p, c_uint, c_size_t, c_ssize_t, c_uint, c_uint,
                                                 POINTER(c_size_t)]
            _u32.SendMessageTimeoutW.restype = c_ssize_t
            _u32.IsWindowVisible.argtypes = [c_void_p]
            hwnd = _u32.GetParent(c_void_p(self.root.winfo_id()))
            log = open(HANG_LOG, "a", encoding="utf-8")
        except Exception as e:
            print("no freeze watchdog:", e)
            return
        self._hang_log = log
        every = float(os.environ.get("SPR_TEST_WATCHDOG") or 5)

        def loop():
            misses = 0
            while not self._closing:
                # last resort, runs without Python: if even this thread freezes, dump stacks anyway
                faulthandler.dump_traceback_later(24 * every, repeat=False, file=log)
                time.sleep(every)
                res = c_size_t()
                ok = _u32.SendMessageTimeoutW(hwnd, 0, 0, 0, 0x2, int(2000 * every), byref(res))  # WM_NULL
                misses = 0 if ok or self._closing else misses + 1
                if misses >= 12:
                    try:
                        log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S}  v{VERSION}: window not responding "
                                  f"for about a minute - restarting. Where each thread was:\n")
                        log.flush()
                        faulthandler.dump_traceback(file=log, all_threads=True)
                        log.flush()
                    except Exception:
                        pass
                    if getattr(sys, "frozen", False):
                        spawn_fresh_copy(not _u32.IsWindowVisible(hwnd))
                    os._exit(3)
            faulthandler.cancel_dump_traceback_later()
        threading.Thread(target=loop, daemon=True, name="freeze-watchdog").start()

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
        m.add_command(label="Import audio files...", command=self.import_dialog)
        m.add_command(label="Import my Soundpad sounds (with hotkeys)...", command=self.import_from_soundpad)
        m.add_separator()
        m.add_command(label="Playback & virtual mic...", command=self.playback_dialog)
        m.add_separator()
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
            f"  {keyname(s['stop_all_key'])}  =  stop the sound that's playing\n\n"
            "Right-click a clip to play, edit (trim / volume / fades), rename, change its hotkey or delete it. "
            "Shift/Ctrl+click (or Ctrl+A) to select several and delete them at once.\n\n"
            "Got sound files already? Drag them onto the window (or Import audio...).\n"
            "Closing the window keeps the app in the tray so hotkeys still work.\n\n"
            "Want a desktop shortcut? More ▾ → Create desktop shortcut.\n\n"
            "Each saved clip gets its own hotkey (Ctrl+Alt+1, Ctrl+Alt+2, ...). Press it to play "
            "the clip through your mic in Discord / games.\n\n"
            "The app plays sounds itself through a virtual mic (VB-Cable) - "
            "see More ▾ → Playback & virtual mic. No virtual mic? It uses Soundpad instead.\n"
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
        self.buffer = ReplayBuffer(self.keep_seconds(),
                                   lambda: (self.st.get("rec_source", "all"), self.st.get("rec_app", "")))
        self._start_buffer()
        last_check = time.monotonic()
        while True:
            try:
                job = self.audio_q.get(timeout=1.0)
            except queue.Empty:
                job = False
            if job is None:
                try:
                    if self.buffer:
                        self.buffer.close()
                finally:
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
                    if self.buffer.should_restart():
                        self._start_buffer()
                except Exception:
                    pass

    def _start_buffer(self):
        try:
            label, color = self.buffer.start()
            self.ui_q.put(("listen", f"● Listening: {label}", color))
        except AppNotRunning as e:
            self.ui_q.put(("listen", f"◌ {e}", "orange"))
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
        sp_lbl = ttk.Label(top, textvariable=self.sp_status, foreground=C["muted"], cursor="hand2")
        sp_lbl.pack(side="right")
        sp_lbl.bind("<Button-1>", lambda e: self.playback_dialog())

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

        find = ttk.Frame(self.root, padding=(8, 8, 8, 0))
        find.pack(fill="x")
        ttk.Label(find, text="🔍").pack(side="left")
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(find, textvariable=self.search, width=34)
        self.search_entry.pack(side="left", padx=(4, 6))
        self.search.trace_add("write", lambda *a: self.refresh_list(keep_selection=True))
        self.search_entry.bind("<Escape>", lambda e: self.search.set(""))
        self.count_lbl = ttk.Label(find, foreground=C["muted"])
        self.count_lbl.pack(side="left")
        ttk.Button(find, text="Import audio...", command=self.import_dialog).pack(side="right")
        self.root.bind("<Control-f>", lambda e: (self.search_entry.focus_set(), "break")[1])

        cols = ("fav", "title", "length", "date", "hotkey")
        list_fr = ttk.Frame(self.root)
        list_fr.pack(fill="both", expand=True, padx=8, pady=8)
        self.tree = ttk.Treeview(list_fr, columns=cols, show="headings", height=10, selectmode="extended")
        for col in cols:
            self.tree.heading(col, command=lambda c=col: self.sort_by(c))
        self.tree.column("fav", width=44, minwidth=44, stretch=False, anchor="center")
        # sized from the font so it fits at any display scaling. (Plain Tk call on purpose:
        # tkinter.font isn't inside older exes, and updates run in those - see check_old_exe.py)
        list_font = ttk.Style().lookup("Treeview", "font") or "TkDefaultFont"
        fit = lambda text: int(self.root.tk.call("font", "measure", list_font, text)) + 24
        self.tree.column("title", width=fit("x" * 34))
        self.tree.column("length", width=fit("⚠ 10.0 s"), minwidth=fit("10.0 s"), stretch=False, anchor="center")
        self.tree.column("date", width=fit("Yesterday 00:00"), minwidth=fit("00 Mmm 00:00"), stretch=False,
                         anchor="center")
        self.tree.column("hotkey", width=fit("ctrl+alt+0  ⚠ Soundpad"), anchor="center")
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
        self.tree.bind("<F2>", lambda e: self.rename_selected())
        self.tree.bind("<Control-a>", lambda e: (self.tree.selection_set(self.tree.get_children()), "break")[1])
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_selection_ui())

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Play", command=self.play_selected)
        self.menu.add_command(label="✂ Edit clip...", command=self.edit_selected)
        self.menu.add_command(label="Rename...   F2", command=self.rename_selected)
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
        # menu positions: 0 Play, 1 Edit, 2 Rename, 3 Set hotkey, 4 Clear hotkey, 5 Show in folder,
        #                 6 Favorite, 7 ---, 8 Delete
        for i in (0, 1, 2, 3):
            self.menu.entryconfig(i, state=single)
        self.menu.entryconfig(4, label=f"Clear {n} hotkeys" if n > 1 else "Clear hotkey")
        all_fav = n and favs == n
        self.menu.entryconfig(6, label=("☆ Unfavorite" if all_fav else "★ Favorite")
                              + (f" {n} clips" if n > 1 else ""))
        if deletable:
            self.menu.entryconfig(8, state="normal",
                                  label=f"Delete {deletable} clips" if deletable > 1 else "Delete")
        else:
            self.menu.entryconfig(8, state="disabled", label="Delete (favorites are protected)")
        if n > 1:
            txt = f"{n} selected" + (f" - {favs} favorite{'s' if favs > 1 else ''} won't be deleted" if favs else "")
        elif favs:
            txt = "★ Favorite - unfavorite it to delete"
        else:
            txt = "Tip: right-click a clip for more · drag sound files here to import"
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
    SORT_LABELS = {"fav": "★", "title": "Recorded clip", "length": "Length", "date": "Added", "hotkey": "Hotkey"}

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
        if col == "length":
            return lambda c: self.clip_info(c)[0]
        if col == "date":  # ▲ = oldest first, ▼ = newest first
            return lambda c: self.clip_info(c)[1]
        return None

    def clip_info(self, clip):
        """(seconds, added timestamp) read from the file, cached until the file changes."""
        path = clip["path"]
        try:
            stt = os.stat(path)
        except OSError:
            return (-1.0, 0.0)
        hit = self.meta.get(path)
        if hit and hit[0] == stt.st_mtime:
            return hit[1]
        try:
            with wave.open(path, "rb") as w:
                secs = w.getnframes() / float(w.getframerate())
        except Exception:
            secs = -1.0
        info = (secs, stt.st_ctime)          # ctime on Windows = when the file was created
        self.meta[path] = (stt.st_mtime, info)
        return info

    def sp_clash(self, combo):
        """Soundpad hotkeys that are the same key as combo (labels), from the last check."""
        k = combo_id(combo) if combo else None
        return [label for label, keys in self.sp_keys if k in keys] if k else []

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
        words = self.search.get().lower().split() if hasattr(self, "search") else []
        if words:            # every typed word must appear in the name or hotkey
            order = [i for i in order
                     if all(w in f"{self.st['clips'][i]['title']} {self.st['clips'][i].get('hotkey') or ''}".lower()
                            for w in words)]
            self.count_lbl.config(text=f"{len(order)} of {len(self.st['clips'])} clips"
                                  + ("  - Esc clears" if order else "  - no match"))
        elif hasattr(self, "count_lbl"):
            self.count_lbl.config(text=f"{len(order)} clip{'s' if len(order) != 1 else ''}")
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
            secs, added = self.clip_info(c)
            length = "?" if secs < 0 else (f"⚠ {secs:.1f} s" if secs < 1.0 else fmt_secs(secs))
            hk = c.get("hotkey") or "-"
            if c.get("hotkey") and self.sp_clash(c["hotkey"]):
                hk += "  ⚠ Soundpad"
            self.tree.insert("", "end", iid=str(i), tags=("fav",) if c.get("fav") else (),
                             values=("★" if c.get("fav") else "☆", c["title"], length, fmt_added(added), hk))
        if keep:
            still = [k for k in keep if self.tree.exists(k)]
            if still:
                self.tree.selection_set(still)
            self.tree.yview_moveto(top)
        elif self.st["clips"] and self.tree.exists(str(len(self.st["clips"]) - 1)):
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
                elif kind == "import":
                    self.import_files(msg[1])
                elif kind == "show":
                    self.show_window()
                elif kind == "call":
                    msg[1]()
                elif kind == "notify":
                    self.notify(*msg[1:])
                elif kind == "quit":
                    self.quit()
                    return                      # app is closing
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
            try:
                xml = self.sp.send("GetSoundlist()", retries=1)
                ok = True
            except Exception:
                xml, ok = "", False
            self.sp_ok = ok
            try:
                vm = find_virtual_mic()
                if vm != self.vmic:
                    self.vmic = vm
                    self.apply_player()
            except Exception as e:
                print("virtual mic check:", e)
            self.ui_q.put(("sp", self.player_text()))
            try:
                keys = soundpad_hotkeys(xml)        # (Soundpad closed: just its saved global keys)
                if keys != self.sp_keys:
                    self.sp_keys = keys
                    self.ui_q.put(("refresh",))
            except Exception as e:
                print("soundpad hotkeys:", e)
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
        add(s["stop_all_key"], self.stop_playback)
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
            if k not in used and not self.sp_clash(k):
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
            self.ui_q.put(("notify", False, empty_msg, None, True))
            return
        if self.st.get("auto_normalize"):
            audio = normalize_peak(audio)

        stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        title = f"{prefix} {stamp}"
        path = os.path.join(self.st["save_dir"], title + ".wav")
        buf.write_wav(audio, path)
        secs = len(audio) / buf.rate
        hotkey, sp_ok = self.register_new_clip(path, title, secs)
        self.ui_q.put(("notify", True, f"{title}  ({secs:.1f}s)", hotkey, sp_ok))

    def notify(self, ok, text, hotkey=None, sp_ok=True):
        """Clip saved (or nothing to save): chime + corner pop-up, each optional in Settings."""
        if self.st.get("notify_sound", True):
            if self.buffer:
                self.buffer.mute_until = time.monotonic() + CHIME_SECONDS + 0.35
            play_chime(ok)
        if not self.st.get("notify_popup", True):
            return
        try:
            if self.root.state() != "withdrawn" and self.root.focus_displayof() is not None:
                return                     # the app window is in front: its status line says it already
        except Exception:
            pass
        if ok:
            key = f"Hotkey:  {keyname(hotkey)}" if hotkey else "No free hotkey - set one in the app"
            extra = "" if sp_ok else "Soundpad isn't open - it'll be added when you play it"
            self.toast.show("✓  Clip saved", text, key, extra, C["green"])
        else:
            self.toast.show("Nothing saved", text, "", "", C["orange"])

    def register_new_clip(self, path, title, secs):
        """Add a saved .wav to the list + Soundpad and give it the next free hotkey.
        Safe to call from any thread."""
        hotkey = self.next_free_hotkey()
        self.st["clips"].append({"path": path, "title": title, "hotkey": hotkey})
        save_state(self.st)
        self.ui_q.put(("hotkeys",))
        self.ui_q.put(("refresh",))
        if self.player_mode() == "builtin":
            self.set_status(f"Saved {secs:.1f}s  [{(hotkey or 'no hotkey').upper()}]", "green")
            if self.sp_ok:                       # Soundpad open anyway: keep its list in step
                threading.Thread(target=self.safe(lambda: self.sp.add(path)), daemon=True).start()
            return hotkey, True
        try:
            self.sp.add(path)
            self.set_status(f"Saved {secs:.1f}s → Soundpad  [{(hotkey or 'no hotkey').upper()}]", "green")
            sp_ok = True
        except Exception as e:
            self.set_status("Saved, but Soundpad not reachable - will add on first play", "orange")
            print(e)
            sp_ok = False
        return hotkey, sp_ok

    # ----------------------------------------------------------- playing
    def stop_playback(self):
        self.player.stop()
        if self.player_mode() == "soundpad" or self.sp_ok:
            threading.Thread(target=self.safe(self.sp.stop), daemon=True).start()

    def play_path(self, path):
        if self.player_mode() == "builtin":
            try:
                self.player.play(path, self.st["play_on_speakers"], self.st["play_on_mic"])
            except Exception as e:
                self.set_status(f"Play failed: {e}", "orange")
            return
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
                    me = self.st["clips"][i]
                    other = next((c for c in self.st["clips"] if c is not me and same_key(c.get("hotkey"), combo)), None)
                    clash = self.sp_clash(combo)
                    ok = True
                    if other:
                        ok = messagebox.askyesno("Set hotkey", f"{keyname(combo)} already plays \"{other['title']}\".\n\n"
                                                 "Move it to this clip? (That one will have no hotkey.)")
                    if ok and clash:
                        ok = messagebox.askyesno("Set hotkey", f"Soundpad also uses {keyname(combo)}:\n\n  "
                                                 + "\n  ".join(clash[:5]) + "\n\nPressing it will do both. "
                                                 "Use it anyway?")
                    if ok:
                        if other:
                            other["hotkey"] = None
                        me["hotkey"] = combo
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
                                   "and the .wav files moved to the Recycle Bin." + note):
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
                    if os.path.exists(c["path"]) and not move_to_recycle_bin(c["path"]):
                        file_errs.append(c["title"])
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
                self.set_status(f"Deleted {what} (it's in the Recycle Bin if you need it back)", "black")
        threading.Thread(target=work, daemon=True).start()

    BASE_KEYS = [("clip_a_key", "Save last clip A"),
                 ("clip_b_key", "Save last clip B"),
                 ("rec_start_key", "Manual record: START"),
                 ("rec_stop_key", "Manual record: STOP"),
                 ("stop_all_key", "Stop playback")]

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

    def change_keys(self, tab="general"):
        win = tk.Toplevel(self.root)
        win.withdraw()                 # build hidden, then show with a dark title bar
        win.title("Settings")
        win.resizable(False, False)
        win.transient(self.root)
        nb = ttk.Notebook(win)
        nb.grid(row=0, column=0, padx=8, pady=(8, 0), sticky="nswe")
        gen = ttk.Frame(nb)
        pbk = ttk.Frame(nb)
        nb.add(gen, text="  General  ")
        nb.add(pbk, text="  Playback & virtual mic  ")
        pb_save = self.build_playback_panel(pbk, win)
        if tab == "playback":
            nb.select(pbk)
        pending = {k: self.st.get(k) or "" for k, _ in self.BASE_KEYS}
        buttons = {}
        busy = {"key": None}
        toggle = tk.BooleanVar(value=bool(pending["rec_start_key"]) and
                               pending["rec_start_key"] == pending["rec_stop_key"])

        keys_box = ttk.LabelFrame(gen, text="Hotkeys  (click a button, then press the keys you want)",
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
            clip = next((c for c in self.st["clips"] if same_key(c.get("hotkey"), combo)), None)
            if clip and not messagebox.askyesno(
                    "Settings", f"{keyname(combo)} already plays \"{clip['title']}\".\n\n"
                    "Use it here instead? (That clip will lose its hotkey.)", parent=win):
                return
            clash = self.sp_clash(combo)
            if clash and not messagebox.askyesno(
                    "Settings", f"Soundpad also uses {keyname(combo)}:\n\n  " + "\n  ".join(clash[:5])
                    + "\n\nPressing it will do both. Use it anyway?", parent=win):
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

        len_box = ttk.LabelFrame(gen, text="Clip lengths (seconds)", padding=8)
        len_box.grid(row=1, column=0, padx=10, pady=4, sticky="we")
        secs = {}
        for c, (k, label) in enumerate([("clip_a_seconds", "Clip A"), ("clip_b_seconds", "Clip B")]):
            ttk.Label(len_box, text=label).grid(row=0, column=c * 2, padx=(0 if c == 0 else 16, 4))
            v = tk.StringVar(value=str(self.st[k]))
            ttk.Spinbox(len_box, from_=1, to=120, width=5, textvariable=v).grid(row=0, column=c * 2 + 1)
            secs[k] = v

        src_box = ttk.LabelFrame(gen, text="What to record", padding=8)
        src_box.grid(row=2, column=0, padx=10, pady=4, sticky="we")
        src = tk.StringVar(value=self.st.get("rec_source", "all"))
        app_var = tk.StringVar(value=self.st.get("rec_app", ""))
        ttk.Radiobutton(src_box, text="Everything you hear (default)", value="all",
                        variable=src).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(src_box, text="Only this app:", value="only",
                        variable=src).grid(row=1, column=0, sticky="w", pady=2)
        ttk.Radiobutton(src_box, text="Everything except this app:", value="except",
                        variable=src).grid(row=2, column=0, sticky="w", pady=2)
        apps = ttk.Combobox(src_box, textvariable=app_var, width=26)
        apps.grid(row=1, column=1, rowspan=2, padx=8)

        def refresh_apps():
            try:
                names = list_window_apps()
            except Exception:
                names = []
            cur = app_var.get()
            if cur and cur not in names:
                names.insert(0, cur)
            apps.config(values=names)
        refresh_apps()
        ttk.Button(src_box, text="↻", width=3, command=refresh_apps).grid(row=1, column=2, rowspan=2)
        ttk.Label(src_box, foreground=C["muted"], justify="left",
                  text="Pick the app's .exe - it has to be open to show up (Discord.exe, a game, chrome.exe...).\n"
                       "\"Except\" is handy for recording a game without your friends' voices in Discord."
                  ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

        folder = tk.StringVar(value=self.st["save_dir"])
        fr = ttk.LabelFrame(gen, text="Save folder", padding=8)
        fr.grid(row=3, column=0, padx=10, pady=4, sticky="we")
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
            self.st["close_to_tray"] = to_tray.get()
            self.st["auto_normalize"] = auto_norm.get()
            self.st["notify_popup"], self.st["notify_sound"] = pop.get(), snd.get()
            if getattr(sys, "frozen", False) and boot.get() != (get_autostart() is not None):
                try:
                    set_autostart(boot.get())
                except Exception as e:
                    messagebox.showerror(APP_NAME, f"Couldn't change Start with Windows:\n{e}", parent=win)
            app_name = app_var.get().strip()
            if app_name and not app_name.lower().endswith(".exe"):
                app_name += ".exe"
            mode = src.get() if app_name else "all"
            self.st["rec_source"], self.st["rec_app"] = mode, app_name   # audio thread restarts within ~3 s
            save_state(self.st)
            if self.buffer:
                self.buffer.keep = self.keep_seconds()
            self.update_keys_label()
            self.refresh_list()
            pb_save()
            close()

        opts = ttk.Frame(gen)
        opts.grid(row=4, column=0, padx=12, pady=(4, 0), sticky="w")
        auto_upd = tk.BooleanVar(value=self.st.get("auto_update_check", True))
        to_tray = tk.BooleanVar(value=self.st.get("close_to_tray", True))
        auto_norm = tk.BooleanVar(value=self.st.get("auto_normalize", False))
        pop = tk.BooleanVar(value=self.st.get("notify_popup", True))
        snd = tk.BooleanVar(value=self.st.get("notify_sound", True))
        boot = tk.BooleanVar(value=get_autostart() is not None)
        ttk.Checkbutton(opts, text="Pop-up in the corner when a clip is saved (shows its hotkey)",
                        variable=pop).pack(anchor="w", pady=1)
        ttk.Checkbutton(opts, text="Play a short sound when a clip is saved", variable=snd).pack(anchor="w", pady=1)
        boot_cb = ttk.Checkbutton(opts, text="Start with Windows (hidden in the tray, hotkeys ready)", variable=boot)
        boot_cb.pack(anchor="w", pady=1)
        if not getattr(sys, "frozen", False):
            boot_cb.state(["disabled"])
        for text, var in (("Closing the window keeps the app running in the tray (hotkeys keep working)", to_tray),
                          ("Auto-level new clips (makes quiet and loud recordings about the same volume)", auto_norm),
                          ("Check GitHub for updates when the app starts", auto_upd)):
            ttk.Checkbutton(opts, text=text, variable=var).pack(anchor="w", pady=1)

        bottom = ttk.Frame(win, padding=(10, 6, 10, 10))
        bottom.grid(row=1, column=0, sticky="we")
        ttk.Button(bottom, text="Reset to defaults", command=reset).pack(side="left")
        ttk.Button(bottom, text="Cancel", command=close).pack(side="right")
        ttk.Button(bottom, text="Save", command=save).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        refresh_buttons()
        dark_titlebar(win)
        win.deiconify()

    # ------------------------------------------------------------- tray
    def on_close(self):
        if self.st.get("close_to_tray", True) and self.tray and self.tray.working:
            self.root.withdraw()
            if not self.st.get("seen_tray_tip"):
                self.st["seen_tray_tip"] = True
                save_state(self.st)
                messagebox.showinfo(APP_NAME, "Soundpad Recorder is still running in the tray "
                                    "(the icons by the clock - click ^ if you don't see it), "
                                    "so your hotkeys keep working.\n\n"
                                    "Click the icon to open it again. Right-click it → Quit to close it fully.\n\n"
                                    "(You can turn this off in Settings.)")
        else:
            self.quit()

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(200, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    # ----------------------------------------------------------- rename
    def rename_selected(self):
        i = self.selected()
        if i is None or len(self.tree.selection()) != 1:
            return
        clip = self.st["clips"][i]
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("Rename clip")
        win.resizable(False, False)
        win.transient(self.root)
        ttk.Label(win, text="New name:").pack(anchor="w", padx=12, pady=(12, 4))
        name = tk.StringVar(value=clip["title"])
        ent = ttk.Entry(win, textvariable=name, width=50)
        ent.pack(padx=12)
        row = ttk.Frame(win)
        row.pack(fill="x", padx=12, pady=12)

        def ok(e=None):
            new = clean_title(name.get())
            win.destroy()
            if new and new != clip["title"]:
                self.do_rename(clip, new)
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Rename", style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.bind("<Return>", ok)
        win.bind("<Escape>", lambda e: win.destroy())
        dark_titlebar(win)
        win.deiconify()
        ent.focus_set()
        ent.select_range(0, "end")

    def do_rename(self, clip, new):
        old = clip["path"]
        folder, ext = os.path.dirname(old), os.path.splitext(old)[1] or ".wav"
        new_path = os.path.join(folder, new + ext)
        same_file = os.path.normcase(new_path) == os.path.normcase(old)
        if not same_file and os.path.exists(new_path):
            messagebox.showerror("Rename", f"There's already a file called \"{new}{ext}\" in that folder.")
            return
        try:
            if os.path.exists(old):
                os.replace(old, new_path)
        except PermissionError:
            messagebox.showerror("Rename", "The file is in use (is Soundpad playing it?). "
                                 "Stop playback with your stop key and try again.")
            return
        except Exception as e:
            messagebox.showerror("Rename", f"Couldn't rename:\n{e}")
            return
        try:                                         # keep the editor's original backup with it
            if os.path.exists(original_backup_path(old)):
                os.replace(original_backup_path(old), original_backup_path(new_path))
        except Exception:
            pass
        clip["path"], clip["title"] = new_path, new
        save_state(self.st)
        self.register_hotkeys()
        self.refresh_list(keep_selection=True)

        def work():                                  # swap the Soundpad entry over to the new file
            try:
                self.sp.remove(old)
                self.sp.add(new_path)
                self.set_status(f"Renamed to {new}", "green")
            except Exception:
                self.set_status(f"Renamed to {new} (Soundpad will pick it up on next play)", "green")
        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------- import
    def import_dialog(self):
        from tkinter import filedialog
        pats = " ".join("*" + e for e in AUDIO_EXTS)
        paths = filedialog.askopenfilenames(parent=self.root, title="Import audio files",
                                            filetypes=[("Audio files", pats), ("All files", "*.*")])
        if paths:
            self.import_files(list(paths))

    def import_files(self, paths):
        files, skipped = [], []
        for p in paths:
            if os.path.isdir(p):           # a dropped folder: take the audio files inside it
                files += [os.path.join(p, f) for f in sorted(os.listdir(p)) if f.lower().endswith(AUDIO_EXTS)]
            elif p.lower().endswith(AUDIO_EXTS):
                files.append(p)
            else:
                skipped.append(os.path.basename(p))
        known = {os.path.normcase(os.path.abspath(c["path"])) for c in self.st["clips"]}
        dupes = [f for f in files if os.path.normcase(os.path.abspath(f)) in known]
        files = [f for f in files if f not in dupes]
        if not files:
            messagebox.showinfo("Import", "Nothing to import." +
                                (f"\n\nAlready in your list: {', '.join(os.path.basename(d) for d in dupes[:5])}"
                                 if dupes else "") +
                                (f"\n\nNot audio files: {', '.join(skipped[:5])}" if skipped else "") +
                                f"\n\nSupported: {', '.join(e.lstrip('.') for e in AUDIO_EXTS)}")
            return
        self.set_status(f"Importing {len(files)} file{'s' if len(files) > 1 else ''}...", "black")

        def work():
            done, failed = 0, []
            for f in files:
                try:
                    audio, rate = decode_audio_file(f)
                    if len(audio) < rate * 0.05:
                        raise ValueError("no audio in it")
                    if self.st.get("auto_normalize"):
                        audio = normalize_peak(audio)
                    title = clean_title(os.path.splitext(os.path.basename(f))[0]) or "Imported clip"
                    path = unique_clip_path(self.st["save_dir"], title)
                    write_wav16(path, audio, rate)
                    self.register_new_clip(path, os.path.splitext(os.path.basename(path))[0], len(audio) / rate)
                    done += 1
                except Exception as e:
                    failed.append(f"{os.path.basename(f)}: {e}")
            extra = len(dupes) + len(skipped)
            self.set_status(f"Imported {done} file{'s' if done != 1 else ''}"
                            + (f", {len(failed)} failed" if failed else "")
                            + (f", {extra} skipped" if extra else ""), "orange" if failed else "green")
            if failed:
                self.ui_q.put(("error", "Some files couldn't be imported:\n\n" + "\n".join(failed[:10])))
        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------- built-in player
    def player_mode(self):
        p = self.st.get("player", "auto")
        if p == "auto":
            return "builtin" if self.vmic else "soundpad"
        return p

    def undo_sonar_route(self):
        """v1.14 could make SteelSeries Sonar's virtual mic the Windows mic. That route is gone
        (Sonar doesn't always carry your voice) - put the Windows mic back once."""
        if not self.st.get("vmic_everywhere"):
            return
        try:
            cur = default_endpoint(1)[1]
            if "sonar - microphone" in cur.lower():
                prev = self.st.get("vmic_prev_default")
                if prev and prev in {i for i, _ in audio_endpoints(1)}:
                    set_default_mic(prev, roles=(0, 1))
                self.st["vmic_everywhere"] = False
                self.st["vmic_asked"] = False
                save_state(self.st)
            elif not self.vmic:
                self.st["vmic_everywhere"] = False
                save_state(self.st)
        except Exception as e:
            print("undo sonar:", e)

    def real_mic_name(self):
        vm = self.vmic
        name = self.st.get("real_mic") or ""
        if not name:
            try:
                name = default_endpoint(1)[1]
            except Exception:
                name = ""
        if vm and name == vm["rec_name"]:
            return None                        # the default mic IS the cable - nothing real to pass on
        return name or None

    def apply_player(self):
        vm = self.vmic if self.player_mode() == "builtin" else None
        fwd = self.real_mic_name() if vm and not vm["has_mic"] else None
        self.player.configure(vm["play_name"] if vm else None, fwd,
                              self.st.get("vol_me", 100) / 100, self.st.get("vol_mic", 100) / 100,
                              self.listen_device())

    def listen_device(self):
        """Chosen speakers if they still exist, else None (= follow Windows' speaker)."""
        name = self.st.get("listen_device") or ""
        if not name:
            return None
        try:
            if name in {n for _, n in audio_endpoints(0)}:
                return name
        except Exception:
            return None
        return None

    def player_text(self):
        if self.player_mode() == "soundpad":
            return "Soundpad: connected ✓" if self.sp_ok else "Soundpad: NOT running ✗"
        if self.vmic:
            return f"Sounds → {self.vmic['name']} mic ✓"
        return "Built-in player: no virtual mic - only you hear sounds ⚠"

    def startup_vmic(self):
        """Built-in player on: re-apply 'every app hears it', or offer it once."""
        vm = self.vmic
        if not vm or self._closing:
            return
        try:
            cur = default_endpoint(1)[0]
        except Exception:
            return
        if self.st.get("vmic_everywhere"):
            if cur != vm["rec_id"]:
                self.set_everywhere(True, quiet=True)
            return
        if cur == vm["rec_id"] or self.st.get("vmic_asked"):
            return
        self.st["vmic_asked"] = True
        save_state(self.st)
        if messagebox.askyesno(APP_NAME, (
                f"Sounds you play now go into the {vm['name']} virtual mic.\n\n"
                f"Make \"{vm['rec_name']}\" your Windows microphone, so Discord, games and every other "
                "app set to \"Default\" hear your sounds without any setup?\n\n"
                + ("Your voice still goes through as normal." if vm["has_mic"] else
                   "The app passes your real mic through, so people still hear you while the app is open "
                   "(closing the app gives Windows your normal mic back).")
                + "\n\nYou can switch this off any time in More ▾ → Playback & virtual mic.")):
            self.set_everywhere(True)

    def set_everywhere(self, on, quiet=False):
        vm = self.vmic
        try:
            if on:
                if not vm:
                    raise RuntimeError("no virtual mic found")
                roles = dict(self.st.get("vmic_prev_roles") or {})
                for role in (0, 1, 2):
                    rid, rname = default_endpoint(1, role)
                    if rid and rid != vm["rec_id"]:
                        roles[str(role)] = rid
                        if role == 0:
                            self.st["vmic_prev_default"] = rid
                            self.st["real_mic"] = rname
                self.st["vmic_prev_roles"] = roles
                set_default_mic(vm["rec_id"])
            else:
                self.restore_windows_mic()
            self.st["vmic_everywhere"] = bool(on)
            save_state(self.st)
            self.apply_player()
            if not quiet:
                self.set_status(("Every app now hears your sounds ✓" if on else
                                 "Windows mic set back to your normal one"), "green")
                if on:
                    self.root.after(1500, self.warn_direct_mic_users)
        except Exception as e:
            self.set_status(f"Couldn't change the Windows mic: {e}", "orange")

    def restore_windows_mic(self):
        """Give Windows back the mic(s) it had before the virtual mic took over (each role)."""
        have = {i for i, _ in audio_endpoints(1)}
        roles = self.st.get("vmic_prev_roles") or {}
        if not roles and self.st.get("vmic_prev_default"):
            roles = {"0": self.st["vmic_prev_default"], "1": self.st["vmic_prev_default"],
                     "2": self.st["vmic_prev_default"]}
        for role, rid in roles.items():
            if rid in have:
                set_default_mic(rid, roles=(int(role),))

    def direct_mic_users(self):
        """[(app, mic)] - apps that read a real mic directly, so they'd miss the sounds."""
        vm = self.vmic
        if not vm:
            return []
        me = os.getpid()
        out = []
        for dev, pid, exe, state in mic_sessions():
            if pid in (0, me) or dev == vm["rec_name"] or not exe:
                continue
            if exe.lower() in ("audiodg.exe", "svchost.exe", "soundpad recorder.exe", "soundpad.exe", "python.exe", "pythonw.exe"):
                continue
            if (exe, dev) not in out:
                out.append((exe, dev))
        return out

    def warn_direct_mic_users(self, parent=None, quiet_if_none=True):
        try:
            users = self.direct_mic_users()
        except Exception as e:
            print("mic users:", e)
            return
        if not users:
            if not quiet_if_none:
                messagebox.showinfo(APP_NAME, "No app is reading a mic directly - everything on \"Default\" "
                                    "gets your voice + sounds ✓", parent=parent)
            return
        lines = "\n".join(f"  • {exe.replace('.exe', '')}  →  {dev}" for exe, dev in users[:8])
        messagebox.showwarning(APP_NAME, (
            "These apps read your mic directly, so they hear your voice but NOT your sounds:\n\n"
            f"{lines}\n\n"
            "Fix it once in each app: set its microphone / input device to \"Default\" "
            f"(or to \"{self.vmic['rec_name']}\").\n\n"
            "Discord: Settings → Voice & Video → Input Device → Default.\n"
            "(If an app was open before, it may need a restart to notice.)"), parent=parent)

    def playback_dialog(self):
        self.change_keys(tab="playback")

    def build_playback_panel(self, panel, win):
        """The Playback & virtual mic tab of Settings. Returns its save function."""
        pad = dict(padx=10, pady=4, sticky="we")

        box = ttk.LabelFrame(panel, text="Who plays your sounds", padding=8)
        box.grid(row=0, column=0, **pad)
        mode = tk.StringVar(value=self.st.get("player", "auto"))
        for r, (val, text) in enumerate([
                ("auto", "Automatic - this app if there's a virtual mic, otherwise Soundpad"),
                ("builtin", "Always this app (no Soundpad needed)"),
                ("soundpad", "Always Soundpad (the old way)")]):
            ttk.Radiobutton(box, text=text, value=val, variable=mode).grid(row=r, column=0, sticky="w")

        vbox = ttk.LabelFrame(panel, text="Virtual mic (how Discord and games hear your sounds)", padding=8)
        vbox.grid(row=1, column=0, **pad)
        info = ttk.Label(vbox, justify="left")
        info.grid(row=0, column=0, columnspan=3, sticky="w")
        every = tk.BooleanVar(value=bool(self.st.get("vmic_everywhere")))
        every_cb = ttk.Checkbutton(vbox, variable=every,
                                   text="Make it the Windows mic, so every app set to \"Default\" hears your sounds")
        every_cb.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        setup_btn = ttk.Button(vbox, text="Set up a virtual mic (VB-Cable)...",
                               command=lambda: (win.destroy(), self.setup_vbcable()))
        test_btn = ttk.Button(vbox, text="▶ Test what others hear", command=lambda: self.mic_test(win))
        fwd_row = ttk.Frame(vbox)
        ttk.Label(fwd_row, text="Your real mic (passed through):").pack(side="left")
        try:
            mics = [n for _, n in audio_endpoints(1) if not self.vmic or n != self.vmic["rec_name"]]
        except Exception:
            mics = []
        real = tk.StringVar(value=self.st.get("real_mic") or (self.real_mic_name() or ""))
        ttk.Combobox(fwd_row, textvariable=real, values=mics, state="readonly", width=44).pack(side="left", padx=6)
        vm = self.vmic
        if vm:
            info.config(text=f"Found: {vm['rec_name']}  ✓\n"
                             "This app passes your real mic into it, so people hear you and your sounds.")
            fwd_row.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
            brow = ttk.Frame(vbox)
            brow.grid(row=3, column=0, sticky="w", pady=(8, 0))
            test_btn = ttk.Button(brow, text="▶ Test what others hear", command=lambda: self.mic_test(win))
            test_btn.pack(side="left")
            ttk.Button(brow, text="Which apps miss my sounds?",
                       command=lambda: self.warn_direct_mic_users(win, quiet_if_none=False)).pack(side="left", padx=6)
        else:
            info.config(text="No virtual mic found on this PC.\n"
                             "Without one only you hear the sounds (or use Soundpad). One click sets one up:")
            every_cb.config(state="disabled")
            setup_btn.grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Label(vbox, foreground=C["muted"], justify="left", text=(
            "Apps where you picked a specific mic by hand (e.g. Discord → Voice → Input Device) need that\n"
            "set to \"Default\" or to the virtual mic once.")).grid(row=4, column=0, columnspan=3, sticky="w",
                                                                    pady=(8, 0))

        lbox = ttk.LabelFrame(panel, text="Where you hear sounds", padding=8)
        lbox.grid(row=2, column=0, **pad)
        DEFAULT_OUT = "Windows default speaker"
        try:
            outs = [n for _, n in audio_endpoints(0) if not self.vmic or n != self.vmic["play_name"]]
        except Exception:
            outs = []
        try:
            cur_out = default_endpoint(0)[1]
        except Exception:
            cur_out = ""
        listen = tk.StringVar(value=self.st.get("listen_device") or DEFAULT_OUT)
        ttk.Label(lbox, text="Listen on:").grid(row=0, column=0, sticky="w")
        ttk.Combobox(lbox, textvariable=listen, values=[DEFAULT_OUT] + outs, state="readonly",
                     width=48).grid(row=0, column=1, padx=6, sticky="w")
        ttk.Label(lbox, foreground=C["muted"], text=(
            f"Windows default follows your speaker setting (now: {cur_out or 'unknown'})")
                  ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

        obox = ttk.LabelFrame(panel, text="Sound volume", padding=8)
        obox.grid(row=3, column=0, **pad)
        vols = {}
        for r, (k, text) in enumerate([("vol_mic", "Others hear"), ("vol_me", "You hear")]):
            ttk.Label(obox, text=text, width=12).grid(row=r, column=0, sticky="w")
            v = tk.DoubleVar(value=self.st.get(k, 100))
            lbl = ttk.Label(obox, width=5)
            ttk.Scale(obox, from_=0, to=150, variable=v, length=260,
                      command=lambda val, l=lbl: l.config(text=f"{float(val):.0f}%")).grid(row=r, column=1, padx=6)
            lbl.grid(row=r, column=2)
            lbl.config(text=f"{v.get():.0f}%")
            vols[k] = v
        on_mic = tk.BooleanVar(value=self.st.get("play_on_mic", True))
        on_me = tk.BooleanVar(value=self.st.get("play_on_speakers", True))
        ttk.Checkbutton(obox, text="Others hear sounds", variable=on_mic).grid(row=2, column=0, columnspan=2,
                                                                             sticky="w", pady=(6, 0))
        ttk.Checkbutton(obox, text="I hear sounds too", variable=on_me).grid(row=3, column=0, columnspan=2,
                                                                           sticky="w")

        def save():
            self.st["player"] = mode.get()
            for k, v in vols.items():
                self.st[k] = int(round(v.get()))
            self.st["play_on_mic"], self.st["play_on_speakers"] = on_mic.get(), on_me.get()
            if real.get():
                self.st["real_mic"] = real.get()
            self.st["listen_device"] = "" if listen.get() == DEFAULT_OUT else listen.get()
            save_state(self.st)
            if bool(every.get()) != bool(self.st.get("vmic_everywhere")):
                self.set_everywhere(every.get())
            self.apply_player()
            self.sp_status.set(self.player_text())
            if self.player_mode() == "soundpad":
                threading.Thread(target=self.ensure_soundpad, daemon=True).start()
        return save
        self.playback_win = win

    def mic_test(self, parent):
        vm = self.vmic
        if not vm:
            return
        i = self.selected()
        clip = self.st["clips"][i]["path"] if i is not None else None
        if not messagebox.askokcancel("Test what others hear", (
                "For 5 seconds the app records the virtual mic - exactly what Discord / games get - "
                + ("while playing the selected clip into it. " if clip else "")
                + "Say something during the test.\n\nThen it plays the recording back to you."), parent=parent):
            return
        self.set_status("Testing... say something!", "red")

        def work():
            try:
                if clip:
                    self.player.play(clip, to_me=False, to_mic=True)
                audio, rate = record_device(vm["rec_name"], 5.0)
                self.player.stop()
                lvl = float(np.sqrt(np.mean(audio.astype(np.float32) ** 2))) if audio.size else 0.0
                self.set_status("Playing back what others heard..." if lvl > 30 else
                                "Others heard silence - check \"Your real mic\" in Playback & virtual mic",
                                "green" if lvl > 30 else "orange")
                self.player.play_audio(audio, rate, to_me=True, to_mic=False)
            except Exception as e:
                self.set_status(f"Test failed: {e}", "orange")
        threading.Thread(target=work, daemon=True).start()

    def setup_vbcable(self):
        if not messagebox.askyesno("Set up a virtual mic", (
                "This downloads VB-Cable - a free virtual microphone made by VB-Audio - from vb-audio.com "
                "and starts its installer.\n\n"
                "1. Windows asks for permission - click Yes.\n"
                "2. In the VB-Cable window click \"Install Driver\".\n"
                "3. Come back here - the app finds it by itself (some PCs need a restart first).\n\n"
                "VB-Cable is donationware: free to use, donations welcome at vb-audio.com.\n\nContinue?")):
            return
        self.set_status("Downloading VB-Cable...", "black")

        def work():
            try:
                import tempfile
                import urllib.request
                import zipfile
                d = tempfile.mkdtemp(prefix="vbcable_")
                zpath = os.path.join(d, "vbcable.zip")
                req = urllib.request.Request(VBCABLE_URL, headers={"User-Agent": f"SoundpadRecorder/{VERSION}"})
                with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
                    f.write(r.read())
                with zipfile.ZipFile(zpath) as z:
                    z.extractall(d)
                exe_name = "VBCABLE_Setup_x64.exe" if sys.maxsize > 2 ** 32 or os.environ.get(
                    "PROCESSOR_ARCHITEW6432") else "VBCABLE_Setup.exe"
                exe = next((os.path.join(root, f) for root, _, fs in os.walk(d) for f in fs
                            if f.lower() == exe_name.lower()), None)
                if not exe:
                    raise RuntimeError("the download didn't contain the installer")
                ok, signer = authenticode_signer(exe)
                if not ok:
                    raise RuntimeError("the installer's digital signature isn't valid - not running it")
                self.ui_q.put(("call", lambda: self._run_vbcable(exe, signer)))
            except Exception as e:
                self.set_status(f"VB-Cable setup failed: {e}", "orange")
        threading.Thread(target=work, daemon=True).start()

    def _run_vbcable(self, exe, signer):
        if not re.search(r"vb-audio|burel", signer, re.I) and not messagebox.askyesno(
                APP_NAME, f"The installer is signed by:\n\n{signer}\n\nRun it?"):
            return
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, None, os.path.dirname(exe), 1)
        if r <= 32:
            self.set_status("VB-Cable installer didn't start (permission refused?)", "orange")
            return
        self.set_status("Finish the VB-Cable installer - the app is watching for it...", "black")
        self.st["vmic_asked"] = False
        save_state(self.st)
        end = time.monotonic() + 300

        def watch():
            while time.monotonic() < end and not self._closing:
                time.sleep(3)
                try:
                    vm = find_virtual_mic()
                except Exception:
                    vm = None
                if vm:
                    self.ui_q.put(("call", lambda: self._vbcable_found(vm)))
                    return
            self.set_status("VB-Cable not found yet - if it said 'restart', restart the PC", "orange")
        threading.Thread(target=watch, daemon=True).start()

    def _vbcable_found(self, vm):
        self.vmic = vm
        if self.st.get("player") == "soundpad":
            self.st["player"] = "auto"
        self.st["vmic_asked"] = False
        save_state(self.st)
        if messagebox.askyesno(APP_NAME, f"{vm['rec_name']} is ready ✓\n\n"
                               "Restart Soundpad Recorder now to start using it?"):
            self.self_restart()

    def import_from_soundpad(self):
        try:
            xml = self.sp.send("GetSoundlist()", retries=2)
        except Exception:
            messagebox.showinfo(APP_NAME, "Open Soundpad first, then try again.\n\n"
                                "(This copies every sound in your Soundpad list - with its hotkey - into this "
                                "app, so you don't need Soundpad afterwards.)")
            return
        entries = soundpad_sound_entries(xml)
        known = {os.path.normcase(os.path.abspath(c.get("source") or c["path"])) for c in self.st["clips"]}
        todo = [e for e in entries if e[0] and os.path.normcase(os.path.abspath(e[0])) not in known]
        missing = [e for e in todo if not os.path.exists(e[0])]
        todo = [e for e in todo if os.path.exists(e[0])]
        if not todo:
            messagebox.showinfo(APP_NAME, "Nothing new to import from Soundpad"
                                + (f" ({len(missing)} sound files no longer exist)." if missing else "."))
            return
        if not messagebox.askyesno(APP_NAME, (
                f"Import {len(todo)} sound{'s' if len(todo) != 1 else ''} from Soundpad"
                f" ({sum(1 for e in todo if e[2])} with hotkeys)?\n\n"
                "Copies go into your clips folder; Soundpad's files and list aren't touched.\n\n"
                "Afterwards close Soundpad (and take it out of startup), otherwise both apps play "
                "the sounds on those hotkeys.")):
            return
        self.set_status(f"Importing {len(todo)} sounds from Soundpad...", "black")

        def work():
            done, failed, no_key = 0, [], 0
            for src, title, combo in todo:
                try:
                    audio, rate = decode_audio_file(src)
                    t = clean_title(title) or "Soundpad sound"
                    path = unique_clip_path(self.st["save_dir"], t)
                    write_wav16(path, audio, rate)
                    used = {c.get("hotkey") for c in self.st["clips"]} | {self.st[k] for k, _ in self.BASE_KEYS}
                    if combo and any(same_key(combo, u) for u in used if u):
                        combo, no_key = None, no_key + 1
                    self.st["clips"].append({"path": path, "title": os.path.splitext(os.path.basename(path))[0],
                                             "hotkey": combo, "source": src})
                    done += 1
                except Exception as e:
                    failed.append(f"{title}: {e}")
            save_state(self.st)
            self.ui_q.put(("hotkeys",))
            self.ui_q.put(("refresh",))
            self.set_status(f"Imported {done} sounds from Soundpad" + (f", {len(failed)} failed" if failed else ""),
                            "orange" if failed else "green")
            notes = []
            if no_key:
                notes.append(f"{no_key} kept no hotkey because that key is already used here.")
            if failed:
                notes.append("Couldn't import:\n" + "\n".join(failed[:8]))
            if missing:
                notes.append(f"{len(missing)} sounds were skipped: their files no longer exist.")
            if notes:
                self.ui_q.put(("info", "\n\n".join(notes)))
        threading.Thread(target=work, daemon=True).start()

    def quit(self):
        self._closing = True
        try:
            self.player.close()
            vm = self.vmic
            if self.st.get("vmic_everywhere") and vm and not vm["has_mic"]:
                # the cable only carries your voice while this app runs: give Windows your mic back
                self.restore_windows_mic()
        except Exception as e:
            print("restore mic:", e)
        if self.tray:
            self.tray.close()
        try:
            keyboard.unhook_all()
        except Exception:
            pass
        try:
            # let the audio thread close its stream, but never wait forever (if it died or
            # is stuck, the window would freeze for good)
            self.audio_q.put(None)
            end = time.monotonic() + 3
            while (self.audio_q.unfinished_tasks and time.monotonic() < end
                   and getattr(self, "audio_thread", None) and self.audio_thread.is_alive()):
                time.sleep(0.05)
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


UPDATE_DIR = os.path.join(DATA_DIR, "app")


def fmt_secs(secs):
    return f"{secs:.1f} s" if secs < 60 else f"{int(secs // 60)}:{int(secs % 60):02d}"


def fmt_added(ts):
    if not ts:
        return "-"
    d = datetime.fromtimestamp(ts)
    now = datetime.now()
    if d.date() == now.date():
        return d.strftime("Today %H:%M")
    if (now.date() - d.date()).days == 1:
        return d.strftime("Yesterday %H:%M")
    return d.strftime("%d %b %H:%M") if d.year == now.year else d.strftime("%d %b %Y")


# ---- hotkey identity: "ctrl+alt+1" and Soundpad's (modifier bits, virtual key) -> comparable ids
_MOD_NAMES = {"ctrl": "ctrl", "control": "ctrl", "left ctrl": "ctrl", "right ctrl": "ctrl",
              "alt": "alt", "left alt": "alt", "right alt": "alt", "alt gr": "alt",
              "shift": "shift", "left shift": "shift", "right shift": "shift",
              "windows": "win", "left windows": "win", "right windows": "win", "win": "win"}
_VK_NAMES = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "backspace": 0x08, "insert": 0x2D,
             "delete": 0x2E, "home": 0x24, "end": 0x23, "page up": 0x21, "page down": 0x22, "up": 0x26,
             "down": 0x28, "left": 0x25, "right": 0x27, "caps lock": 0x14, "print screen": 0x2C,
             "scroll lock": 0x91, "pause": 0x13, "num lock": 0x90, "plus": 0xBB}


def _vk_of(name):
    if name in _VK_NAMES:
        return _VK_NAMES[name]
    m = re.fullmatch(r"num (\d)", name)
    if m:
        return 0x60 + int(m.group(1))                                  # number pad digits
    m = re.fullmatch(r"f(\d{1,2})", name)
    if m and 1 <= int(m.group(1)) <= 24:
        return 0x6F + int(m.group(1))
    if len(name) == 1:
        if name.isascii() and name.isalnum():
            return ord(name.upper())
        r = ctypes.windll.user32.VkKeyScanW(ord(name)) & 0xFFFF
        return None if r == 0xFFFF else r & 0xFF
    try:
        sc = keyboard.key_to_scan_codes(name)[0]
        return ctypes.windll.user32.MapVirtualKeyW(sc, 1) or None      # MAPVK_VSC_TO_VK
    except Exception:
        return None


def combo_id(combo):
    """'ctrl+alt+1' -> (frozenset({'ctrl','alt'}), 0x31). None if it can't be worked out."""
    if not combo:
        return None
    c = combo.lower().strip()
    parts = (c[:-2].split("+") + ["+"]) if c.endswith("++") else (["+"] if c == "+" else c.split("+"))
    mods, keys = set(), []
    for part in (p.strip() for p in parts):
        if part in _MOD_NAMES:
            mods.add(_MOD_NAMES[part])
        elif part:
            keys.append(part)
    if len(keys) != 1:
        return None
    vk = _vk_of(keys[0])
    return (frozenset(mods), vk) if vk else None


def same_key(a, b):
    if not a or not b:
        return False
    ia, ib = combo_id(a), combo_id(b)
    return a == b if ia is None or ib is None else ia == ib


def _sp_ids(bits, vk):
    """Soundpad's modifier bits: Ctrl = 2, Win = 8; Alt/Shift are 1/4 in one order or the other
    depending on how Windows was asked, so accept both readings (never miss a real clash)."""
    out = set()
    for alt_bit, shift_bit in ((1, 4), (4, 1)):
        m = set()
        if bits & 2:
            m.add("ctrl")
        if bits & 8:
            m.add("win")
        if bits & alt_bit:
            m.add("alt")
        if bits & shift_bit:
            m.add("shift")
        out.add((frozenset(m), vk))
    return out


def soundpad_hotkeys(soundlist_xml):
    """[(label, ids)] for every hotkey Soundpad uses: per-sound ones + its global ones."""
    found = []
    for tag in re.findall(r"<Sound\s[^>]*>", soundlist_xml or ""):
        a = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        vk = int(a.get("hotkeyKey") or 0)
        if vk:
            found.append((f"Soundpad sound \"{a.get('title', '?')}\"", _sp_ids(int(a.get("hotkeyKeyModifiers") or 0), vk)))
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Leppsoft\Soundpad\MainFrame") as k:
            vals, i = {}, 0
            while True:
                try:
                    n, v, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                vals[n], i = v, i + 1
        for n, v in vals.items():
            if n.endswith("Key") and isinstance(v, int) and v:
                words = re.sub(r"([A-Z0-9])", r" \1", n[:-3]).strip().lower()
                found.append((f"Soundpad's \"{words.capitalize()}\" hotkey", _sp_ids(int(vals.get(n + "Modifiers") or 0), v)))
    except OSError:
        pass
    return found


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
    "1.8": "• Rename clips: right-click → Rename (or F2)\n"
           "• Search box above the list (Ctrl+F)\n"
           "• Import sound files: drag mp3 / wav / m4a / flac... onto the window, or Import audio...\n"
           "• Editor: volume slider, Normalize button, fade in / fade out\n"
           "• Settings → What to record: everything, only one app (e.g. a game),\n"
           "   or everything except one app (e.g. leave Discord voices out)\n"
           "• Closing the window now keeps the app in the tray so hotkeys keep working\n"
           "   (click the tray icon to open it, right-click → Quit to close)\n"
           "• Optional: auto-level new clips so they're all about the same volume (Settings)",
    "1.9": "• Effects in the clip editor (right-click a clip → ✂ Edit clip...):\n"
           "   Echo, Reverb, Pitch, Speed, Bass boost, Muffled, Phone / radio, Reverse\n"
           "• Presets: Cathedral, Demon, Chipmunk, Slowed + reverb, Phone call,\n"
           "   Bass boosted, Next room, Canyon echo and more - pick one and it plays\n"
           "• Press Play to hear the effects before saving\n"
           "• Effects never distort - loud results are turned down automatically\n"
           "• Save changes (Restore original undoes it) or Save as new clip to keep both",
    "1.9.1": "• Fixed \"Couldn't check for updates ... base_library.zip\": if Windows deletes the\n"
             "   app's temporary files while it's running, it now restarts itself automatically\n"
             "• The leftover-file cleanup never touches a copy that's still running",
    "1.9.2": "• If the window ever freezes, the app restarts itself after about a minute\n"
             "   (so your hotkeys come back) and saves a note of what went wrong in hang.log\n"
             "• Cleans up old broken temp folders left by earlier versions (~40 MB each)",
    "1.10": "• When a clip is saved you get a short sound + a small pop-up in the corner\n"
            "   showing its name and hotkey (handy in-game). Turn either off in Settings\n"
            "• The sound is kept out of your next clips automatically\n"
            "• Settings → Start with Windows: the app starts hidden in the tray, hotkeys ready\n"
            "• Deleted clips now go to the Recycle Bin instead of being gone for good",
    "1.11": "• New effects: Robot (with a Tone slider), Stutter (\"w-w-w-what\"),\n"
            "   and Reverse result (tick both Reverse boxes for a ghostly swell)\n"
            "• 18 new presets: Cave, Stadium announcer, Outer space, Helium, Giant,\n"
            "   Movie trailer, Robot, Dalek, Ghost, Nightcore, Vaporwave, Slow-mo,\n"
            "   Megaphone, Drive-thru speaker, Underwater, Neighbour's party,\n"
            "   Deep fried, Stutter - 30 presets in all, grouped by type",
    "1.12": "• New Length and Added columns - click a header to sort\n"
            "   (e.g. Added ▼ = newest first). Clips under 1 second show ⚠\n"
            "• Hotkey clash warnings: the app asks before taking a key from another clip,\n"
            "   and warns if Soundpad already uses that key (its sound hotkeys or its own\n"
            "   Stop / Play... hotkeys). Clashing keys show ⚠ Soundpad in the list\n"
            "• New clips never get a hotkey that Soundpad already uses",
    "1.12.1": "• Fixed v1.12 crashing on start for anyone who installed it as an update\n"
              "• If an update ever fails to start again, the app now goes back to the\n"
              "   version built into it by itself instead of crashing",
    "1.13": "• New effect: Auto-tune - pick a note (C to B) and the voice is held on it,\n"
            "   or tick Key's scale to snap to that key's notes like a singer\n"
            "• New effect: Crowd - sounds like lots of people saying it. People = how many,\n"
            "   Spread = how out of sync they are\n"
            "• 10 new presets: Auto-tune (one note), Auto-tune robot, Auto-tune singer,\n"
            "   Auto-tune chipmunk, Crowd, Small group, Stadium crowd, Angry mob, Choir,\n"
            "   Chipmunk army",
    "1.16": "• Settings now has two tabs: General, and Playback & virtual mic\n"
            "• New \"Listen on\" choice: hear sounds on Windows' default speaker (follows it\n"
            "   when you switch) or pick a specific speaker / headset\n"
            "• Clicking the status at the top right opens the Playback tab",
    "1.15": "• Built-in player now uses VB-Cable only (the Sonar route didn't carry your voice)\n"
            "• If the app had switched your Windows mic to Sonar, it switches it back\n"
            "• Each Windows mic role (normal + calls) is saved and put back separately\n"
            "• New: Playback & virtual mic → \"Which apps miss my sounds?\" lists apps (like\n"
            "   Discord) still reading your real mic directly, so you know what to set to Default",
    "1.14": "• Soundpad isn't needed any more: the app plays your sounds itself, into a\n"
            "   virtual mic (VB-Cable) and your headphones\n"
            "• It can make the virtual mic your Windows mic, so Discord, games and every\n"
            "   app on \"Default\" hear your sounds with no setup\n"
            "• No virtual mic? More ▾ → Playback & virtual mic → one-click VB-Cable setup\n"
            "• More ▾ → Import my Soundpad sounds: brings your whole Soundpad list over,\n"
            "   hotkeys included\n"
            "• Volume for what others hear / what you hear, and \"Test what others hear\"\n"
            "• Without a virtual mic it still uses Soundpad, exactly like before",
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
    try:      # row height from the real font size, so rows don't overlap on scaled (125-200%) displays
        line = int(root.tk.call("font", "metrics", "{Segoe UI} 9", "-linespace"))
    except Exception:
        line = 16
    s.configure("Treeview", background=C["panel"], fieldbackground=C["panel"], foreground=C["fg"],
                rowheight=max(24, int(line * 1.55)), borderwidth=0)
    s.map("Treeview", background=[("selected", C["sel"])], foreground=[("selected", "#ffffff")])
    s.configure("Treeview.Heading", background=C["panel_hi"], foreground=C["muted"], relief="flat",
                font=("Segoe UI", 9, "bold"))
    s.map("Treeview.Heading", background=[("active", C["border"])])
    s.configure("TNotebook", background=C["bg"], bordercolor=C["border"], tabmargins=(0, 0, 0, 0))
    s.configure("TNotebook.Tab", background=C["panel"], foreground=C["muted"], padding=(12, 5),
                bordercolor=C["border"], lightcolor=C["panel"])
    s.map("TNotebook.Tab", background=[("selected", C["accent"]), ("active", C["panel_hi"])],
          foreground=[("selected", "#ffffff"), ("active", C["fg"])],
          lightcolor=[("selected", C["accent"])])
    s.configure("TLabelframe", background=C["bg"], bordercolor=C["border"])
    s.configure("TLabelframe.Label", background=C["bg"], foreground=C["muted"])
    s.configure("TCheckbutton", background=C["bg"], indicatorbackground=C["panel"],
                indicatorforeground=C["accent"])
    s.map("TCheckbutton", background=[("active", C["bg"])])
    s.configure("TSpinbox", fieldbackground=C["panel"], arrowcolor=C["fg"], background=C["panel"])
    s.configure("Vertical.TScrollbar", background=C["panel"], arrowcolor=C["muted"])
    s.configure("TRadiobutton", background=C["bg"], indicatorbackground=C["panel"],
                indicatorforeground=C["accent"])
    s.map("TRadiobutton", background=[("active", C["bg"])])
    s.configure("TEntry", fieldbackground=C["panel"], foreground=C["fg"])
    s.configure("TCombobox", fieldbackground=C["panel"], background=C["panel"], foreground=C["fg"],
                arrowcolor=C["fg"])
    s.map("TCombobox", fieldbackground=[("readonly", C["panel"])], foreground=[("readonly", C["fg"])])
    s.configure("Horizontal.TScale", background=C["accent"], troughcolor=C["panel"])
    root.option_add("*TCombobox*Listbox.background", C["panel"])
    root.option_add("*TCombobox*Listbox.foreground", C["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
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
        if not os.environ.get("SPR_UPDATED"):
            try:                       # already open (maybe hidden in the tray): bring it up instead
                if signal_running_copy():
                    raise SystemExit
            except SystemExit:
                raise
            except Exception:
                pass
        r = tk.Tk()
        r.withdraw()
        if os.environ.get("SPR_UPDATED"):
            messagebox.showinfo(APP_NAME, f"Update v{os.environ['SPR_UPDATED']} installed.\n\n"
                                "Close Soundpad Recorder and open it again to use it.")
        else:
            messagebox.showinfo(APP_NAME, "Soundpad Recorder is already running.")
        raise SystemExit
    try:
        app = App()
    except Exception:
        if not start_failed_fallback():
            raise
        return
    app.run()


def start_failed_fallback():
    """An installed update crashed while starting (e.g. it needs something the .exe doesn't have).
    Switch back to the version built into the .exe and restart, so the app is never stuck -
    its yellow bar then offers the next update. Returns False if this isn't an installed update."""
    import traceback
    here = os.path.normcase(os.path.abspath(globals().get("__file__", "")))
    if not getattr(sys, "frozen", False) or not here.startswith(os.path.normcase(os.path.abspath(UPDATE_DIR))):
        return False
    try:
        with open(os.path.join(DATA_DIR, "crash.log"), "a", encoding="utf-8") as f:
            f.write(f"\n--- {datetime.now()}  update v{VERSION} failed to start\n{traceback.format_exc()}")
        ver_file = os.path.join(UPDATE_DIR, "version.txt")
        os.replace(ver_file, ver_file + ".failed")          # launcher now runs the built-in version
    except Exception:
        return False
    try:
        if tk._default_root is not None:          # the half-built window of the failed start
            tk._default_root.destroy()
    except Exception:
        pass
    try:
        r = tk.Tk()
        r.withdraw()
        messagebox.showwarning(APP_NAME, f"Update v{VERSION} couldn't start on this copy of the app, so "
                               "Soundpad Recorder is going back to the version built into it.\n\n"
                               "Your clips and settings are fine. The yellow bar will offer a fixed "
                               "update as soon as there is one.")
        r.destroy()
    except Exception:
        pass
    spawn_fresh_copy()
    return True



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
    Only touches folders that contain our audio library, aren't the current run's,
    and are over a minute old. Folders still in use simply fail to delete and are skipped."""
    if not getattr(sys, "frozen", False):
        return 0
    import glob
    import shutil
    import tempfile
    me = os.path.normcase(os.path.abspath(getattr(sys, "_MEIPASS", "")))
    removed = 0
    in_use_probe = f"python{sys.version_info[0]}{sys.version_info[1]}.dll"
    for d in glob.glob(os.path.join(tempfile.gettempdir(), "_MEI*")):
        try:
            if os.path.normcase(os.path.abspath(d)) == me or not os.path.isdir(d):
                continue
            ours = glob.glob(os.path.join(d, "_portaudiowpatch*"))      # our audio library is in it
            if not ours or time.time() - os.path.getmtime(d) < 60:
                continue
            # A running copy has its Python DLL loaded, so deleting it fails: then leave the
            # WHOLE folder alone (deleting the rest would break that copy).
            probe = os.path.join(d, in_use_probe)
            if os.path.exists(probe):
                try:
                    os.remove(probe)
                except OSError:
                    continue
            shutil.rmtree(d, ignore_errors=True)
            removed += not os.path.exists(d)
        except Exception:
            pass
    return removed


HANG_LOG = os.path.join(DATA_DIR, "hang.log")


def spawn_fresh_copy(hidden=False):
    """Start a new, independent copy of the app (it waits for this one to exit)."""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    env.pop("SPR_UPDATED", None)
    subprocess.Popen([sys.executable, "--restart"] + (["--tray"] if hidden else []), close_fds=True, env=env)


def runtime_intact():
    """False if this run's unpacked files (the onefile temp folder) have been deleted under us."""
    if not getattr(sys, "frozen", False):
        return True
    return os.path.exists(os.path.join(getattr(sys, "_MEIPASS", ""), "base_library.zip"))


def fmt_time(sec):
    sec = max(0.0, sec)
    return f"{int(sec // 60)}:{sec % 60:05.2f}"


# ======================================================================= clip effects
# Pure numpy (already bundled in every exe), so updates never need anything new.
# Audio in/out: float32 arrays shaped (frames, channels) on the int16 scale.

class EffectsCancelled(Exception):
    pass


EFFECT_DEFAULTS = {
    "reverse": False,
    "speed_on": False, "speed": 1.0,          # 0.5 .. 2.0 x (pitch follows, like a tape)
    "pitch_on": False, "pitch": 0,            # -12 .. +12 semitones, same length
    "echo_on": False, "echo_delay": 300, "echo_amount": 50,   # ms, %
    "reverb_on": False, "reverb_size": 50, "reverb_mix": 35,  # %, %
    "bass_on": False, "bass": 12,             # dB
    "muffle_on": False, "muffle": 60,         # %
    "phone_on": False, "phone_grit": 30,      # %
    "robot_on": False, "robot_tone": 50,      # Hz ring modulator (30 = Dalek)
    "stutter_on": False, "stutter_reps": 3, "stutter_ms": 150,   # "w-w-w-what"
    "reverse_end": False,                     # reverse the finished result (with "reverse": ghost swell)
    "tune_on": False, "tune_note": 0,         # auto-tune: hold every sung/said bit on this note (0 = C .. 11 = B)
    "tune_scale": False,                      #   ...or snap to the nearest note of that key's major scale
    "crowd_on": False, "crowd_size": 10, "crowd_spread": 40,   # people, % (how out of sync they are)
}

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

EFFECT_PRESETS = {
    # rooms & places
    "Bathroom": {"reverb_on": True, "reverb_size": 15, "reverb_mix": 45},
    "Cathedral": {"reverb_on": True, "reverb_size": 90, "reverb_mix": 55},
    "Cave": {"reverb_on": True, "reverb_size": 75, "reverb_mix": 50, "echo_on": True, "echo_delay": 350, "echo_amount": 35},
    "Canyon echo": {"echo_on": True, "echo_delay": 450, "echo_amount": 60},
    "Stadium announcer": {"reverb_on": True, "reverb_size": 80, "reverb_mix": 35, "echo_on": True, "echo_delay": 120,
                          "echo_amount": 20, "bass_on": True, "bass": 6},
    "Outer space": {"reverb_on": True, "reverb_size": 100, "reverb_mix": 70, "echo_on": True, "echo_delay": 600,
                    "echo_amount": 70},
    # voices
    "Chipmunk": {"pitch_on": True, "pitch": 8},
    "Helium": {"pitch_on": True, "pitch": 12},
    "Demon": {"pitch_on": True, "pitch": -7, "reverb_on": True, "reverb_size": 45, "reverb_mix": 25,
              "bass_on": True, "bass": 6},
    "Giant": {"pitch_on": True, "pitch": -12, "bass_on": True, "bass": 10, "reverb_on": True, "reverb_size": 50,
              "reverb_mix": 25},
    "Movie trailer": {"pitch_on": True, "pitch": -4, "reverb_on": True, "reverb_size": 80, "reverb_mix": 40,
                      "bass_on": True, "bass": 10},
    "Robot": {"robot_on": True, "robot_tone": 50, "reverb_on": True, "reverb_size": 20, "reverb_mix": 15},
    "Dalek": {"robot_on": True, "robot_tone": 30, "phone_on": True, "phone_grit": 20},
    "Ghost": {"reverse": True, "reverse_end": True, "reverb_on": True, "reverb_size": 85, "reverb_mix": 65},
    # speed
    "Sped up": {"speed_on": True, "speed": 1.35},
    "Nightcore": {"speed_on": True, "speed": 1.25, "reverb_on": True, "reverb_size": 30, "reverb_mix": 15},
    "Slowed + reverb": {"speed_on": True, "speed": 0.8, "reverb_on": True, "reverb_size": 65, "reverb_mix": 40},
    "Vaporwave": {"speed_on": True, "speed": 0.75, "reverb_on": True, "reverb_size": 60, "reverb_mix": 45,
                  "muffle_on": True, "muffle": 30},
    "Slow-mo": {"speed_on": True, "speed": 0.5},
    # radio & speakers
    "Phone call": {"phone_on": True, "phone_grit": 25},
    "Walkie-talkie": {"phone_on": True, "phone_grit": 75},
    "Megaphone": {"phone_on": True, "phone_grit": 70, "echo_on": True, "echo_delay": 110, "echo_amount": 15},
    "Drive-thru speaker": {"phone_on": True, "phone_grit": 100, "muffle_on": True, "muffle": 25},
    # muffled
    "Next room": {"muffle_on": True, "muffle": 70, "reverb_on": True, "reverb_size": 30, "reverb_mix": 30},
    "Underwater": {"muffle_on": True, "muffle": 85, "pitch_on": True, "pitch": -2, "reverb_on": True,
                   "reverb_size": 30, "reverb_mix": 30},
    "Neighbour's party": {"muffle_on": True, "muffle": 75, "bass_on": True, "bass": 18},
    # loud (still volume-limited)
    "Bass boosted": {"bass_on": True, "bass": 18},
    "Deep fried": {"bass_on": True, "bass": 24, "phone_on": True, "phone_grit": 100},
    # auto-tune (pick the note with the Note slider)
    "Auto-tune (one note)": {"tune_on": True, "tune_note": 9},
    "Auto-tune robot": {"tune_on": True, "tune_note": 2, "robot_on": True, "robot_tone": 110,
                        "reverb_on": True, "reverb_size": 25, "reverb_mix": 20},
    "Auto-tune singer (C major)": {"tune_on": True, "tune_note": 0, "tune_scale": True,
                                   "reverb_on": True, "reverb_size": 45, "reverb_mix": 25},
    "Auto-tune chipmunk": {"tune_on": True, "tune_note": 4, "pitch_on": True, "pitch": 7},
    # crowds
    "Crowd": {"crowd_on": True, "crowd_size": 12, "crowd_spread": 45},
    "Small group": {"crowd_on": True, "crowd_size": 4, "crowd_spread": 25},
    "Stadium crowd": {"crowd_on": True, "crowd_size": 30, "crowd_spread": 70, "reverb_on": True,
                      "reverb_size": 85, "reverb_mix": 40},
    "Angry mob": {"crowd_on": True, "crowd_size": 20, "crowd_spread": 60, "pitch_on": True, "pitch": -2,
                  "bass_on": True, "bass": 6},
    "Choir": {"crowd_on": True, "crowd_size": 16, "crowd_spread": 8, "tune_on": True, "tune_note": 0,
              "tune_scale": True, "reverb_on": True, "reverb_size": 90, "reverb_mix": 45},
    "Chipmunk army": {"crowd_on": True, "crowd_size": 15, "crowd_spread": 35, "pitch_on": True, "pitch": 9},
    # fun
    "Reversed": {"reverse": True},
    "Stutter": {"stutter_on": True, "stutter_reps": 3, "stutter_ms": 150},
}


def effects_active(e):
    return bool(e["reverse"] or (e["speed_on"] and e["speed"] != 1.0) or (e["pitch_on"] and e["pitch"] != 0)
                or e["echo_on"] or e["reverb_on"] or (e["bass_on"] and e["bass"] > 0)
                or (e["muffle_on"] and e["muffle"] > 0) or e["phone_on"] or e["robot_on"]
                or (e["stutter_on"] and e["stutter_reps"] > 0) or e["reverse_end"]
                or e.get("tune_on") or e.get("crowd_on"))


def _fft_convolve(x, h, abort, block=1 << 16):
    """Overlap-add convolution. x (n, ch); h (L,) or (L, ch). Returns n + L - 1 frames."""
    if h.ndim == 1:
        h = h[:, None]
    n, ch = x.shape
    L = len(h)
    size = 1 << int(np.ceil(np.log2(block + L - 1)))
    H = np.fft.rfft(h, size, axis=0)
    out = np.zeros((n + L - 1, ch), dtype=np.float32)
    for a in range(0, n, block):
        if abort():
            raise EffectsCancelled
        seg = x[a:a + block]
        y = np.fft.irfft(np.fft.rfft(seg, size, axis=0) * H, size, axis=0)[:len(seg) + L - 1]
        out[a:a + len(y)] += y
    return out


def _eq(x, rate, gain_fn, abort, taps=8192):
    """Linear-phase filter with the given magnitude response gain_fn(freqs_hz). Same length out."""
    f = np.fft.rfftfreq(taps, 1 / rate)
    h = np.roll(np.fft.irfft(gain_fn(f).astype(np.float64), taps), taps // 2) * np.hanning(taps)
    return _fft_convolve(x, h.astype(np.float32), abort)[taps // 2: taps // 2 + len(x)]


def _resample(x, new_len):
    """Stretch/squeeze x to new_len frames by linear interpolation."""
    new_len = max(1, int(new_len))
    if len(x) < 2:
        return np.repeat(x[:1] if len(x) else np.zeros((1, x.shape[1]), np.float32), new_len, axis=0)
    pos = np.linspace(0, len(x) - 1, new_len)
    src = np.arange(len(x))
    return np.stack([np.interp(pos, src, x[:, c]) for c in range(x.shape[1])], axis=1).astype(np.float32)


def _lowpass_for_squeeze(x, rate, factor, abort):
    """Before playing back `factor` times faster, cut what would alias above Nyquist."""
    if factor <= 1.0:
        return x
    fc = 0.47 * rate / factor
    return _eq(x, rate, lambda f: 1 / np.sqrt(1 + (f / fc) ** 16), abort, taps=2048)


def _time_stretch(x, s, abort, N=2048, H=512):
    """Phase vocoder: make x s times longer without changing pitch."""
    n, ch = x.shape
    win = np.hanning(N + 1)[:N].astype(np.float32)[:, None]
    xp = np.concatenate([np.zeros((N // 2, ch), np.float32), x, np.zeros((N, ch), np.float32)])
    nframes = (len(xp) - N) // H + 1
    omega = (2 * np.pi * H * np.arange(N // 2 + 1) / N)[:, None]
    cache = {}

    def frame(j):
        if j not in cache:
            if len(cache) > 4:
                cache.clear()
            cache[j] = np.fft.rfft(xp[j * H:j * H + N] * win, axis=0)
        return cache[j]

    steps = np.arange(0, nframes - 1, 1 / s)
    out = np.zeros((len(steps) * H + N, ch), dtype=np.float32)
    phase = np.angle(frame(0))
    for k, t in enumerate(steps):
        if k % 256 == 0 and abort():
            raise EffectsCancelled
        j = int(t)
        a = t - j
        f0, f1 = frame(j), frame(j + 1)
        mag = (1 - a) * np.abs(f0) + a * np.abs(f1)
        out[k * H:k * H + N] += np.fft.irfft(mag * np.exp(1j * phase), N, axis=0).astype(np.float32) * win
        d = np.angle(f1) - np.angle(f0) - omega
        d -= 2 * np.pi * np.round(d / (2 * np.pi))
        phase = phase + omega + d
    out /= 1.5                                  # hann^2 overlap at 75% sums to 1.5
    want = int(round(n * s))
    return out[N // 2:N // 2 + want]


def fx_speed(x, rate, speed, abort):
    return _resample(_lowpass_for_squeeze(x, rate, speed, abort), len(x) / speed)


def fx_pitch(x, rate, semitones, abort):
    r = 2 ** (semitones / 12)
    y = _time_stretch(x, r, abort)
    return _resample(_lowpass_for_squeeze(y, rate, r, abort), len(x))


def fx_echo(x, rate, delay_ms, amount):
    a = amount / 100
    d = max(1, int(rate * delay_ms / 1000))
    g, fb = 0.15 + 0.55 * a, 0.2 + 0.6 * a
    m = int(min(40, max(1, np.ceil(np.log(0.02 / g) / np.log(fb)))))
    n = len(x)
    out = np.zeros((n + m * d, x.shape[1]), dtype=np.float32)
    out[:n] += x
    for k in range(1, m + 1):
        out[k * d:k * d + n] += x * (g * fb ** (k - 1))
    return out


def fx_reverb(x, rate, size, mix, abort):
    s, wet_amt = size / 100, mix / 100
    t60 = 0.25 * (5 / 0.25) ** s                # 0.25 s (small room) .. 5 s (cathedral)
    pre = int(rate * (0.005 + 0.04 * s))
    L = int(t60 * rate)
    rng = np.random.default_rng(1234)           # fixed: preview and saved clip sound identical
    t = np.arange(L) / rate
    ir = rng.standard_normal((L, 2)) * np.exp(-6.91 * t / t60)[:, None]
    ir[:int(rate * 0.004)] *= np.linspace(0, 1, int(rate * 0.004))[:, None]
    fc = 9000 - 6000 * s                        # bigger rooms sound darker
    spec = np.fft.rfft(ir, axis=0) / np.sqrt(1 + (np.fft.rfftfreq(L, 1 / rate) / fc) ** 2)[:, None]
    ir = np.fft.irfft(spec, L, axis=0)
    ir /= np.sqrt((ir ** 2).sum(axis=0, keepdims=True)) + 1e-12
    ir = np.concatenate([np.zeros((pre, 2)), ir]).astype(np.float32)
    if x.shape[1] == 1:
        ir = ir[:, :1]
    wet = _fft_convolve(x, ir, abort)
    out = wet * wet_amt
    out[:len(x)] += x * (1 - 0.5 * wet_amt)
    return out


def fx_bass(x, rate, db, abort):
    A = 10 ** (db / 20)

    def g(f):
        f = np.maximum(f, 1e-3)
        return (1 + (A - 1) / (1 + (f / 120) ** 4)) / np.sqrt(1 + (25 / f) ** 8)
    return _eq(x, rate, g, abort)


def fx_muffle(x, rate, amount, abort):
    fc = 4000 * (300 / 4000) ** (amount / 100)  # 4 kHz (slight) .. 300 Hz (through a wall)
    return _eq(x, rate, lambda f: 1 / np.sqrt(1 + (f / fc) ** 8), abort)


def fx_phone(x, rate, grit, abort):
    def g(f):
        f = np.maximum(f, 1e-3)
        return 1 / np.sqrt(1 + (400 / f) ** 8) / np.sqrt(1 + (f / 3200) ** 8)
    y = _eq(x.mean(axis=1, keepdims=True), rate, g, abort)
    peak = float(np.abs(y).max()) if y.size else 0.0
    if peak > 0:
        k = 1 + grit / 100 * 9
        y = np.tanh(k * y / peak) / np.tanh(k) * peak
    return np.repeat(y, x.shape[1], axis=1)


def fx_robot(x, rate, tone):
    """Ring modulator: multiplies the voice by a low sine wave -> metallic robot / Dalek voice."""
    t = np.arange(len(x)) / rate
    return x * (np.sin(2 * np.pi * tone * t).astype(np.float32)[:, None] * 1.4)


def fx_stutter(x, rate, reps, ms):
    """Repeat the first `ms` milliseconds `reps` extra times: "w-w-w-what"."""
    n = min(len(x), max(1, int(rate * ms / 1000)))
    chunk = x[:n].copy()
    f = min(n, int(rate * 0.006))
    if f > 1:
        chunk[-f:] *= np.linspace(1, 0, f, dtype=np.float32)[:, None]    # no click between repeats
    return np.concatenate([chunk] * int(reps) + [x])


def _pitch_track(mono, rate, abort, hop):
    """Pitch of every `hop` frames (YIN). Returns (f0 Hz, voiced bool) per frame; frame i is
    centred on sample i*hop + W/2."""
    fmin, fmax = 70.0, 1000.0
    W = int(rate / fmin) + 1                     # analysis window = longest period
    maxlag, minlag = W, max(2, int(rate / fmax))
    n = len(mono)
    starts = np.arange(0, max(1, n - 2 * W), hop)
    f0 = np.zeros(len(starts), np.float32)
    voiced = np.zeros(len(starts), bool)
    if n < 2 * W:
        return f0, voiced
    size = 1 << int(np.ceil(np.log2(2 * W + maxlag)))
    loud_floor = max(150.0, 0.04 * float(np.sqrt(np.mean(mono ** 2)) if n else 0) * 3)
    lags = np.arange(maxlag + 1)
    for b in range(0, len(starts), 400):
        if abort():
            raise EffectsCancelled
        st = starts[b:b + 400]
        fr = mono[st[:, None] + np.arange(2 * W)[None, :]].astype(np.float64)
        a = fr[:, :W]
        r = np.fft.irfft(np.conj(np.fft.rfft(a, size, axis=1)) * np.fft.rfft(fr, size, axis=1), size, axis=1)[:, :maxlag + 1]
        cs = np.concatenate([np.zeros((len(fr), 1)), np.cumsum(fr ** 2, axis=1)], axis=1)
        e0 = cs[:, W:W + 1]
        et = cs[:, lags + W] - cs[:, lags]
        d = np.maximum(e0 + et - 2 * r, 0)
        d[:, 0] = 0
        cm = np.cumsum(d[:, 1:], axis=1)
        cmnd = np.ones_like(d)
        cmnd[:, 1:] = d[:, 1:] * np.arange(1, maxlag + 1) / np.maximum(cm, 1e-9)
        cmnd[:, :minlag] = 2.0
        below = cmnd < 0.2
        has = below.any(axis=1)
        tau = np.where(has, below.argmax(axis=1), np.argmin(cmnd, axis=1))
        rows = np.arange(len(fr))
        for _ in range(60):                      # walk down to the bottom of that dip
            nxt = np.minimum(tau + 1, maxlag)
            step = cmnd[rows, nxt] < cmnd[rows, tau]
            if not step.any():
                break
            tau = np.where(step, nxt, tau)
        t0 = np.clip(tau, 1, maxlag - 1)
        y0, y1, y2 = cmnd[rows, t0 - 1], cmnd[rows, t0], cmnd[rows, t0 + 1]
        den = y0 - 2 * y1 + y2
        frac = np.where(np.abs(den) > 1e-12, 0.5 * (y0 - y2) / np.where(den == 0, 1, den), 0)
        period = t0 + np.clip(frac, -1, 1)
        rms = np.sqrt(np.mean(a ** 2, axis=1))
        v = has & (cmnd[rows, t0] < 0.25) & (rms > loud_floor)
        f0[b:b + 400] = rate / period
        voiced[b:b + 400] = v
    # clean up: drop 1-2 frame blips and smooth octave jumps with a 5-frame median
    if len(f0) >= 5:
        pad = np.pad(f0, 2, mode="edge")
        med = np.median(np.stack([pad[k:k + len(f0)] for k in range(5)]), axis=0)
        jump = np.abs(np.log2(np.maximum(f0, 1) / np.maximum(med, 1))) > 0.4
        f0 = np.where(jump, med, f0).astype(np.float32)
        vp = np.pad(voiced, 1)
        voiced = voiced & (vp[:-2] | vp[2:])
    return f0, voiced


def fx_autotune(x, rate, note, scale, abort):
    """Hard auto-tune. Every voiced moment is moved to the nearest `note` (any octave), or with
    scale=True to the nearest note of that key's major scale. Pitch-synchronous overlap-add, so the
    voice keeps its own sound (no chipmunk) and the length stays the same."""
    n, ch = x.shape
    hop = max(1, int(rate * 0.005))
    mono = x.mean(axis=1)
    f0, voiced = _pitch_track(mono, rate, abort, hop)
    if not voiced.any():
        return x
    W = int(rate / 70.0) + 1
    midi = 69 + 12 * np.log2(np.maximum(f0, 1) / 440.0)
    if scale:
        allowed = np.array([(note + k) % 12 for k in (0, 2, 4, 5, 7, 9, 11)])
        cand = np.round(midi)[:, None] + np.arange(-2, 3)[None, :]
        ok = np.isin(np.mod(cand, 12), allowed)
        dist = np.where(ok, np.abs(cand - midi[:, None]), 99)
        target = cand[np.arange(len(cand)), dist.argmin(axis=1)]
    else:
        dlt = np.mod(note - midi, 12)
        target = midi + np.where(dlt > 6, dlt - 12, dlt)
    ratio = np.where(voiced, 2 ** ((target - midi) / 12), 1.0)
    ratio = np.convolve(np.pad(ratio, 1, mode="edge"), np.ones(3) / 3, mode="valid")   # no clicks at note changes
    period = np.where(voiced, rate / np.maximum(f0, 1), rate * 0.01)   # unvoiced: plain 10 ms grains

    def frame_at(p):
        return int(min(len(f0) - 1, max(0, (p - W // 2) // hop)))

    marks, lens = [], []                       # analysis marks: one per period of the input
    p = 0.0
    while p < n:
        i = frame_at(p)
        T = float(period[i])
        marks.append(p)
        lens.append(T)
        p += T
    marks = np.asarray(marks)
    out = np.zeros((n, ch), np.float32)
    wsum = np.zeros(n, np.float32)
    s, count = 0.0, 0
    while s < n:
        count += 1
        if count % 1000 == 0 and abort():
            raise EffectsCancelled
        i = frame_at(s)
        k = int(np.clip(np.searchsorted(marks, s), 1, len(marks) - 1))
        k = k if abs(marks[k] - s) < abs(marks[k - 1] - s) else k - 1
        L = max(2, int(lens[k]))
        a, c = int(marks[k]), int(s)
        lo = max(-L, -a, -c)
        hi = min(L, n - 1 - a, n - 1 - c)
        if hi > lo:
            w = (0.5 + 0.5 * np.cos(np.pi * np.arange(lo, hi + 1) / L)).astype(np.float32)
            out[c + lo:c + hi + 1] += x[a + lo:a + hi + 1] * w[:, None]
            wsum[c + lo:c + hi + 1] += w
        s += float(period[i]) / float(ratio[i]) if voiced[i] else float(period[i])
    return out / np.maximum(wsum, 1.0)[:, None]


def fx_crowd(x, rate, size, spread, abort):
    """Lots of people saying it: copies that are each a bit higher / lower, a bit late,
    slightly wobbly, louder or quieter and placed left or right."""
    rng = np.random.default_rng(4242)
    n, ch = x.shape
    mono = x.mean(axis=1).astype(np.float32)
    max_delay = rate * (0.012 + 0.30 * spread / 100.0)
    voices = []
    for v in range(int(size) - 1):
        r = 2 ** (rng.uniform(-1.3, 1.3) / 12)          # different voice heights
        d = rng.uniform(0.004 * rate, max_delay)
        depth, wob, ph = rng.uniform(0.0008, 0.003) * rate, rng.uniform(0.15, 0.9), rng.uniform(0, 6.3)
        gain = rng.uniform(0.45, 1.0)
        pan = rng.uniform(-0.85, 0.85) if ch == 2 else 0.0
        voices.append((r, d, depth, wob, ph, gain, pan))
    total = max([n] + [int(n / v[0] + v[1] + v[2]) + 2 for v in voices])
    out = np.zeros((total, ch), np.float32)
    out[:n] += x * 0.7                                    # the original, a bit in front
    t = np.arange(total, dtype=np.float64)
    for r, d, depth, wob, ph, gain, pan in voices:
        if abort():
            raise EffectsCancelled
        pos = (t - d) * r + depth * np.sin(2 * np.pi * wob * t / rate + ph)
        ok = (pos >= 0) & (pos <= n - 1)
        y = np.zeros(total, np.float32)
        y[ok] = np.interp(pos[ok], np.arange(n), mono)
        if ch == 2:
            ang = (pan + 1) * np.pi / 4
            out[:, 0] += y * gain * np.cos(ang) * 1.41
            out[:, 1] += y * gain * np.sin(ang) * 1.41
        else:
            out[:, 0] += y * gain
    return out * (1.6 / np.sqrt(size))


def stutter_frames(e, rate):
    """How many frames the stutter adds in front (for the playhead)."""
    if not (e["stutter_on"] and e["stutter_reps"] > 0):
        return 0
    return int(e["stutter_reps"]) * max(1, int(rate * e["stutter_ms"] / 1000))


def apply_effects(audio, rate, e, abort=lambda: False):
    """audio: int16 (frames, ch). Returns int16 with every switched-on effect applied,
    peak-limited so the result never distorts (bass boost can't turn into ear-rape)."""
    if not effects_active(e) or len(audio) == 0:
        return audio
    x = audio.astype(np.float32)
    if e["reverse"]:
        x = x[::-1].copy()
    if e.get("tune_on"):
        x = fx_autotune(x, rate, int(e["tune_note"]) % 12, bool(e["tune_scale"]), abort)
    if e["phone_on"]:
        x = fx_phone(x, rate, e["phone_grit"], abort)
    if e["muffle_on"] and e["muffle"] > 0:
        x = fx_muffle(x, rate, e["muffle"], abort)
    if e["bass_on"] and e["bass"] > 0:
        x = fx_bass(x, rate, e["bass"], abort)
    if e["pitch_on"] and e["pitch"] != 0:
        x = fx_pitch(x, rate, e["pitch"], abort)
    if e["speed_on"] and e["speed"] != 1.0:
        x = fx_speed(x, rate, e["speed"], abort)
    if e["robot_on"]:
        x = fx_robot(x, rate, e["robot_tone"])
    if e["stutter_on"] and e["stutter_reps"] > 0:
        x = fx_stutter(x, rate, e["stutter_reps"], e["stutter_ms"])
    if e.get("crowd_on"):
        x = fx_crowd(x, rate, max(2, int(e["crowd_size"])), e["crowd_spread"], abort)
    if e["echo_on"]:
        x = fx_echo(x, rate, e["echo_delay"], e["echo_amount"])
    if e["reverb_on"]:
        x = fx_reverb(x, rate, e["reverb_size"], e["reverb_mix"], abort)
    # cut the silent end of any echo / reverb tail
    loud = np.nonzero(np.abs(x).max(axis=1) > 8)[0]
    if len(loud):
        x = x[:loud[-1] + 1 + int(rate * 0.05)]
    if e["reverse_end"]:
        x = x[::-1].copy()
    peak = float(np.abs(x).max()) if x.size else 0.0
    limit = 0.95 * 32767
    if peak > limit:
        x *= limit / peak
    return np.clip(x, -32768, 32767).astype(np.int16)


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
        self.fx = None           # fx(block, first_frame) -> block: live volume / fades preview
        self.buf = None          # when set, the effects preview being played (no fx on top)
        threading.Thread(target=self._run, daemon=True).start()

    def play(self, start, end, buf=None):
        with self.lock:
            self.req = (int(start), int(end), buf)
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
        pa = new_pyaudio()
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
                        self.playing, self.pos, self.buf = False, None, None
                    else:
                        i, end, self.buf = req
                        self.playing = True
                if self.playing and i < end:
                    j = min(end, i + self.CHUNK)
                    buf = self.buf
                    block = (buf if buf is not None else self.audio)[i:j]
                    if self.fx and buf is None:
                        block = self.fx(block, i)
                    if block.shape[1] != out_ch:     # mono <-> stereo
                        mono = block.mean(axis=1, keepdims=True)
                        block = np.repeat(mono, out_ch, axis=1)
                    stream.write(np.ascontiguousarray(block, dtype=np.int16).tobytes())
                    i = j
                    self.pos = i
                    if i >= end:
                        self.playing, self.pos, self.buf = False, None, None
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
                end_pyaudio(pa)


class ClipEditor:
    W, H = 760, 170
    GRAB = 8                      # px tolerance for grabbing a trim handle

    def __init__(self, app, idx):
        self.app = app
        self.clip = app.st["clips"][idx]
        self.path = self.clip["path"]
        self.audio, self.rate = read_wav16(self.path)
        self.player = EditorPlayer(self.audio, self.rate)
        self.player.fx = self.apply_fx
        self.gain_db, self.fade_in, self.fade_out = 0.0, 0.0, 0.0
        self.efx = dict(EFFECT_DEFAULTS)
        self.preview = None        # (key, int16 audio) - the effects result you hear on Play
        self.job = None            # background effects render in progress
        self.last_key, self.key_time = None, 0.0
        self.pending_play = None   # Play pressed while still rendering: offset to start at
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

        fx = ttk.Frame(win)
        fx.pack(fill="x", padx=12, pady=(8, 0))
        ttk.Label(fx, text="Volume").pack(side="left")
        self.vol = tk.DoubleVar(value=0.0)
        ttk.Scale(fx, from_=-20, to=20, variable=self.vol, length=200,
                  command=lambda v: self.on_fx()).pack(side="left", padx=6)
        self.vol_lbl = ttk.Label(fx, width=8, font=("Consolas", 10))
        self.vol_lbl.pack(side="left")
        ttk.Button(fx, text="0 dB", width=5, command=lambda: (self.vol.set(0), self.on_fx()),
                   takefocus=0).pack(side="left")
        ttk.Button(fx, text="Normalize", command=self.normalize, takefocus=0).pack(side="left", padx=4)
        self.fi_var, self.fo_var = tk.StringVar(value="0"), tk.StringVar(value="0")
        for label, var in (("Fade in", self.fi_var), ("Fade out", self.fo_var)):
            ttk.Label(fx, text=label).pack(side="left", padx=(12, 4))
            sb = ttk.Spinbox(fx, from_=0, to=5, increment=0.1, width=4, textvariable=var,
                             command=self.on_fx, format="%.1f")
            sb.pack(side="left")
            sb.bind("<KeyRelease>", lambda e: self.on_fx())
            ttk.Label(fx, text="s").pack(side="left", padx=(2, 0))

        self.build_effects(win)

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
        ttk.Button(row2, text="Save changes", style="Accent.TButton", command=self.save_trim,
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
        self.on_fx()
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
        self.scale = (self.H / 2 - 4) / 32768      # true scale, so volume changes are visible

    # ------------------------------------------------------- volume / fades
    @property
    def fx_active(self):
        return self.gain_db != 0 or self.fade_in > 0 or self.fade_out > 0

    def on_fx(self):
        self.gain_db = round(float(self.vol.get()), 1)
        for attr, var in (("fade_in", self.fi_var), ("fade_out", self.fo_var)):
            try:
                setattr(self, attr, max(0.0, min(5.0, float(var.get() or 0))))
            except ValueError:
                pass
        self.vol_lbl.config(text=f"{self.gain_db:+.1f} dB")
        self.redraw()

    def normalize(self):
        seg = self.audio[self.start:self.end]
        peak = int(np.abs(seg.astype(np.int32)).max()) if seg.size else 0
        if peak < 1:
            return
        self.vol.set(max(-20.0, min(20.0, round(20 * np.log10(0.89 * 32767 / peak), 1))))
        self.on_fx()

    def gains(self, idx):
        """Volume x fade envelope for the given frame numbers."""
        g = np.full(len(idx), 10 ** (self.gain_db / 20), dtype=np.float32)
        length = self.end - self.start
        fi, fo = int(self.fade_in * self.rate), int(self.fade_out * self.rate)
        if fi + fo > length > 0:                    # fades longer than the clip: shrink them
            k = length / (fi + fo)
            fi, fo = int(fi * k), int(fo * k)
        if fi > 0:
            m = (idx >= self.start) & (idx < self.start + fi)
            g[m] *= (idx[m] - self.start) / fi
        if fo > 0:
            m = (idx > self.end - fo) & (idx < self.end)
            g[m] *= (self.end - idx[m]) / fo
        return g

    def apply_fx(self, block, first):
        if not self.fx_active or not len(block):
            return block
        g = self.gains(np.arange(first, first + len(block)))
        return np.clip(block.astype(np.float32) * g[:, None], -32768, 32767).astype(np.int16)

    def render(self):
        """The kept part with volume and fades baked in."""
        out = []
        step = 1 << 20
        for a in range(self.start, self.end, step):
            b = min(self.end, a + step)
            out.append(self.apply_fx(self.audio[a:b], a))
        return np.concatenate(out) if out else self.audio[:0].copy()

    @property
    def has_changes(self):
        return self.start != 0 or self.end != self.n or self.fx_active or effects_active(self.efx)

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
        if self.fx_active:
            cols = ((np.arange(self.W) + 0.5) / self.W * self.n).astype(np.int64)
            g = self.gains(cols)
        else:
            g = np.ones(self.W, dtype=np.float32)
        lim = self.H / 2 - 1
        for x, (lo, hi) in enumerate(self.peaks):
            inside = xs <= x <= xe
            k = float(g[x]) if inside else 1.0
            top, bot = hi * k * self.scale, lo * k * self.scale
            clipped = inside and max(abs(hi), abs(lo)) * k > 32767 and not effects_active(self.efx)
            cv.create_line(x, mid - min(lim, top), x, mid - max(-lim, bot) + 1,
                           fill=(C["orange"] if clipped else C["accent"]) if inside else "#4a4c54")
        for x in (xs, xe):                                                       # trim handles
            cv.create_line(x, 0, x, self.H, fill=C["accent_hi"], width=2)
            cv.create_rectangle(x - 6, 0, x + 6, 12, fill=C["accent_hi"], width=0)
        self.head = cv.create_line(0, 0, 0, self.H, fill="#ffffff", width=2)
        self.move_head()
        self.update_times()

    def move_head(self):
        pos, buf = self.player.pos, self.player.buf
        if pos is not None and buf is not None:       # playing the effects result: map back onto the clip
            f = self.start + self.result_to_frac(pos, len(buf)) * (self.end - self.start)
        else:
            f = pos if pos is not None else self.cursor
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
        self.fx_tick()
        if self.player.error:
            err, self.player.error = self.player.error, None
            messagebox.showerror("Edit clip", f"Couldn't play audio:\n{err}", parent=self.win)
        self.win.after(30, self.tick)

    # ------------------------------------------------------------ effects
    def build_effects(self, win):
        box = ttk.LabelFrame(win, text="Effects  (tick one, drag its sliders - Play lets you hear it before saving)",
                             padding=(8, 4))
        box.pack(fill="x", padx=12, pady=(8, 0))
        top = ttk.Frame(box)
        top.grid(row=0, column=0, sticky="we", pady=(0, 4))
        box.columnconfigure(0, weight=1)
        ttk.Label(top, text="Preset").pack(side="left")
        self.preset_var = tk.StringVar()
        cb = ttk.Combobox(top, textvariable=self.preset_var, values=list(EFFECT_PRESETS), state="readonly", width=25,
                          height=min(25, len(EFFECT_PRESETS)))
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: (self.apply_preset(self.preset_var.get()), self.cv.focus_set()))
        ttk.Button(top, text="Clear effects", takefocus=0,
                   command=lambda: (self.set_effects(EFFECT_DEFAULTS), self.preset_var.set(""))).pack(side="left")
        self.fx_lbl = ttk.Label(top, foreground=C["muted"])
        self.fx_lbl.pack(side="right")

        self.ev = {}
        left = [("Echo", "echo_on", [("Delay", "echo_delay", 50, 1000), ("Amount", "echo_amount", 0, 100)]),
                ("Reverb", "reverb_on", [("Size", "reverb_size", 0, 100), ("Mix", "reverb_mix", 0, 100)]),
                ("Stutter", "stutter_on", [("Repeats", "stutter_reps", 1, 6), ("Length", "stutter_ms", 60, 400)]),
                ("Crowd", "crowd_on", [("People", "crowd_size", 2, 30), ("Spread", "crowd_spread", 0, 100)]),
                ("Pitch", "pitch_on", [("", "pitch", -12, 12)]),
                ("Speed", "speed_on", [("", "speed", 0.5, 2.0)])]
        right = [("Bass boost", "bass_on", [("", "bass", 0, 24)]),
                 ("Muffled", "muffle_on", [("", "muffle", 0, 100)]),
                 ("Phone / radio", "phone_on", [("Grit", "phone_grit", 0, 100)]),
                 ("Robot", "robot_on", [("Tone", "robot_tone", 20, 200)]),
                 ("Auto-tune", "tune_on", [("Note", "tune_note", 0, 11),
                                           ("check", "tune_scale", "Key's scale", 0)]),
                 ("Reverse clip", "reverse", [("check", "reverse_end", "Reverse result", 0)])]
        cols = ttk.Frame(box)
        cols.grid(row=1, column=0, sticky="w")
        for c, (items, name_w) in enumerate(((left, 7), (right, 13))):
            colf = ttk.Frame(cols)
            colf.grid(row=0, column=c, sticky="nw", padx=(0, 18) if c == 0 else 0)
            for name, on_key, sliders in items:
                row = ttk.Frame(colf)
                row.pack(anchor="w", pady=1)
                v = self.ev[on_key] = tk.BooleanVar(value=self.efx[on_key])
                ttk.Checkbutton(row, text=name, variable=v, width=name_w, takefocus=0,
                                command=self.on_effects).pack(side="left")
                for label, key, lo, hi in sliders:
                    if label == "check":                    # a second tick box on the same row
                        v2 = self.ev[key] = tk.BooleanVar(value=self.efx[key])
                        ttk.Checkbutton(row, text=lo, variable=v2, takefocus=0,
                                        command=lambda k=on_key: self.on_effects(
                                            turn_on=None if k == "reverse" else k)).pack(side="left", padx=(8, 0))
                        continue
                    ttk.Label(row, text=label, foreground=C["muted"], width=7, anchor="e").pack(side="left")
                    var = self.ev[key] = tk.DoubleVar(value=self.efx[key])
                    ttk.Scale(row, from_=lo, to=hi, variable=var, length=110,
                              command=lambda val, k=on_key: self.on_effects(turn_on=k)).pack(side="left", padx=4)
                    lbl = ttk.Label(row, width=7, font=("Consolas", 9))
                    lbl.pack(side="left")
                    self.ev[key + "_lbl"] = lbl
        self.on_effects()

    @staticmethod
    def effect_text(key, v):
        return {"echo_delay": f"{v:.0f} ms", "pitch": f"{v:+.0f} st" if v else "0 st",
                "speed": f"{v:.2f}x", "bass": f"+{v:.0f} dB", "robot_tone": f"{v:.0f} Hz",
                "stutter_reps": f"{v:.0f}x", "stutter_ms": f"{v:.0f} ms",
                "tune_note": NOTE_NAMES[int(v) % 12], "crowd_size": f"{v:.0f}"}.get(key, f"{v:.0f}%")

    def on_effects(self, turn_on=None):
        if turn_on and turn_on not in ("reverse", "reverse_end"):
            self.ev[turn_on].set(True)             # moving a slider switches its effect on
        for key, var in self.ev.items():
            if key.endswith("_lbl"):
                continue
            v = var.get()
            if isinstance(EFFECT_DEFAULTS[key], bool):
                self.efx[key] = bool(v)
                continue
            v = float(v)
            if key == "speed":
                v = round(v * 20) / 20
            elif key in ("echo_delay", "stutter_ms"):
                v = int(round(v / 10) * 10)
            else:
                v = int(round(v))
            self.efx[key] = v
            self.ev[key + "_lbl"].config(text=self.effect_text(key, v))
        self.redraw()

    def set_effects(self, values):
        for key, var in self.ev.items():
            if not key.endswith("_lbl"):
                var.set(values.get(key, EFFECT_DEFAULTS[key]))
        self.on_effects()

    def apply_preset(self, name):
        self.set_effects({**EFFECT_DEFAULTS, **EFFECT_PRESETS.get(name, {})})
        self.preset_var.set(name)
        self.play_selection()

    @property
    def speed_factor(self):
        return self.efx["speed"] if self.efx["speed_on"] and self.efx["speed"] > 0 else 1.0

    def fx_key(self):
        return (id(self.audio), self.start, self.end, self.gain_db, self.fade_in, self.fade_out,
                tuple(sorted(self.efx.items())))

    def start_render(self, key):
        base, efx = self.render(), dict(self.efx)
        job = {"key": key, "done": False, "out": None, "err": None}
        self.job = job

        def work():
            try:
                job["out"] = apply_effects(base, self.rate, efx, abort=lambda: self.job is not job)
            except EffectsCancelled:
                pass
            except Exception as e:
                job["err"] = str(e)
            job["done"] = True
        threading.Thread(target=work, daemon=True).start()

    def fx_tick(self):
        """Keeps an effects preview rendered in the background (re-done ~0.25 s after the last change)."""
        if not effects_active(self.efx):
            self.pending_play = None
            self.fx_lbl.config(text="")
            return
        now = time.monotonic()
        key = self.fx_key()
        if key != self.last_key:
            self.last_key, self.key_time = key, now
        job = self.job
        if job and job["done"]:
            self.job = None
            if job["err"]:
                self.fx_lbl.config(text="Effect failed: " + job["err"][:60], foreground=C["orange"])
                self.pending_play = None
                return
            if job["out"] is not None:
                self.preview = (job["key"], job["out"])
        if self.preview and self.preview[0] == key:
            out = self.preview[1]
            self.fx_lbl.config(text=f"Effects on - result {fmt_time(len(out) / self.rate)}",
                               foreground=C["green"])
            if self.pending_play is not None:
                frac, self.pending_play = self.pending_play, None
                self.player.play(self.frac_to_result(frac, len(out)), len(out), out)
            return
        self.fx_lbl.config(text="Effects on - working...", foreground=C["muted"])
        if (self.job is None or self.job["key"] != key) and (now - self.key_time > 0.25 or self.pending_play is not None):
            self.start_render(key)

    def frac_to_result(self, frac, out_len):
        """Where (in frames of the effects result) a point of the trimmed clip ends up. 0 = start."""
        if frac <= 0:
            return 0
        body = (self.end - self.start) / self.speed_factor
        f = 1 - frac if self.efx["reverse"] else frac
        pos = stutter_frames(self.efx, self.rate) + f * body
        if self.efx["reverse_end"]:
            pos = out_len - pos
        return int(max(0, min(out_len, pos)))

    def result_to_frac(self, pos, out_len):
        """The other way round, for drawing the playhead on the waveform."""
        if self.efx["reverse_end"]:
            pos = out_len - pos
        body = max(1.0, (self.end - self.start) / self.speed_factor)
        f = min(1.0, max(0.0, (pos - stutter_frames(self.efx, self.rate)) / body))
        return 1 - f if self.efx["reverse"] else f

    def play_fx(self, frac):
        self.player.stop()
        key = self.fx_key()
        if self.preview and self.preview[0] == key:
            out = self.preview[1]
            self.player.play(self.frac_to_result(frac, len(out)), len(out), out)
        else:
            self.pending_play = frac               # starts as soon as the render is ready
            self.fx_tick()

    def final_render(self):
        """What gets saved: trim + volume + fades + effects."""
        if not effects_active(self.efx):
            return self.render()
        key = self.fx_key()
        if self.preview and self.preview[0] == key:
            return self.preview[1]
        self.win.config(cursor="watch")
        self.win.update_idletasks()
        try:
            return apply_effects(self.render(), self.rate, dict(self.efx))
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't apply the effects:\n{e}", parent=self.win)
            return None
        finally:
            self.win.config(cursor="")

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
                self.play_from_cursor()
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
        if effects_active(self.efx):
            self.play_fx(0)
        else:
            self.player.play(self.start, self.end)

    def play_from_cursor(self):
        if effects_active(self.efx):
            body = self.end - self.start
            frac = (self.cursor - self.start) / body if self.start <= self.cursor < self.end and body else 0.0
            self.play_fx(frac)
        else:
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
        self.vol.set(0)
        self.fi_var.set("0")
        self.fo_var.set("0")
        self.set_effects(EFFECT_DEFAULTS)
        self.preset_var.set("")
        self.preview = None
        self.on_fx()

    def save_trim(self):
        if not self.has_changes:
            messagebox.showinfo("Edit clip", "Nothing changed yet - trim it, change the volume, add a fade "
                                "or switch on an effect first.", parent=self.win)
            return
        self.player.stop()
        trimmed = self.final_render()
        if trimmed is None:
            return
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
        self.app.set_status(f"Saved {self.clip['title']} ({fmt_time(len(trimmed) / self.rate)})", "green")

    def save_as_new(self):
        self.player.stop()
        part = self.final_render()
        if part is None:
            return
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
        if not messagebox.askyesno("Edit clip", "Put back the original clip, as it was before any edits?",
                                   parent=self.win):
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
        self.job = None                               # stops a running effects render
        self.player.close()
        if self.win.winfo_exists():
            self.win.destroy()


# ======================================================================= Windows helpers
# Everything below talks to Windows through ctypes only, so updates (which run inside the
# already-installed .exe) never need a new library.
from ctypes import (POINTER, WINFUNCTYPE, Structure, byref, c_int, c_long, c_longlong, c_size_t,
                    c_ssize_t, c_ubyte, c_uint, c_uint32, c_ulong, c_ushort, c_void_p, c_wchar, c_wchar_p,
                    sizeof)

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_sh32 = ctypes.WinDLL("shell32", use_last_error=True)
_ole32 = ctypes.WinDLL("ole32")


class GUID(Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", c_ushort), ("Data3", c_ushort), ("Data4", c_ubyte * 8)]


def _guid(s):
    a, b, c, d, e = s.strip("{}").split("-")
    g = GUID(int(a, 16), int(b, 16), int(c, 16))
    for i, byte in enumerate(bytes.fromhex(d + e)):
        g.Data4[i] = byte
    return g


def _vcall(obj, index, argtypes=(), *args, restype=ctypes.HRESULT):
    """Call method number `index` of a COM interface pointer."""
    ptr = obj.value if isinstance(obj, c_void_p) else obj
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
    return WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])(ptr, *args)


def _release(obj):
    if obj and (obj.value if isinstance(obj, c_void_p) else obj):
        _vcall(obj, 2, restype=c_ulong)


# ======================================================================= built-in player
# Plays clips itself (no Soundpad needed): to your headphones and into a virtual microphone
# that Discord / games use (VB-Cable). The app passes your real mic into the cable as well, so the
# cable carries your voice + your sounds.

VIRTUAL_MICS = [
    # (name, playback side contains, recording side contains, already carries your real mic)
    ("VB-Cable", "cable input", "cable output", False),
    ("VB-Cable A", "cable-a input", "cable-a output", False),
    ("VB-Cable B", "cable-b input", "cable-b output", False),
]
VBCABLE_URL = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"


class _PROPERTYKEY(Structure):
    _fields_ = [("fmtid", GUID), ("pid", c_ulong)]


class _PROPVARIANT(Structure):
    _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                ("p", c_void_p), ("p2", c_void_p)]


def _in_com_thread(fn, timeout=10):
    """Run fn on a short-lived thread with COM set up (safe from any thread, incl. Tk's)."""
    box = {}

    def run():
        _ole32.CoInitializeEx(None, 0)
        try:
            box["v"] = fn()
        except BaseException as e:
            box["e"] = e
        finally:
            _ole32.CoUninitialize()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if "e" in box:
        raise box["e"]
    return box.get("v")


def _co_create(clsid, iid):
    obj = c_void_p()
    _ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, c_ulong, POINTER(GUID), POINTER(c_void_p)]
    _ole32.CoCreateInstance.restype = ctypes.HRESULT
    _ole32.CoCreateInstance(byref(_guid(clsid)), None, 0x17, byref(_guid(iid)), byref(obj))
    return obj


def _mm_enum():
    return _co_create("{BCDE0395-E52F-467C-8E3D-C4579291692E}", "{A95664D2-9614-4F35-A746-DE8DB63617E6}")


def _mm_id(dev):
    p = c_void_p()
    _vcall(dev, 5, (POINTER(c_void_p),), byref(p))
    try:
        return ctypes.wstring_at(p.value)
    finally:
        _ole32.CoTaskMemFree(p)


def _mm_name(dev):
    store = c_void_p()
    _vcall(dev, 4, (c_ulong, POINTER(c_void_p)), 0, byref(store))
    try:
        pk = _PROPERTYKEY(_guid("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)   # friendly name
        pv = _PROPVARIANT()
        _vcall(store, 5, (POINTER(_PROPERTYKEY), POINTER(_PROPVARIANT)), byref(pk), byref(pv))
        name = ctypes.wstring_at(pv.p) if pv.vt == 31 and pv.p else ""
        _ole32.PropVariantClear(byref(pv))
        return name
    finally:
        _release(store)


def audio_endpoints(flow):
    """[(id, name)] of working playback (flow 0) or recording (flow 1) devices."""
    def work():
        enum, coll, out = _mm_enum(), c_void_p(), []
        try:
            _vcall(enum, 3, (c_int, c_ulong, POINTER(c_void_p)), flow, 1, byref(coll))
            n = c_uint()
            _vcall(coll, 3, (POINTER(c_uint),), byref(n))
            for i in range(n.value):
                dev = c_void_p()
                _vcall(coll, 4, (c_uint, POINTER(c_void_p)), i, byref(dev))
                try:
                    out.append((_mm_id(dev), _mm_name(dev)))
                finally:
                    _release(dev)
        finally:
            _release(coll)
            _release(enum)
        return out
    return _in_com_thread(work)


def default_endpoint(flow, role=0):
    """(id, name) of Windows' default playback / recording device (role 0 = normal, 2 = calls)."""
    def work():
        enum, dev = _mm_enum(), c_void_p()
        try:
            _vcall(enum, 4, (c_int, c_int, POINTER(c_void_p)), flow, role, byref(dev))
            return _mm_id(dev), _mm_name(dev)
        except OSError:
            return None, ""
        finally:
            _release(dev)
            _release(enum)
    return _in_com_thread(work)


def set_default_mic(dev_id, roles=(0, 1, 2)):
    """Make a recording device Windows' default (normal + multimedia + calls) - same as
    picking it in Sound settings. Uses the same (undocumented but stable) call as Windows."""
    def work():
        pc = _co_create("{870af99c-171d-4f9e-af0d-e63df40c2bc9}", "{f8679f50-850a-41cf-9c72-430f290290c8}")
        try:
            for role in roles:
                _vcall(pc, 13, (c_wchar_p, c_int), dev_id, role)
        finally:
            _release(pc)
    _in_com_thread(work)


def find_virtual_mic():
    """The first virtual mic this PC has, or None:
    {"name", "play_name", "rec_id", "rec_name", "has_mic"}."""
    plays = audio_endpoints(0)
    recs = audio_endpoints(1)
    for name, play_key, rec_key, has_mic in VIRTUAL_MICS:
        play = next((n for _, n in plays if play_key in n.lower()), None)
        rec = next(((i, n) for i, n in recs if rec_key in n.lower()), None)
        if play and rec:
            return {"name": name, "play_name": play, "rec_id": rec[0], "rec_name": rec[1], "has_mic": has_mic}
    return None


def _pa_device(pa_inst, name, output=True):
    """PortAudio WASAPI device index for a Windows device name (None = not found)."""
    wasapi = pa_inst.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
    best = None
    for i in range(pa_inst.get_device_count()):
        d = pa_inst.get_device_info_by_index(i)
        if d["hostApi"] != wasapi or d.get("isLoopbackDevice"):
            continue
        if (d["maxOutputChannels"] if output else d["maxInputChannels"]) <= 0:
            continue
        if d["name"] == name:
            return d
        if best is None and name and (name in d["name"] or d["name"] in name):
            best = d
    return best


def _convert(audio, rate, to_rate, to_ch):
    """int16/float (frames, ch) -> float32 (frames', to_ch) at to_rate."""
    x = audio.astype(np.float32)
    if x.shape[1] != to_ch:
        x = np.repeat(x.mean(axis=1, keepdims=True), to_ch, axis=1) if to_ch <= 2 else \
            np.concatenate([x, np.zeros((len(x), to_ch - x.shape[1]), np.float32)], axis=1)
    if rate != to_rate and len(x) > 1:
        n = max(1, int(round(len(x) * to_rate / rate)))
        pos = np.linspace(0, len(x) - 1, n)
        x = np.stack([np.interp(pos, np.arange(len(x)), x[:, c]) for c in range(to_ch)], axis=1).astype(np.float32)
    return x


class _Voice:
    __slots__ = ("audio", "rate", "buf", "buf_fmt", "pos", "gain")

    def __init__(self, audio, rate, gain):
        self.audio, self.rate, self.gain = audio, rate, gain
        self.buf, self.buf_fmt, self.pos = None, None, 0


class Player:
    """Mixes clips into up to two outputs ("me" = your headphones, "mic" = the virtual mic),
    each on its own thread. A new clip replaces the one playing (like Soundpad)."""

    BLOCK = 480

    def __init__(self, on_error=lambda msg: None):
        self.on_error = on_error
        self.lock = threading.Lock()
        self.voices = {"me": [], "mic": []}
        self.mic_name = None             # virtual mic playback device (None = nobody else hears)
        self.forward = None              # real mic to pass through into the virtual mic (cables only)
        self.listen = None               # speakers/headphones for "me" (None = Windows' default)
        self.vol = {"me": 1.0, "mic": 1.0}
        self.alive = True
        self.cache = {}
        self.fwd_q = collections.deque()
        self.fwd_frames = 0
        self.wake = {k: threading.Event() for k in self.voices}
        self.status = {"me": "", "mic": ""}
        for k in self.voices:
            threading.Thread(target=self._run, args=(k,), daemon=True).start()

    # -------------------------------------------------- control (any thread)
    def configure(self, mic_name, forward=None, vol_me=1.0, vol_mic=1.0, listen=None):
        with self.lock:
            self.mic_name, self.forward, self.listen = mic_name, forward, listen or None
            self.vol = {"me": vol_me, "mic": vol_mic}
        for e in self.wake.values():
            e.set()

    def load(self, path):
        st = os.stat(path)
        key = (os.path.normcase(os.path.abspath(path)), st.st_mtime, st.st_size)
        hit = self.cache.get(key)
        if hit is None:
            hit = decode_audio_file(path)
            if len(self.cache) > 40:
                self.cache.clear()
            self.cache[key] = hit
        return hit

    def play(self, path, to_me=True, to_mic=True, gain=1.0):
        audio, rate = self.load(path)
        with self.lock:
            for k, on in (("me", to_me), ("mic", to_mic and bool(self.mic_name))):
                self.voices[k] = [_Voice(audio, rate, gain)] if on else []
        for e in self.wake.values():
            e.set()

    def play_audio(self, audio, rate, to_me=True, to_mic=False):
        with self.lock:
            for k, on in (("me", to_me), ("mic", to_mic and bool(self.mic_name))):
                self.voices[k] = [_Voice(audio, rate, 1.0)] if on else []
        for e in self.wake.values():
            e.set()

    def stop(self):
        with self.lock:
            for k in self.voices:
                self.voices[k] = []

    @property
    def playing(self):
        with self.lock:
            return any(self.voices.values())

    def close(self):
        self.alive = False
        for e in self.wake.values():
            e.set()

    # -------------------------------------------------- output threads
    def _device_name(self, kind):
        if kind == "mic":
            return self.mic_name
        if self.listen:
            return self.listen
        now = time.monotonic()                          # follows Windows' current speakers / headphones
        if now - getattr(self, "_out_checked", 0) > 2:
            self._out_checked = now
            try:
                self._out_name = default_endpoint(0)[1] or None
            except Exception:
                self._out_name = getattr(self, "_out_name", None)
        return self._out_name

    def _run(self, kind):
        _ole32.CoInitializeEx(None, 0)
        pa_inst = new_pyaudio()
        stream = fmt = dev_name = None
        fwd_stream = fwd_name = None
        idle_since = None
        while self.alive:
            with self.lock:
                busy = bool(self.voices[kind])
                fwd_want = self.forward if kind == "mic" and self.mic_name else None
            # ---- mic pass-through (virtual cables only): keep it running all the time
            if fwd_want != fwd_name:
                if fwd_stream:
                    try:
                        fwd_stream.stop_stream()
                        fwd_stream.close()
                    except Exception:
                        pass
                fwd_stream, fwd_name = None, fwd_want
                self.fwd_q.clear()
                self.fwd_frames = 0
            if not busy and not fwd_want:
                if stream and idle_since and time.monotonic() - idle_since > 3:
                    # close when idle, so Windows doesn't see a silent stream "playing"
                    # (that would fill the replay buffer with silence)
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                    stream = fmt = dev_name = None
                if idle_since is None:
                    idle_since = time.monotonic()
                self.wake[kind].wait(0.25)
                self.wake[kind].clear()
                continue
            idle_since = None
            try:
                want = self._device_name(kind)
                if stream is None or want != dev_name:
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
                        stream = None
                    d = _pa_device(pa_inst, want) if want else None
                    if d is None:
                        raise RuntimeError(f"can't find the sound device \"{want}\" (restart the app if you "
                                           "just installed or plugged it in)")
                    rate, ch = int(d["defaultSampleRate"]), max(1, min(2, d["maxOutputChannels"]))
                    stream = pa_inst.open(format=pyaudio.paInt16, channels=ch, rate=rate, output=True,
                                          output_device_index=d["index"], frames_per_buffer=self.BLOCK)
                    fmt, dev_name = (rate, ch), want
                    self.status[kind] = ""
                if fwd_want and fwd_stream is None:
                    fwd_stream = self._open_forward(pa_inst, fwd_want, fmt)
                rate, ch = fmt
                out = np.zeros((self.BLOCK, ch), np.float32)
                with self.lock:
                    keep = []
                    for v in self.voices[kind]:
                        if v.buf is None or v.buf_fmt != fmt:
                            v.pos = int(v.pos * rate / v.buf_fmt[0]) if v.buf_fmt else 0
                            v.buf, v.buf_fmt = _convert(v.audio, v.rate, rate, ch), fmt
                        seg = v.buf[v.pos:v.pos + self.BLOCK]
                        out[:len(seg)] += seg * v.gain
                        v.pos += self.BLOCK
                        if v.pos < len(v.buf):
                            keep.append(v)
                    self.voices[kind] = keep
                    vol = self.vol[kind]
                out *= vol
                if fwd_stream is not None:
                    out += self._take_forward(ch)
                stream.write(np.clip(out, -32768, 32767).astype(np.int16).tobytes())
            except Exception as e:
                msg = f"Playback ({'your headphones' if kind == 'me' else 'virtual mic'}): {e}"
                if self.status[kind] != msg:
                    self.status[kind] = msg
                    self.on_error(msg)
                with self.lock:
                    self.voices[kind] = []
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
                stream = fmt = dev_name = None
                fwd_stream = fwd_name = None
                time.sleep(1.0)

    def _open_forward(self, pa_inst, name, fmt):
        d = _pa_device(pa_inst, name, output=False)
        if d is None:
            raise RuntimeError(f"can't find your microphone \"{name}\"")
        in_rate, in_ch = int(d["defaultSampleRate"]), max(1, min(2, d["maxInputChannels"]))
        out_rate = fmt[0]

        def cb(data, n, t, status):
            x = np.frombuffer(data, np.int16).reshape(-1, in_ch).astype(np.float32).mean(axis=1)
            if in_rate != out_rate and len(x) > 1:
                m = max(1, int(round(len(x) * out_rate / in_rate)))
                x = np.interp(np.linspace(0, len(x) - 1, m), np.arange(len(x)), x).astype(np.float32)
            self.fwd_q.append(x)
            self.fwd_frames += len(x)
            while self.fwd_frames > out_rate * 0.08 and self.fwd_q:     # never lag more than ~80 ms
                self.fwd_frames -= len(self.fwd_q.popleft())
            return (None, pyaudio.paContinue)
        s = pa_inst.open(format=pyaudio.paInt16, channels=in_ch, rate=in_rate, input=True,
                         input_device_index=d["index"], frames_per_buffer=self.BLOCK, stream_callback=cb)
        s.start_stream()
        return s

    def _take_forward(self, ch):
        need = self.BLOCK
        if self.fwd_frames < need:
            return np.zeros((need, ch), np.float32)
        parts, got = [], 0
        while got < need and self.fwd_q:
            x = self.fwd_q.popleft()
            take = x[:need - got]
            parts.append(take)
            got += len(take)
            self.fwd_frames -= len(x)
            if len(take) < len(x):
                rest = x[len(take):]
                self.fwd_q.appendleft(rest)
                self.fwd_frames += len(rest)
        y = np.concatenate(parts) if parts else np.zeros(0, np.float32)
        if len(y) < need:
            y = np.concatenate([y, np.zeros(need - len(y), np.float32)])
        return np.repeat(y[:, None], ch, axis=1)


def mic_sessions():
    """[(mic name, pid, exe, active?)] - which programs have used / are using each recording device."""
    def work():
        enum, coll, out = _mm_enum(), c_void_p(), []
        try:
            _vcall(enum, 3, (c_int, c_ulong, POINTER(c_void_p)), 1, 1, byref(coll))
            n = c_uint()
            _vcall(coll, 3, (POINTER(c_uint),), byref(n))
            for i in range(n.value):
                dev = c_void_p()
                _vcall(coll, 4, (c_uint, POINTER(c_void_p)), i, byref(dev))
                mgr, se = c_void_p(), c_void_p()
                try:
                    name = _mm_name(dev)
                    _vcall(dev, 3, (POINTER(GUID), c_ulong, c_void_p, POINTER(c_void_p)),
                           byref(_guid("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")), 0x17, None, byref(mgr))
                    _vcall(mgr, 5, (POINTER(c_void_p),), byref(se))
                    cnt = c_int()
                    _vcall(se, 3, (POINTER(c_int),), byref(cnt))
                    for j in range(cnt.value):
                        ctl, c2 = c_void_p(), c_void_p()
                        try:
                            _vcall(se, 4, (c_int, POINTER(c_void_p)), j, byref(ctl))
                            _vcall(ctl, 0, (POINTER(GUID), POINTER(c_void_p)),
                                   byref(_guid("{bfb7ff88-7239-4fc9-8fa2-07c950be9c6d}")), byref(c2))
                            st = c_int()
                            _vcall(c2, 3, (POINTER(c_int),), byref(st))
                            pid = c_ulong()
                            _vcall(c2, 14, (POINTER(c_ulong),), byref(pid))
                            if st.value != 2:                       # not "expired"
                                out.append((name, pid.value, st.value == 1))
                        except OSError:
                            pass
                        finally:
                            _release(c2)
                            _release(ctl)
                except OSError:
                    pass
                finally:
                    _release(se)
                    _release(mgr)
                    _release(dev)
        finally:
            _release(coll)
            _release(enum)
        return out
    names = {pid: exe for pid, _, exe in list_processes()}
    return [(dev, pid, names.get(pid, ""), active) for dev, pid, active in _in_com_thread(work)]


def record_device(name, seconds):
    """Record `seconds` from a recording device (used by "Test what others hear")."""
    _ole32.CoInitializeEx(None, 0)
    pa_inst = new_pyaudio()
    try:
        d = _pa_device(pa_inst, name, output=False)
        if d is None:
            raise RuntimeError(f"can't find \"{name}\"")
        rate, ch = int(d["defaultSampleRate"]), max(1, min(2, d["maxInputChannels"]))
        s = pa_inst.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                         input_device_index=d["index"], frames_per_buffer=1024)
        chunks = [s.read(1024, exception_on_overflow=False) for _ in range(int(rate * seconds / 1024))]
        s.close()
        return np.frombuffer(b"".join(chunks), np.int16).reshape(-1, ch), rate
    finally:
        end_pyaudio(pa_inst)


def authenticode_signer(path):
    """(signature valid?, signer name) using Windows' own check."""
    import subprocess
    env = dict(os.environ, SPR_FILE=path)
    ps = ("$s=Get-AuthenticodeSignature -LiteralPath $env:SPR_FILE;"
          "Write-Output $s.Status;Write-Output $s.SignerCertificate.Subject")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                       capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
    lines = (r.stdout or "").strip().splitlines()
    status = lines[0].strip() if lines else ""
    subject = lines[1].strip() if len(lines) > 1 else ""
    m = re.search(r"CN=([^,]+)", subject)
    return status == "Valid", (m.group(1).strip('" ') if m else subject)


def soundpad_sound_entries(xml):
    """[(path, title, combo or None)] for every sound in Soundpad's list."""
    out = []
    for tag in re.findall(r"<Sound\s[^>]*>", xml or ""):
        a = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        url = a.get("url", "")
        url = (url.replace("&amp;", "&").replace("&quot;", '"').replace("&apos;", "'")
               .replace("&lt;", "<").replace("&gt;", ">"))
        title = (a.get("title") or os.path.splitext(os.path.basename(url))[0]).replace("&amp;", "&")
        out.append((url, title, vk_to_combo(int(a.get("hotkeyKeyModifiers") or 0), int(a.get("hotkeyKey") or 0))))
    return out


def vk_to_combo(mods, vk):
    """Soundpad's (modifier bits, virtual key) -> "ctrl+alt+x" for the keyboard library."""
    if not vk:
        return None
    names = {v: k for k, v in _VK_NAMES.items() if k != "plus"}
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        key = chr(vk).lower()
    elif 0x70 <= vk <= 0x87:
        key = f"f{vk - 0x6F}"
    elif 0x60 <= vk <= 0x69:
        key = f"num {vk - 0x60}"
    elif vk in names:
        key = names[vk]
    else:
        ch = ctypes.windll.user32.MapVirtualKeyW(vk, 2) & 0xFFFF       # MAPVK_VK_TO_CHAR
        if not ch:
            return None
        key = chr(ch).lower()
        if key == "+":
            key = "plus"
    parts = [m for bit, m in ((2, "ctrl"), (1, "alt"), (4, "shift"), (8, "windows")) if mods & bit]
    return "+".join(parts + [key])


class AppNotRunning(Exception):
    pass


# ---------------------------------------------------------------- processes
class PROCESSENTRY32W(Structure):
    _fields_ = [("dwSize", c_ulong), ("cntUsage", c_ulong), ("th32ProcessID", c_ulong),
                ("th32DefaultHeapID", c_size_t), ("th32ModuleID", c_ulong), ("cntThreads", c_ulong),
                ("th32ParentProcessID", c_ulong), ("pcPriClassBase", c_long), ("dwFlags", c_ulong),
                ("szExeFile", c_wchar * 260)]


_k32.CreateToolhelp32Snapshot.restype = c_void_p
_k32.Process32FirstW.argtypes = _k32.Process32NextW.argtypes = [c_void_p, POINTER(PROCESSENTRY32W)]
_k32.CloseHandle.argtypes = [c_void_p]
_k32.OpenProcess.restype = c_void_p
_k32.GetExitCodeProcess.argtypes = [c_void_p, POINTER(c_ulong)]


def list_processes():
    """[(pid, parent_pid, exe_name)]"""
    snap = _k32.CreateToolhelp32Snapshot(2, 0)          # TH32CS_SNAPPROCESS
    out = []
    if not snap or snap == c_void_p(-1).value:
        return out
    try:
        e = PROCESSENTRY32W()
        e.dwSize = sizeof(e)
        ok = _k32.Process32FirstW(snap, byref(e))
        while ok:
            out.append((e.th32ProcessID, e.th32ParentProcessID, e.szExeFile))
            ok = _k32.Process32NextW(snap, byref(e))
    finally:
        _k32.CloseHandle(snap)
    return out


def find_app_root_pid(exe):
    """The top process of an app (e.g. the main Discord.exe, whose children play the audio)."""
    exe = (exe or "").lower()
    procs = [p for p in list_processes() if p[2].lower() == exe]
    pids = {p[0] for p in procs}
    roots = [p for p in procs if p[1] not in pids]
    if not roots:
        return None

    def family(root):        # biggest process tree wins if several copies are running
        tree, grew = {root}, True
        while grew:
            grew = False
            for pid, ppid, _ in procs:
                if ppid in tree and pid not in tree:
                    tree.add(pid)
                    grew = True
        return len(tree)
    return max((p[0] for p in roots), key=family)


def pid_alive(pid):
    h = _k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = c_ulong()
        return bool(_k32.GetExitCodeProcess(h, byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        _k32.CloseHandle(h)


_ENUMPROC = WINFUNCTYPE(c_int, c_void_p, c_void_p)
_u32.EnumWindows.argtypes = [_ENUMPROC, c_void_p]
_u32.IsWindowVisible.argtypes = [c_void_p]
_u32.GetWindowTextLengthW.argtypes = [c_void_p]
_u32.GetWindowThreadProcessId.argtypes = [c_void_p, POINTER(c_ulong)]
SKIP_APPS = {"explorer.exe", "textinputhost.exe", "applicationframehost.exe", "systemsettings.exe",
             "shellexperiencehost.exe", "searchhost.exe", "startmenuexperiencehost.exe",
             "lockapp.exe", "python.exe", "pythonw.exe"}


def list_window_apps():
    """Exe names of apps that have a visible window right now (for the 'record only' picker)."""
    pids = set()

    def cb(hwnd, _):
        if _u32.IsWindowVisible(hwnd) and _u32.GetWindowTextLengthW(hwnd) > 0:
            pid = c_ulong()
            _u32.GetWindowThreadProcessId(hwnd, byref(pid))
            pids.add(pid.value)
        return 1
    _u32.EnumWindows(_ENUMPROC(cb), None)
    me = os.path.basename(sys.executable).lower()
    names = {exe for pid, _, exe in list_processes() if pid in pids}
    return sorted((n for n in names if n.lower() not in SKIP_APPS and n.lower() != me), key=str.lower)


# ------------------------------------------------------ per-app audio capture
class WAVEFORMATEX(Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", c_ushort), ("nChannels", c_ushort), ("nSamplesPerSec", c_ulong),
                ("nAvgBytesPerSec", c_ulong), ("nBlockAlign", c_ushort), ("wBitsPerSample", c_ushort),
                ("cbSize", c_ushort)]


class _LOOPBACK_PARAMS(Structure):        # AUDIOCLIENT_ACTIVATION_PARAMS
    _fields_ = [("ActivationType", c_int), ("TargetProcessId", c_ulong), ("ProcessLoopbackMode", c_int)]


class _PROPVARIANT_BLOB(Structure):
    _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                ("cbSize", c_ulong), ("pBlobData", c_void_p)]


IID_IAudioClient = _guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
_HANDLER_IIDS = {bytes(_guid(s)) for s in ("00000000-0000-0000-C000-000000000046",    # IUnknown
                                           "94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90",    # IAgileObject
                                           "41D949AB-9862-444A-80F6-C261334DA5EB")}   # completion handler
_keep_alive = []     # COM callback objects Windows may still hold - never freed


class _CompletionHandler:
    QI = WINFUNCTYPE(c_long, c_void_p, POINTER(GUID), POINTER(c_void_p))
    REF = WINFUNCTYPE(c_ulong, c_void_p)
    ACT = WINFUNCTYPE(c_long, c_void_p, c_void_p)

    class VT(Structure):
        pass
    VT._fields_ = [("qi", QI), ("addref", REF), ("release", REF), ("done", ACT)]

    def __init__(self):
        self.done = threading.Event()

        def qi(this, riid, ppv):
            if bytes(riid.contents) in _HANDLER_IIDS:
                ppv[0] = this
                return 0
            ppv[0] = None
            return -2147467262                              # E_NOINTERFACE

        def completed(this, op):
            self.done.set()
            return 0
        self.vt = self.VT(self.QI(qi), self.REF(lambda this: 1), self.REF(lambda this: 1), self.ACT(completed))
        self.obj = (c_void_p * 1)(ctypes.cast(ctypes.pointer(self.vt), c_void_p))
        self.ptr = ctypes.cast(self.obj, c_void_p)
        _keep_alive.append(self)


def activate_process_loopback(pid, include):
    """IAudioClient that hears only one app's process tree (include) or everything but it."""
    params = _LOOPBACK_PARAMS(1, pid, 0 if include else 1)
    pv = _PROPVARIANT_BLOB(65, 0, 0, 0, sizeof(params), ctypes.cast(ctypes.pointer(params), c_void_p))
    handler = _CompletionHandler()
    op = c_void_p()
    fn = ctypes.WinDLL("Mmdevapi").ActivateAudioInterfaceAsync
    fn.restype = ctypes.HRESULT
    fn.argtypes = [c_wchar_p, POINTER(GUID), POINTER(_PROPVARIANT_BLOB), c_void_p, POINTER(c_void_p)]
    fn("VAD\\Process_Loopback", byref(IID_IAudioClient), byref(pv), handler.ptr, byref(op))
    try:
        if not handler.done.wait(5):
            raise TimeoutError("Windows didn't answer")
        hr, client = c_long(), c_void_p()
        _vcall(op, 3, (POINTER(c_long), POINTER(c_void_p)), byref(hr), byref(client))
    finally:
        _release(op)
    if hr.value < 0:
        raise OSError(f"needs Windows 10 (2004) or newer [0x{hr.value & 0xFFFFFFFF:08X}]")
    return client


class ProcessCapture:
    """Records one app (include=True) or everything except one app, on its own thread,
    handing 16-bit PCM bytes to on_data."""

    def __init__(self, pid, include, rate, channels, on_data):
        self.pid, self.include, self.rate, self.ch, self.on_data = pid, include, rate, channels, on_data
        self.error = None
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        if not self.ready.wait(8):
            self.stopping.set()
            raise RuntimeError(self.error or "timed out")
        if self.error:
            raise RuntimeError(self.error)

    @property
    def alive(self):
        return self.thread.is_alive() and not self.error

    def close(self):
        self.stopping.set()
        self.thread.join(2)

    def _run(self):
        _ole32.CoInitializeEx(None, 0)
        client = c_void_p()
        capture = c_void_p()
        evt = None
        try:
            client = activate_process_loopback(self.pid, self.include)
            ch, rate = self.ch, self.rate
            wfx = WAVEFORMATEX(1, ch, rate, rate * ch * 2, ch * 2, 16, 0)
            flags = 0x00020000 | 0x00040000 | 0x80000000 | 0x08000000   # loopback|event|autoconvert|src quality
            _vcall(client, 3, (c_int, c_ulong, c_longlong, c_longlong, POINTER(WAVEFORMATEX), c_void_p),
                   0, flags, 2_000_000, 0, byref(wfx), None)
            _k32.CreateEventW.restype = c_void_p
            evt = _k32.CreateEventW(None, False, False, None)
            _vcall(client, 13, (c_void_p,), evt)
            _vcall(client, 14, (POINTER(GUID), POINTER(c_void_p)), byref(IID_IAudioCaptureClient), byref(capture))
            _vcall(client, 10)                                            # Start
            self.ready.set()
            _k32.WaitForSingleObject.argtypes = [c_void_p, c_ulong]
            block = ch * 2
            while not self.stopping.is_set():
                _k32.WaitForSingleObject(evt, 200)
                while True:
                    n = c_uint32()
                    _vcall(capture, 5, (POINTER(c_uint32),), byref(n))
                    if not n.value:
                        break
                    data, frames, fl = c_void_p(), c_uint32(), c_ulong()
                    _vcall(capture, 3, (POINTER(c_void_p), POINTER(c_uint32), POINTER(c_ulong), c_void_p, c_void_p),
                           byref(data), byref(frames), byref(fl), None, None)
                    size = frames.value * block
                    chunk = bytes(size) if (fl.value & 2 or not data.value) else ctypes.string_at(data, size)
                    _vcall(capture, 4, (c_uint32,), frames)
                    if size:
                        self.on_data(chunk)
        except Exception as e:
            self.error = str(e) or e.__class__.__name__
        finally:
            self.ready.set()
            try:
                if client:
                    _vcall(client, 11)                                    # Stop
            except Exception:
                pass
            _release(capture)
            _release(client)
            if evt:
                _k32.CloseHandle(evt)


# ------------------------------------------------- decoding mp3 / m4a / ... files
AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".wma", ".flac", ".ogg", ".opus", ".mp4", ".aif", ".aiff")
MAX_IMPORT_SECONDS = 15 * 60
_MF_MAJOR = _guid("48eba18e-f8c9-4687-bf11-0a74c9f96a8f")
_MF_SUBTYPE = _guid("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
_MF_AUDIO = _guid("73647561-0000-0010-8000-00AA00389B71")
_MF_PCM = _guid("00000001-0000-0010-8000-00AA00389B71")
_MF_BITS = _guid("f2deb57f-40fa-4764-aa33-ed4f2d1ff669")
_MF_CHANNELS = _guid("37e48bf5-645e-4c5b-89de-ada9e29b696a")
_MF_RATE = _guid("5faeeae7-0290-4c31-9e8a-c534f68d9dba")


def decode_with_windows(path):
    """Decode any audio file Windows understands (Media Foundation) to 16-bit PCM."""
    _ole32.CoInitializeEx(None, 0)
    mfplat, mfrw = ctypes.WinDLL("mfplat"), ctypes.WinDLL("mfreadwrite")
    mfplat.MFStartup.restype = ctypes.HRESULT
    mfplat.MFStartup(0x20070, 0)
    reader = c_void_p()
    FIRST_AUDIO = 0xFFFFFFFD
    try:
        mfrw.MFCreateSourceReaderFromURL.argtypes = [c_wchar_p, c_void_p, POINTER(c_void_p)]
        mfrw.MFCreateSourceReaderFromURL.restype = c_long
        hr = mfrw.MFCreateSourceReaderFromURL(os.path.abspath(path), None, byref(reader))
        if hr < 0:
            raise ValueError("Windows can't read this file type" +
                             (" (for .ogg/.opus install 'Web Media Extensions' from the Microsoft Store)"
                              if path.lower().endswith((".ogg", ".opus")) else ""))
        _vcall(reader, 4, (c_ulong, c_int), 0xFFFFFFFE, 0)
        _vcall(reader, 4, (c_ulong, c_int), FIRST_AUDIO, 1)
        mt = c_void_p()
        mfplat.MFCreateMediaType.restype = ctypes.HRESULT
        mfplat.MFCreateMediaType(byref(mt))
        try:
            _vcall(mt, 24, (POINTER(GUID), POINTER(GUID)), byref(_MF_MAJOR), byref(_MF_AUDIO))
            _vcall(mt, 24, (POINTER(GUID), POINTER(GUID)), byref(_MF_SUBTYPE), byref(_MF_PCM))
            _vcall(mt, 21, (POINTER(GUID), c_uint32), byref(_MF_BITS), 16)
            _vcall(reader, 7, (c_ulong, c_void_p, c_void_p), FIRST_AUDIO, None, mt)
        finally:
            _release(mt)
        cur, ch, rate = c_void_p(), c_uint32(), c_uint32()
        _vcall(reader, 6, (c_ulong, POINTER(c_void_p)), FIRST_AUDIO, byref(cur))
        try:
            _vcall(cur, 7, (POINTER(GUID), POINTER(c_uint32)), byref(_MF_CHANNELS), byref(ch))
            _vcall(cur, 7, (POINTER(GUID), POINTER(c_uint32)), byref(_MF_RATE), byref(rate))
        finally:
            _release(cur)
        limit = MAX_IMPORT_SECONDS * rate.value * ch.value * 2
        parts, total = [], 0
        while True:
            idx, flags, ts, sample = c_ulong(), c_ulong(), c_longlong(), c_void_p()
            _vcall(reader, 9, (c_ulong, c_ulong, POINTER(c_ulong), POINTER(c_ulong), POINTER(c_longlong),
                               POINTER(c_void_p)), FIRST_AUDIO, 0, byref(idx), byref(flags), byref(ts), byref(sample))
            if sample:
                buf = c_void_p()
                try:
                    _vcall(sample, 41, (POINTER(c_void_p),), byref(buf))
                    p, mx, cl = c_void_p(), c_ulong(), c_ulong()
                    _vcall(buf, 3, (POINTER(c_void_p), POINTER(c_ulong), POINTER(c_ulong)), byref(p), byref(mx), byref(cl))
                    parts.append(ctypes.string_at(p, cl.value))
                    total += cl.value
                    _vcall(buf, 4)
                finally:
                    _release(buf)
                    _release(sample)
                if total > limit:
                    raise ValueError(f"longer than {MAX_IMPORT_SECONDS // 60} minutes")
            if flags.value & 2:                                           # end of stream
                break
    finally:
        _release(reader)
        mfplat.MFShutdown()
    data = b"".join(parts)
    n = ch.value
    data = data[:len(data) - len(data) % (2 * n)]
    return np.frombuffer(data, dtype=np.int16).reshape(-1, n).copy(), rate.value


def decode_audio_file(path):
    audio = rate = None
    if path.lower().endswith(".wav"):
        try:
            audio, rate = read_wav16(path)
        except Exception:
            audio = None
    if audio is None:
        audio, rate = decode_with_windows(path)
    if audio.shape[1] > 2:                                  # surround -> stereo
        mono = audio.astype(np.float32).mean(axis=1, keepdims=True)
        audio = np.repeat(mono, 2, axis=1).astype(np.int16)
    if len(audio) > MAX_IMPORT_SECONDS * rate:
        raise ValueError(f"longer than {MAX_IMPORT_SECONDS // 60} minutes")
    return audio, rate


def normalize_peak(audio, target=0.89, max_gain_db=20.0):
    """Scale so the loudest sample sits at about -1 dB."""
    if audio.size == 0:
        return audio
    peak = int(np.abs(audio.astype(np.int32)).max())
    if peak < 1:
        return audio
    g = min(10 ** (max_gain_db / 20), target * 32767 / peak)
    return np.clip(audio.astype(np.float32) * g, -32768, 32767).astype(np.int16)


def clean_title(s):
    s = "".join(ch for ch in s if ch not in '<>:"/\\|?*' and ord(ch) >= 32)
    return s.strip().strip(".").strip()[:100]


def unique_clip_path(folder, title, ext=".wav"):
    path, n = os.path.join(folder, title + ext), 2
    while os.path.exists(path):
        path, n = os.path.join(folder, f"{title} ({n}){ext}"), n + 1
    return path


# ------------------------------------------------------------- drag & drop
_WNDPROC = WINFUNCTYPE(c_ssize_t, c_void_p, c_uint, c_size_t, c_ssize_t)
_u32.SetWindowLongPtrW.restype = c_void_p
_u32.SetWindowLongPtrW.argtypes = [c_void_p, c_int, c_void_p]
_u32.CallWindowProcW.restype = c_ssize_t
_u32.CallWindowProcW.argtypes = [c_void_p, c_void_p, c_uint, c_size_t, c_ssize_t]
_sh32.DragQueryFileW.argtypes = [c_void_p, c_uint, c_wchar_p, c_uint]
_sh32.DragQueryFileW.restype = c_uint
_sh32.DragFinish.argtypes = [c_void_p]
_sh32.DragAcceptFiles.argtypes = [c_void_p, c_int]


def enable_file_drop(tk_window, on_files):
    """Let files be dragged from Explorer onto a Tk window; on_files(list_of_paths) runs on the Tk thread."""
    tk_window.update_idletasks()
    _u32.GetParent.argtypes = [c_void_p]
    _u32.GetParent.restype = c_void_p
    hwnd = _u32.GetParent(c_void_p(tk_window.winfo_id()))
    try:   # also allow drops when the app runs as administrator
        _u32.ChangeWindowMessageFilterEx.argtypes = [c_void_p, c_uint, c_ulong, c_void_p]
        for msg in (0x233, 0x4A, 0x49):
            _u32.ChangeWindowMessageFilterEx(hwnd, msg, 1, None)
    except Exception:
        pass
    old = None

    def proc(h, msg, wp, lp):
        if msg == 0x233:                                            # WM_DROPFILES
            try:
                hdrop = c_void_p(wp)
                paths = []
                for i in range(_sh32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)):
                    n = _sh32.DragQueryFileW(hdrop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(n + 1)
                    _sh32.DragQueryFileW(hdrop, i, buf, n + 1)
                    paths.append(buf.value)
                _sh32.DragFinish(hdrop)
                on_files(paths)
            except Exception as e:
                print("drop failed:", e)
            return 0
        return _u32.CallWindowProcW(old, h, msg, wp, lp)
    cb = _WNDPROC(proc)
    _keep_alive.append(cb)
    old = _u32.SetWindowLongPtrW(hwnd, -4, ctypes.cast(cb, c_void_p))   # GWLP_WNDPROC
    _sh32.DragAcceptFiles(hwnd, 1)
    return hwnd


# ---------------------------------------------------- saved notification / autostart / recycle
CHIME_SECONDS = 0.22
_chimes = {}


def _chime_wav(ok):
    rate = 44100
    notes = [(988, 0.07), (1319, 0.15)] if ok else [(330, 0.09), (262, 0.13)]
    parts = []
    for f, d in notes:
        t = np.arange(int(rate * d)) / rate
        env = np.minimum(1, t / 0.005) * np.exp(-t * 18)
        parts.append(np.sin(2 * np.pi * f * t) * env)
    audio = (np.concatenate(parts) * 0.22 * 32767).astype("<i2")
    data = audio.tobytes()
    head = (b"RIFF" + (36 + len(data)).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
            + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little")
            + (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
            + b"data" + len(data).to_bytes(4, "little"))
    return ctypes.create_string_buffer(head + data)


def play_chime(ok=True):
    """Short two-note chime (rising = saved, falling = nothing saved). Never blocks."""
    try:
        if ok not in _chimes:
            _chimes[ok] = _chime_wav(ok)          # kept alive: Windows plays it asynchronously
        ctypes.windll.winmm.PlaySoundW(ctypes.cast(_chimes[ok], ctypes.c_wchar_p), None,
                                       0x0004 | 0x0001 | 0x0002)      # SND_MEMORY | SND_ASYNC | SND_NODEFAULT
    except Exception as e:
        print("chime failed:", e)


class SavedToast:
    """Little always-on-top box in the bottom-right corner. It never takes focus from the game
    and clicks go straight through it. Hides itself after a few seconds."""

    SECONDS = 3.5

    def __init__(self, root):
        self.root, self.win, self.job = root, None, None

    def _build(self):
        w = self.win = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.configure(bg=C["accent"])
        inner = tk.Frame(w, bg=C["panel"], padx=16, pady=10)
        inner.pack(padx=(4, 0), pady=0, fill="both", expand=True)       # red strip on the left
        self.head = tk.Label(inner, bg=C["panel"], font=("Segoe UI", 12, "bold"), anchor="w")
        self.head.pack(fill="x")
        self.line = tk.Label(inner, bg=C["panel"], fg=C["fg"], font=("Segoe UI", 10), anchor="w")
        self.line.pack(fill="x")
        self.key = tk.Label(inner, bg=C["panel"], fg=C["accent_hi"], font=("Segoe UI", 13, "bold"), anchor="w")
        self.key.pack(fill="x", pady=(2, 0))
        self.extra = tk.Label(inner, bg=C["panel"], fg=C["orange"], font=("Segoe UI", 9), anchor="w")
        self.extra.pack(fill="x")
        w.update_idletasks()
        self.hwnd = c_void_p(int(w.wm_frame(), 16))
        _u32.GetWindowLongPtrW.restype, _u32.GetWindowLongPtrW.argtypes = c_ssize_t, [c_void_p, c_int]
        _u32.SetWindowLongPtrW.argtypes = [c_void_p, c_int, c_void_p]
        ex = _u32.GetWindowLongPtrW(self.hwnd, -20)                     # GWL_EXSTYLE
        ex |= 0x08000000 | 0x80 | 0x8 | 0x20 | 0x80000                 # NOACTIVATE TOOLWINDOW TOPMOST TRANSPARENT LAYERED
        _u32.SetWindowLongPtrW(self.hwnd, -20, c_void_p(ex))
        _u32.SetLayeredWindowAttributes.argtypes = [c_void_p, c_uint32, c_ubyte, c_uint32]
        _u32.SetLayeredWindowAttributes(self.hwnd, 0, 240, 2)          # LWA_ALPHA
        _u32.SetWindowPos.argtypes = [c_void_p, c_void_p, c_int, c_int, c_int, c_int, c_uint]
        _u32.ShowWindow.argtypes = [c_void_p, c_int]

    def show(self, head, line, key, extra, color):
        try:
            if self.win is None:
                self._build()
            self.head.config(text=head, fg=color)
            self.line.config(text=line)
            for lbl, txt in ((self.key, key), (self.extra, extra)):
                lbl.config(text=txt)
                if txt:
                    lbl.pack(fill="x")
                else:
                    lbl.pack_forget()
            self.win.update_idletasks()
            w = max(300, self.win.winfo_reqwidth())
            h = self.win.winfo_reqheight()
            area = _RECT()
            _u32.SystemParametersInfoW(0x30, 0, byref(area), 0)          # SPI_GETWORKAREA (above the taskbar)
            x, y = area.right - w - 16, area.bottom - h - 16
            self.win.geometry(f"{w}x{h}+{x}+{y}")
            self.win.update_idletasks()
            _u32.ShowWindow(self.hwnd, 4)                               # SW_SHOWNOACTIVATE
            _u32.SetWindowPos(self.hwnd, c_void_p(-1), x, y, w, h, 0x10 | 0x40)   # TOPMOST, NOACTIVATE|SHOW
            self.win.update_idletasks()
            if self.job:
                self.root.after_cancel(self.job)
            self.job = self.root.after(int(self.SECONDS * 1000), self.hide)
        except Exception as e:
            print("toast failed:", e)

    def hide(self):
        self.job = None
        if self.win is not None:
            _u32.ShowWindow(self.hwnd, 0)


class _RECT(Structure):
    _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "Soundpad Recorder"


def autostart_command():
    return f'"{sys.executable}" --tray'


def get_autostart():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except OSError:
        return None


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


class _SHFILEOPSTRUCTW(Structure):
    _fields_ = [("hwnd", c_void_p), ("wFunc", c_uint), ("pFrom", c_void_p), ("pTo", c_void_p),
                ("fFlags", c_ushort), ("fAnyOperationsAborted", c_int), ("hNameMappings", c_void_p),
                ("lpszProgressTitle", c_wchar_p)]


def move_to_recycle_bin(path):
    """Send a file to the Recycle Bin (no dialogs). Returns True if it's gone from its folder."""
    buf = ctypes.create_unicode_buffer(os.path.abspath(path) + "\0")   # list ends with two NULs
    op = _SHFILEOPSTRUCTW()
    op.wFunc = 3                                                        # FO_DELETE
    op.pFrom = ctypes.cast(buf, c_void_p)
    op.fFlags = 0x40 | 0x10 | 0x4 | 0x400                               # ALLOWUNDO NOCONFIRMATION SILENT NOERRORUI
    _sh32.SHFileOperationW.argtypes = [POINTER(_SHFILEOPSTRUCTW)]
    rc = _sh32.SHFileOperationW(byref(op))
    return rc == 0 and not op.fAnyOperationsAborted and not os.path.exists(path)


# ---------------------------------------------------------------- tray icon
TRAY_CLASS = "SoundpadRecorderTray"
WM_TRAY = 0x8001          # WM_APP + 1: icon clicked
WM_TRAY_SHOW = 0x8002     # WM_APP + 2: "show yourself" (sent by a second copy of the app)


class NOTIFYICONDATAW(Structure):
    _fields_ = [("cbSize", c_ulong), ("hWnd", c_void_p), ("uID", c_uint), ("uFlags", c_uint),
                ("uCallbackMessage", c_uint), ("hIcon", c_void_p), ("szTip", c_wchar * 128),
                ("dwState", c_ulong), ("dwStateMask", c_ulong), ("szInfo", c_wchar * 256),
                ("uVersion", c_uint), ("szInfoTitle", c_wchar * 64), ("dwInfoFlags", c_ulong),
                ("guidItem", GUID), ("hBalloonIcon", c_void_p)]


class WNDCLASSW(Structure):
    _fields_ = [("style", c_uint), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", c_int), ("cbWndExtra", c_int),
                ("hInstance", c_void_p), ("hIcon", c_void_p), ("hCursor", c_void_p), ("hbrBackground", c_void_p),
                ("lpszMenuName", c_wchar_p), ("lpszClassName", c_wchar_p)]


class _MSG(Structure):
    _fields_ = [("hwnd", c_void_p), ("message", c_uint), ("wParam", c_size_t), ("lParam", c_ssize_t),
                ("time", c_ulong), ("x", c_long), ("y", c_long)]


class _POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


def _tray_icon_file():
    """Write the embedded logo as a .ico (PNG inside) so Windows can load it."""
    import base64
    import struct
    png = base64.b64decode(ICON_PNG_32)
    ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32, len(png), 22) + png
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "tray.ico")
    with open(path, "wb") as f:
        f.write(ico)
    return path


class TrayIcon:
    """Notification-area icon with Open / Quit, running its own little Windows message loop."""

    def __init__(self, tooltip, on_open, on_quit):
        self.tooltip, self.on_open, self.on_quit = tooltip, on_open, on_quit
        self.hwnd = None
        self.success = False
        self.ready = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        self.ready.wait(3)

    def _nid(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = sizeof(nid)
        nid.hWnd = self.hwnd
        nid.uID = 1
        return nid

    def _add(self):
        nid = self._nid()
        nid.uFlags = 1 | 2 | 4                             # message | icon | tip
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.hicon
        nid.szTip = self.tooltip[:127]
        return _sh32.Shell_NotifyIconW(0, byref(nid))       # NIM_ADD

    def _menu(self):
        m = _u32.CreatePopupMenu()
        _u32.AppendMenuW(m, 0, 1, f"Open {APP_NAME}")
        _u32.AppendMenuW(m, 0x800, 0, None)                  # separator
        _u32.AppendMenuW(m, 0, 2, "Quit (hotkeys stop working)")
        _u32.SetMenuDefaultItem(m, 1, 0)
        pt = _POINT()
        _u32.GetCursorPos(byref(pt))
        _u32.SetForegroundWindow(self.hwnd)
        cmd = _u32.TrackPopupMenu(m, 0x100 | 0x2, pt.x, pt.y, 0, self.hwnd, None)   # RETURNCMD|RIGHTBUTTON
        _u32.PostMessageW(self.hwnd, 0, 0, 0)
        _u32.DestroyMenu(m)
        if cmd == 1:
            self.on_open()
        elif cmd == 2:
            self.on_quit()

    def _run(self):
        try:
            for name, args, res in [
                    ("DefWindowProcW", [c_void_p, c_uint, c_size_t, c_ssize_t], c_ssize_t),
                    ("CreateWindowExW", [c_ulong, c_wchar_p, c_wchar_p, c_ulong, c_int, c_int, c_int, c_int,
                                         c_void_p, c_void_p, c_void_p, c_void_p], c_void_p),
                    ("LoadImageW", [c_void_p, c_wchar_p, c_uint, c_int, c_int, c_uint], c_void_p),
                    ("CreatePopupMenu", [], c_void_p),
                    ("AppendMenuW", [c_void_p, c_uint, c_size_t, c_wchar_p], c_int),
                    ("SetMenuDefaultItem", [c_void_p, c_uint, c_uint], c_int),
                    ("TrackPopupMenu", [c_void_p, c_uint, c_int, c_int, c_int, c_void_p, c_void_p], c_int),
                    ("DestroyMenu", [c_void_p], c_int), ("SetForegroundWindow", [c_void_p], c_int),
                    ("PostMessageW", [c_void_p, c_uint, c_size_t, c_ssize_t], c_int),
                    ("GetMessageW", [POINTER(_MSG), c_void_p, c_uint, c_uint], c_int),
                    ("TranslateMessage", [POINTER(_MSG)], c_int),
                    ("DispatchMessageW", [POINTER(_MSG)], c_ssize_t),
                    ("DestroyWindow", [c_void_p], c_int), ("RegisterWindowMessageW", [c_wchar_p], c_uint),
                    ("RegisterClassW", [POINTER(WNDCLASSW)], c_ushort), ("GetSystemMetrics", [c_int], c_int)]:
                f = getattr(_u32, name)
                f.argtypes, f.restype = args, res
            _sh32.Shell_NotifyIconW.argtypes = [c_ulong, POINTER(NOTIFYICONDATAW)]
            taskbar_created = _u32.RegisterWindowMessageW("TaskbarCreated")

            def proc(h, msg, wp, lp):
                try:
                    if msg == WM_TRAY:
                        if lp in (0x202, 0x203):                     # left click / double click
                            self.on_open()
                        elif lp == 0x205:                            # right click
                            self._menu()
                        return 0
                    if msg == WM_TRAY_SHOW:
                        self.on_open()
                        return 0
                    if msg == taskbar_created:                       # Explorer restarted
                        self._add()
                        return 0
                    if msg == 0x0002:                                # WM_DESTROY
                        _sh32.Shell_NotifyIconW(2, byref(self._nid()))
                        _u32.PostQuitMessage(0)
                        return 0
                except Exception as e:
                    print("tray:", e)
                return _u32.DefWindowProcW(h, msg, wp, lp)
            self._proc = _WNDPROC(proc)
            _keep_alive.append(self._proc)
            _k32.GetModuleHandleW.restype = c_void_p
            hinst = _k32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.lpfnWndProc = self._proc
            wc.hInstance = hinst
            wc.lpszClassName = TRAY_CLASS
            _u32.RegisterClassW(byref(wc))
            self.hwnd = _u32.CreateWindowExW(0, TRAY_CLASS, TRAY_CLASS, 0, 0, 0, 0, 0, None, None, hinst, None)
            size = _u32.GetSystemMetrics(49) or 16                      # SM_CXSMICON
            self.hicon = _u32.LoadImageW(None, _tray_icon_file(), 1, size, size, 0x10)   # LR_LOADFROMFILE
            if not self.hicon:
                _u32.LoadIconW.restype = c_void_p
                self.hicon = _u32.LoadIconW(None, c_void_p(32512))
            self.success = bool(self.hwnd and self._add())
            self.ready.set()
            msg = _MSG()
            while _u32.GetMessageW(byref(msg), None, 0, 0) > 0:
                _u32.TranslateMessage(byref(msg))
                _u32.DispatchMessageW(byref(msg))
        except Exception as e:
            print("tray failed:", e)
        finally:
            self.success = False             # loop ended (or never started): no icon any more
            self.ready.set()

    @property
    def working(self):
        return self.success

    def close(self):
        if self.hwnd:
            _u32.PostMessageW(self.hwnd, 0x0010, 0, 0)               # WM_CLOSE -> destroy -> icon removed


def signal_running_copy():
    """Ask an already-running copy (maybe hidden in the tray) to show its window."""
    _u32.FindWindowW.restype = c_void_p
    _u32.FindWindowW.argtypes = [c_wchar_p, c_wchar_p]
    h = _u32.FindWindowW(TRAY_CLASS, None)
    if h:
        _u32.PostMessageW.argtypes = [c_void_p, c_uint, c_size_t, c_ssize_t]
        return bool(_u32.PostMessageW(h, WM_TRAY_SHOW, 0, 0))
    return False


# ---- embedded app icon (generated from logo; used for window + taskbar) ----
ICON_PNG_32 = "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"
ICON_PNG_64 = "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"


if __name__ == "__main__":
    main()
