"""
Soundpad Recorder  (instant-replay mode)
----------------------------------------
Always listens to whatever your PC is playing (WASAPI loopback) into a rolling
buffer. Press a hotkey to SAVE THE LAST N SECONDS:
  F9  -> last 5 seconds
  F10 -> last 10 seconds
The clip is saved as .wav, added to Soundpad, and bound to the next free hotkey
(Ctrl+Alt+1, 2, ...) that plays it through Soundpad (speakers + mic).

Plays through Soundpad (Steam version, via its remote-control pipe), or straight into the mic
with its own add-on (Settings -> Playback).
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
VERSION = "1.25"          # bump this before running make_update.py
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
    "auto_normalize": False,         # level every new clip to about -1 dB peak
    "rec_source": "all",             # "all" | "only" (one app) | "except" (all but one app)
    "rec_app": "",                   # e.g. "Discord.exe"
    "rec_device": "",                # speaker to record ("" = follow Windows' default speaker)
    "close_to_tray": True,           # X hides to the tray; hotkeys keep working
    "notify_popup": True,            # small "Clip saved - hotkey ..." box in the corner
    "notify_sound": True,            # short chime when a clip is saved
    "play_on_mic": True,             # send to Soundpad's mic output (others hear it)
    "play_on_speakers": True,        # also hear it yourself
    "hotkey_pool": [f"ctrl+alt+{k}" for k in "1234567890qwertyuiopasdfghjklzxcvbnm"],   # for new clips
    "pool_mode": "rule",             # where hotkey_pool comes from: "rule" | "block" (recorded keys)
    "pool_mods": "ctrl+alt",         # the rule: keys to hold ...
    "pool_hold": [],                 # ... as set in the two boxes (hold_boxes)
    "pool_keys": "both",             # ... and what comes after (KEY_SETS)
    "pool_block": [],                # the recorded keys
    "play_via": "soundpad",          # "soundpad" | "mic" (our own add-on on the mic, no Soundpad needed)
    "fx_mic": "",                    # the mic it's on: Windows' device id ...
    "fx_mic_name": "",               # ... and name
    "hear_on": "",                   # speaker you hear clips on ("" = Windows' default), "mic" only
    "hear_vol": 100,                 # how loud you hear them, %
    "send_vol": 100,                 # how loud others hear them, %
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
_PA_LOCK = threading.Lock()      # PyAudio start / terminate aren't thread-safe
_pa_open = 0


def new_pyaudio():
    """A PyAudio instance. Its device list is only fresh when no other instance is open."""
    global _pa_open
    with _PA_LOCK:
        pa = pyaudio.PyAudio()
        _pa_open += 1
        return pa


def end_pyaudio(pa):
    global _pa_open
    with _PA_LOCK:
        _pa_open -= 1
        pa.terminate()


class ReplayBuffer:
    """Continuously captures an output device (Windows' default, or the one picked in
    Settings) into a time-stamped ring buffer.

    Must be driven from a single thread with COM initialised (see App.audio_worker).
    Note: Windows only delivers loopback audio while something is playing, so
    silent gaps are skipped - "last 10 s" means the last 10 s that had sound.
    """

    def __init__(self, keep_seconds, source_fn=lambda: ("all", ""), device_fn=lambda: ""):
        self.keep = keep_seconds
        self.device_fn = device_fn          # -> speaker picked in Settings ("" = Windows' default)
        self.want = None                    # speaker the running capture was started for
        self.source_fn = source_fn          # -> (mode, app exe): mode "all" | "only" | "except"
        self.active = None                  # source the running capture was started with
        self.proc = None                    # ProcessCapture when recording one app / all but one
        self.target_pid = None
        self.waiting = False                # "only" mode, app not running yet
        self.mute_until = 0.0               # drop audio until then (our own chime)
        self.peak = (0.0, 0)                # (time, loudest sample) of the newest audio, for the meter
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
        if data:
            x = np.frombuffer(data, dtype=np.int16)
            self.peak = (now, max(int(x.max()), -int(x.min())))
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
        picked, self.want = self.device_fn(), self.wanted_device()
        self.pa = new_pyaudio()
        dev = next((d for d in self.pa.get_loopback_device_info_generator()
                    if self.want and d["name"].replace(" [Loopback]", "") == self.want), None)
        if dev is None:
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
        if picked and picked != self.dev_name:
            note += "  (your picked speaker isn't connected)"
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

    def wanted_device(self):
        """Name of the speaker to record: the picked one while it's connected, else Windows'
        default. Asks Windows directly - PyAudio's device list is frozen while we capture."""
        try:
            picked = self.device_fn()
            if picked and picked in output_devices():
                return picked
            return default_output()
        except Exception as e:
            print("speaker check:", e)
            return ""

    def default_device_changed(self):
        want = self.wanted_device()
        if not want or want == self.want:
            return False
        # someone else (the clip editor's player) keeps the old device list alive: wait for it
        return _pa_open <= (1 if self.pa else 0)

    def level(self):
        """How loud the PC is right now, 0..1 on a dB scale (0 = nothing playing)."""
        t, peak = self.peak
        if peak < 33 or time.monotonic() - t > 0.3:      # -60 dB / Windows stopped sending audio
            return 0.0
        return min(1.0, 1 + 20 * float(np.log10(peak / 32768)) / 60)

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
        lost_dir = None
        try:
            os.makedirs(self.st["save_dir"], exist_ok=True)
        except OSError:                          # e.g. the drive is unplugged: still open
            lost_dir, self.st["save_dir"] = self.st["save_dir"], DEFAULTS["save_dir"]
            os.makedirs(self.st["save_dir"], exist_ok=True)
        self.soundpad = Soundpad()
        self.mic_player = MicPlayer(self.st, self.soundpad, lambda e: self.set_status(e, "orange"))
        self.ui_q = queue.Queue()
        self.hotkey_handles = []
        self.buffer = None
        self._closing = False
        self.meta = {}             # path -> (mtime, (seconds, added)) for the Length / Added columns
        self.sp_keys = []          # [(label, {key ids})] hotkeys Soundpad itself uses

        try:  # own taskbar identity, so Windows shows our icon rather than Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SoundpadRecorder.App")
        except Exception:
            pass
        self.root = tk.Tk()
        self.root.withdraw()                  # shown by show_ready once it's drawn
        self.root.title(f"{APP_NAME}  v{VERSION}")
        apply_dark_theme(self.root)
        try:  # icon embedded in this file, so updates can change it too
            self._icons = [tk.PhotoImage(data=ICON_PNG_64), tk.PhotoImage(data=ICON_PNG_32)]
            self.root.iconphoto(True, *self._icons)
        except Exception:
            pass
        k = self.root.ui_scale
        self.root.geometry(f"{min(int(940 * k), self.root.winfo_screenwidth())}x"
                           f"{min(int(520 * k), self.root.winfo_screenheight() - 80)}")
        self.root.minsize(int(640 * k), int(340 * k))
        self.build_ui()

        # All WASAPI work happens on one thread that has COM initialised,
        # otherwise PortAudio fails with "-9999 Unanticipated host error".
        self.audio_q = queue.Queue()
        self.audio_thread = threading.Thread(target=self.audio_worker, daemon=True)
        self.audio_thread.start()

        self.register_hotkeys()
        self.refresh_list()
        self.root.after(100, self.pump)
        self.root.after(100, self.update_meter)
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
        threading.Thread(target=self.ensure_soundpad, daemon=True).start()
        if not self.st.get("seen_help"):
            self.root.after(400, self.show_help)
        if os.environ.get("SPR_UPDATED"):
            self.set_status(f"Updated to v{VERSION} ✓", "green")
        if lost_dir:
            self.root.after(700, lambda: messagebox.showwarning(APP_NAME, (
                f"Your clips folder can't be reached:\n{lost_dir}\n\n"
                f"New clips go to this folder for now:\n{self.st['save_dir']}\n\n"
                "If the drive is just unplugged, plug it back in and choose the folder again in Settings.")))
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
            self.root.after(500, lambda: None if self.tray and self.tray.working else show_ready(self.root))
        else:
            self.root.after(1, lambda: show_ready(self.root))
        if self.st.get("auto_update_check", True) and getattr(sys, "frozen", False):
            self.root.after(3000, lambda: self.check_online(silent=True))

    @property
    def direct(self):
        """True when clips play straight into the mic instead of through Soundpad."""
        return self.st.get("play_via") == "mic"

    @property
    def sp(self):
        """Whatever plays the clips: Soundpad, or our own player with the same methods."""
        return self.mic_player if self.direct else self.soundpad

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
                  font=(UI_HEAD, 13, "bold")).pack(anchor="w", padx=18, pady=(14, 6))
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
        show_ready(win)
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
                     font=(UI_FONT, 10, "bold")).pack(side="left", padx=(8, 12))
            self.install_btn = ttk.Button(b, text="Install now", style="Banner.Accent.TButton",
                                          command=lambda: self.install_online(ver, url))
            self.install_btn.pack(side="left")
        else:
            tk.Label(b, text=f"⬆  v{ver} is available - this one needs a full download", bg=C["banner_bg"], fg=C["banner_fg"],
                     font=(UI_FONT, 10, "bold")).pack(side="left", padx=(8, 12))
            ttk.Button(b, text="Download", style="Banner.Accent.TButton", command=lambda: webbrowser.open(page)).pack(side="left")
        ttk.Button(b, text="What's new", style="Banner.TButton", command=lambda: webbrowser.open(page)).pack(side="left", padx=4)
        ttk.Button(b, text="Later", style="Banner.TButton", command=b.pack_forget).pack(side="right", padx=8)
        b.pack(fill="x", padx=12, pady=(0, 8), before=self.mid)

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
        m.add_separator()
        m.add_command(label="Back up everything...", command=self.backup_dialog)
        m.add_command(label="Restore from backup...", command=self.restore_dialog)
        m.add_separator()
        m.add_command(label="Check for updates online", command=lambda: self.check_online(silent=False))
        m.add_command(label="Install update from file...", command=self.install_update_dialog)
        m.add_separator()
        m.add_command(label="Create desktop shortcut", command=self.create_desktop_shortcut)
        m.add_command(label="Open project page", command=lambda: __import__("webbrowser").open(
            f"https://github.com/{GITHUB_REPO}"))
        PopupMenu(m, button.winfo_rootx() + button.winfo_width(), button.winfo_rooty() + button.winfo_height() + 4,
                  right=True)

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
        if self.direct or self.sp.alive():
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
            f"  {keyname(s['stop_all_key'])}  =  stop the clip that's playing\n\n"
            "Right-click a clip to play, edit (trim / volume / fades), rename, change its hotkey or delete it. "
            "Shift/Ctrl+click (or Ctrl+A) to select several and delete them at once.\n\n"
            "Got sound files already? Drag them (or a folder) onto the window.\n"
            "Right-click also has Volume, Tags, and Share with friends: that makes one file "
            "your friend drags onto their app.\n"
            "Closing the window keeps the app in the tray so hotkeys still work.\n\n"
            "Want a desktop shortcut? More ▾ → Create desktop shortcut.\n\n"
            "Each saved clip is added to the list automatically and gets its own "
            "hotkey (Ctrl+Alt+1, Ctrl+Alt+2, ...). Press it to play the clip through "
            "your mic in Discord / games.\n\n"
            + ("Clips play straight into your mic (Settings → Playback).\n" if self.direct else
               "Needs: Soundpad (Steam) running, and Soundpad set up as your mic as usual.\n") +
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
                                   lambda: (self.st.get("rec_source", "all"), self.st.get("rec_app", "")),
                                   lambda: self.st.get("rec_device", ""))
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
        top = ttk.Frame(self.root, padding=(12, 10, 12, 8))
        top.pack(fill="x")
        self.status = tk.StringVar(value="Starting...")
        self.listen = tk.StringVar(value="")
        self.sp_status = tk.StringVar(value="Soundpad: checking...")
        ttk.Button(top, text="Help", command=self.show_help).pack(side="right")
        more = ttk.Button(top, text="More ▾")
        more.config(command=lambda: self.more_menu(more))
        more.pack(side="right", padx=6)
        ttk.Button(top, text="Settings", command=self.change_keys).pack(side="right")
        self.status_lbl = tk.Label(top, textvariable=self.status, font=(UI_HEAD, 14, "bold"),
                                   bg=C["bg"], fg=C["fg"])
        self.status_lbl.pack(side="left")

        self.banner = tk.Frame(self.root, bg=C["banner_bg"], pady=5)   # shown when an update exists
        # what it's recording, and the keys for it
        mid = self.mid = ttk.Frame(self.root, style="CardIn.TFrame")
        mid.pack(fill="x", padx=12)
        card = ttk.Frame(mid, style="Card.TFrame", padding=(14, 9))
        card.pack(fill="x")
        line = ttk.Frame(card, style="CardIn.TFrame")
        line.pack(fill="x")
        self.sp_lbl = ttk.Label(line, textvariable=self.sp_status, style="Card.TLabel", foreground=C["muted"])
        self.sp_lbl.pack(side="right")
        self.listen_lbl = tk.Label(line, textvariable=self.listen, fg=C["green"], bg=C["panel"])
        self.listen_lbl.pack(side="left")
        px = self.root.winfo_fpixels("1i") / 96             # display scaling
        self.meter_w, self.meter_h = int(130 * px), int(8 * px)
        self.meter = tk.Canvas(line, width=self.meter_w, height=self.meter_h, bg=C["bg"],
                               highlightthickness=0, bd=0)
        self.meter.pack(side="left", padx=(10, 6))
        self.meter_bar = self.meter.create_rectangle(0, 0, 0, self.meter_h, fill=C["green"], width=0)
        self.meter_txt = tk.Label(line, fg=C["muted"], bg=C["panel"])
        self.meter_txt.pack(side="left")
        self.meter_val, self.meter_heard = 0.0, time.monotonic()
        self.keys_row = ttk.Frame(card, style="CardIn.TFrame")
        self.keys_row.pack(fill="x", pady=(7, 0))
        self.update_keys_label()

        find = ttk.Frame(self.root, padding=(12, 14, 12, 0))
        find.pack(fill="x")
        ttk.Button(find, text="Import audio...", command=self.import_dialog).pack(side="right")
        ttk.Label(find, text="Your clips", font=(UI_HEAD, 12, "bold")).pack(side="left", padx=(0, 14))
        ttk.Label(find, text="🔍", foreground=C["muted"]).pack(side="left")
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(find, textvariable=self.search, width=26)
        self.search_entry.pack(side="left", padx=(4, 6))
        self.search.trace_add("write", lambda *a: self.refresh_list(keep_selection=True))
        self.search_entry.bind("<Escape>", lambda e: self.search.set(""))
        self.count_lbl = ttk.Label(find, foreground=C["muted"])
        self.count_lbl.pack(side="left")
        self.drag_lbl = ttk.Label(find, foreground=C["muted"], text="Drag audio files here, or")
        self.find_row = find
        self.tag_filter = tk.StringVar(value=self.ALL_CLIPS)          # shown once a clip has a tag
        self.tag_box = ttk.Combobox(find, textvariable=self.tag_filter, state="readonly", width=16)
        self.tag_box.bind("<<ComboboxSelected>>", lambda e: (self.refresh_list(), self.tag_box.selection_clear()))
        self.root.bind("<Control-f>", lambda e: (self.search_entry.focus_set(), "break")[1])

        btns = ttk.Frame(self.root, padding=(12, 0, 12, 12))
        btns.pack(side="bottom", fill="x")          # before the list, so a long list can't push it out
        self.play_btn = ttk.Button(btns, text="▶ Play", style="Accent.TButton", command=self.play_selected)
        self.play_btn.pack(side="left")
        self.hk_btn = ttk.Button(btns, text="Set hotkey...", command=self.rebind_selected)
        self.hk_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="Clear hotkey", command=self.clear_selected).pack(side="left")
        self.del_btn = ttk.Button(btns, text="Delete", command=self.delete_selected)
        self.del_btn.pack(side="left", padx=6)
        self.sel_lbl = ttk.Label(btns, foreground=C["muted"],
                                 text="Tip: Shift/Ctrl+click to select several, then Delete")
        self.sel_lbl.pack(side="left", padx=8)
        ttk.Button(btns, text="Open folder",
                   command=lambda: os.startfile(self.st["save_dir"])).pack(side="right")

        cols = ("fav", "title", "length", "date", "vol", "hotkey", "tags")
        list_fr = ttk.Frame(self.root)
        list_fr.pack(fill="both", expand=True, padx=12, pady=8)
        self.tree = ttk.Treeview(list_fr, columns=cols, show="headings", height=10, selectmode="extended")
        for col in cols:
            self.tree.heading(col, command=lambda c=col: self.sort_by(c),
                              anchor="w" if col in ("title", "hotkey", "tags") else "center")
        self.tree.column("fav", width=44, minwidth=44, stretch=False, anchor="center")
        # sized from the font so it fits at any display scaling. (Plain Tk call on purpose:
        # tkinter.font isn't inside older exes, and updates run in those - see check_old_exe.py)
        list_font = ttk.Style().lookup("Treeview", "font") or "TkDefaultFont"
        fit = lambda text: int(self.root.tk.call("font", "measure", list_font, text)) + 24
        self.tree.column("title", width=fit("x" * 22), minwidth=fit("x" * 10))
        self.tree.column("length", width=fit("⚠ 10.0 s"), minwidth=fit("10.0 s"), stretch=False, anchor="center")
        self.tree.column("date", width=fit("Yesterday 00:00"), minwidth=fit("00 Mmm 00:00"), stretch=False,
                         anchor="center")
        self.tree.column("vol", width=fit("Volume ▼"), minwidth=fit("100%"), stretch=False, anchor="center")
        self.tree.column("hotkey", width=fit("Ctrl+Alt+Num 0"), stretch=False, anchor="w")
        self.tree.column("tags", width=fit("x" * 14), stretch=False, anchor="w")
        self.fit = fit
        self.col_widths = {c: self.tree.column(c, "width") for c in cols}
        self.tree.tag_configure("fav", foreground=C["fav"])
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
        sb.pack(side="right", fill="y")               # first, so wide columns can't push it out
        self.tree.pack(side="left", fill="both", expand=True)
        self.empty_lbl = tk.Label(self.tree, bg=C["panel"], fg=C["muted"], justify="center", font=(UI_FONT, 11),
                                  text="No clips yet\n\nPress a record key while something is playing,\n"
                                       "or drag audio files (or a folder) here")
        self.tree.bind("<Configure>", lambda e: self.layout_columns(e.width))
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
        self.menu.add_command(label="Volume...", command=self.volume_dialog)
        self.tag_menu = tk.Menu(self.menu, tearoff=0, postcommand=self.fill_tag_menu)
        self.menu.add_cascade(label="Tags", menu=self.tag_menu)
        self.menu.add_command(label="Share with friends...", command=self.share_dialog)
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
            PopupMenu(self.menu, e.x_root, e.y_root)
        self.tree.bind("<Button-3>", popup)

    def on_double_click(self, e):
        """Only a double-click on a clip's name or hotkey plays it (not headers, empty space or ★)."""
        row = self.tree.identify_row(e.y)
        if self.tree.identify_region(e.x, e.y) == "cell" and row and self.tree.identify_column(e.x) != "#1":
            self.tree.selection_set(row)
            if self.tree.column(self.tree.identify_column(e.x), "id") == "vol":
                self.volume_dialog()
            else:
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
        # menu positions: 0 Play, 1 Edit, 2 Rename, 3 Set hotkey, 4 Clear hotkey, 5 Volume, 6 Tags, 7 Share,
        #                 8 Show in folder, 9 Favorite, 10 ---, 11 Delete
        for i in (0, 1, 2, 3):
            self.menu.entryconfig(i, state=single)
        self.menu.entryconfig(4, label=f"Clear {n} hotkeys" if n > 1 else "Clear hotkey")
        all_fav = n and favs == n
        self.menu.entryconfig(7, label=f"Share {n} clips with friends..." if n > 1 else "Share with friends...")
        self.menu.entryconfig(9, label=("☆ Unfavorite" if all_fav else "★ Favorite")
                              + (f" {n} clips" if n > 1 else ""))
        if deletable:
            self.menu.entryconfig(11, state="normal",
                                  label=f"Delete {deletable} clips" if deletable > 1 else "Delete")
        else:
            self.menu.entryconfig(11, state="disabled", label="Delete (favorites are protected)")
        if n > 1:
            txt = f"{n} selected" + (f" - {favs} favorite{'s' if favs > 1 else ''} won't be deleted" if favs else "")
        elif favs:
            txt = "★ Favorite - unfavorite it to delete"
        else:
            txt = "Tip: right-click a clip for volume, tags, sharing and more"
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

    # ------------------------------------------------------ volume per clip
    def volume_dialog(self):
        clips = [self.st["clips"][i] for i in self.selected_all()]
        if not clips:
            return
        audio = rate = None
        top = 200
        if len(clips) == 1:
            try:
                audio, rate = read_wav16(volume_source(clips[0]["path"]))
                top = max_volume(audio)
            except Exception as e:
                messagebox.showerror("Volume", f"Couldn't open this clip:\n{e}")
                return
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("Volume")
        win.resizable(False, False)
        win.transient(self.root)
        name = clips[0]["title"] if len(clips) == 1 else f"{len(clips)} clips"
        ttk.Label(win, text=name if len(name) < 60 else name[:57] + "...").pack(anchor="w", padx=12, pady=(12, 6))
        row = ttk.Frame(win)
        row.pack(fill="x", padx=12)
        now = {c.get("vol", 100) for c in clips}
        vol = tk.DoubleVar(value=min(top, now.pop() if len(now) == 1 else 100))
        pct = ttk.Label(row, width=6, anchor="e")
        show = lambda *a: pct.config(text=f"{round(vol.get())}%")
        Slider(row, from_=5, to=top, variable=vol, length=320, command=show).pack(side="left")
        pct.pack(side="left", padx=(8, 0))
        show()
        ttk.Label(win, foreground=C["muted"], justify="left", text=(
            f"100% = as recorded. This clip can go up to {top}% without distorting." if audio is not None else
            "100% = as recorded. Each clip stops at the loudest it can go without distorting.")
                  ).pack(anchor="w", padx=12, pady=(6, 0))
        player = None
        if audio is not None:
            player = EditorPlayer(audio, rate)
            player.fx = lambda block, first: np.clip(block * (level[0] / 100), -32768, 32767).astype(np.int16)
        level = [vol.get()]                         # plain number for the player's thread
        vol.trace_add("write", lambda *a: level.__setitem__(0, vol.get()))

        def close():
            if player:
                player.close()
            win.destroy()

        def save():
            v = round(vol.get())
            close()
            self.set_volumes(clips, v)
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=12)
        if player:
            ttk.Button(btns, text="▶ Listen", command=lambda: player.stop() if player.playing
                       else player.play(0, len(audio))).pack(side="left")
        ttk.Button(btns, text="Back to 100%", command=lambda: (vol.set(100), show())).pack(side="left", padx=6)
        ttk.Button(btns, text="Cancel", command=close).pack(side="right")
        ttk.Button(btns, text="Save", style="Accent.TButton", command=save).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        win.bind("<Return>", lambda e: save())
        win.geometry(f"+{self.root.winfo_rootx() + 60}+{self.root.winfo_rooty() + 120}")
        show_ready(win)
        win.focus_set()

    def set_volumes(self, clips, pct):
        """Change the volume of clips in the background (long clips take a moment)."""
        def work():
            failed, got = [], pct
            for c in clips:
                try:
                    got = set_clip_volume(c, pct)
                except Exception as e:
                    failed.append(f"{c['title']}: {e}")
            save_state(self.st)
            self.ui_q.put(("call", lambda: self.refresh_list(keep_selection=True)))
            if failed:
                self.set_status("Some volumes couldn't be changed", "orange")
                self.ui_q.put(("error", "Couldn't change the volume of:\n\n" + "\n".join(failed[:8])))
            else:
                what = f"{clips[0]['title']}: {got}%" if len(clips) == 1 else f"{len(clips)} clips: {pct}%"
                self.set_status(f"Volume of {what}", "green")
        threading.Thread(target=work, daemon=True).start()

    # --------------------------------------------------------------- tags
    ALL_CLIPS, FAVORITES, NO_TAG = "All clips", "★ Favorites", "No tag"

    def all_tags(self):
        return sorted({t for c in self.st["clips"] for t in c.get("tags") or []}, key=str.lower)

    def in_filter(self, clip, only):
        if only == self.FAVORITES:
            return bool(clip.get("fav"))
        if only == self.NO_TAG:
            return not clip.get("tags")
        return only[2:] in (clip.get("tags") or [])          # "# Memes"

    def update_tag_filter(self):
        """The filter box and Tags column only exist while some clip has a tag."""
        tags = self.all_tags()
        values = [self.ALL_CLIPS, self.FAVORITES, *(f"# {t}" for t in tags), self.NO_TAG]
        if self.tag_filter.get() not in (values if tags else [self.ALL_CLIPS]):
            self.tag_filter.set(self.ALL_CLIPS)
        self.tag_box.config(values=values)
        if bool(tags) != bool(self.tag_box.winfo_manager()):
            if tags:
                self.tag_box.pack(side="left", padx=(0, 6), before=self.count_lbl)
            else:
                self.tag_box.pack_forget()
        self.layout_columns()

    def layout_columns(self, room=None):
        """Every column fits: clip names get the room that's left, and in a small window the least
        important columns go first."""
        room = (room or self.tree.winfo_width()) - 4
        want = [c for c in self.tree["columns"] if c != "tags" or self.all_tags()]
        if room > 100:                               # (not on screen yet: show them all)
            for c in ("date", "length", "tags", "vol"):
                if sum(self.col_widths[x] for x in want) > room and c in want:
                    want.remove(c)
        if [str(c) for c in self.tree["displaycolumns"]] != want:
            self.tree["displaycolumns"] = want
        spare = max(0, room - sum(self.col_widths[c] for c in want))
        for c in want:
            self.tree.column(c, width=self.col_widths[c] + (spare if c == "title" else 0))
        others = sum(w.winfo_reqwidth() + 24 for w in self.find_row.pack_slaves() if w is not self.drag_lbl)
        if room > others + self.drag_lbl.winfo_reqwidth():
            self.drag_lbl.pack(side="right", padx=(0, 6))
        else:
            self.drag_lbl.pack_forget()

    def fill_tag_menu(self):
        m = self.tag_menu
        m.delete(0, "end")
        clips = [self.st["clips"][i] for i in self.selected_all()]
        self._tag_vars = []                                  # keep them alive while the menu is open
        for t in self.all_tags():
            on = bool(clips) and all(t in (c.get("tags") or []) for c in clips)
            v = tk.BooleanVar(value=on)
            self._tag_vars.append(v)
            m.add_checkbutton(label=t, variable=v, selectcolor=C["fg"],
                              command=lambda t=t, on=on: self.tag_clips(clips, [t], not on))
        if self._tag_vars:
            m.add_separator()
        m.add_command(label="New tag...", command=lambda: self.new_tag_dialog(clips))

    def tag_clips(self, clips, tags, on=True):
        known = {t.lower(): t for t in self.all_tags()}      # "memes" joins an existing "Memes"
        tags = [known.get(t.lower(), t) for t in clean_tags(tags)]
        for c in clips:
            have = [t for t in c.get("tags") or [] if t not in tags]
            c["tags"] = sorted(have + (tags if on else []), key=str.lower)
            if not c["tags"]:
                del c["tags"]
        save_state(self.st)
        self.refresh_list(keep_selection=True)

    def new_tag_dialog(self, clips):
        if not clips:
            return
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("New tag")
        win.resizable(False, False)
        win.transient(self.root)
        ttk.Label(win, text="Tag name (commas for several):").pack(anchor="w", padx=12, pady=(12, 4))
        name = tk.StringVar()
        ent = ttk.Entry(win, textvariable=name, width=36)
        ent.pack(padx=12)
        row = ttk.Frame(win)
        row.pack(fill="x", padx=12, pady=12)

        def ok(e=None):
            tags = name.get().split(",")
            win.destroy()
            self.tag_clips(clips, tags)
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Add", style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.bind("<Return>", ok)
        win.bind("<Escape>", lambda e: win.destroy())
        show_ready(win)
        ent.focus_set()

    # ------------------------------------------------------------ sharing
    def share_dialog(self):
        clips = [self.st["clips"][i] for i in self.selected_all()]
        if not clips:
            return
        from tkinter import filedialog
        name = clean_title(clips[0]["title"]) if len(clips) == 1 else f"{len(clips)} clips"
        out = filedialog.asksaveasfilename(
            parent=self.root, title="Save the clip pack", initialfile=(name or "Clips") + PACK_EXT,
            defaultextension=PACK_EXT, filetypes=[("Clip pack", "*" + PACK_EXT)])
        if out:
            self.start_share(clips, out)

    def start_share(self, clips, out):
        clips = json.loads(json.dumps(clips))
        self.set_status("Making the clip pack...", "black")

        def work():
            try:
                done, missing = write_backup({"clips": clips}, out, pack=True)
                if not done:
                    os.remove(out)
                    raise OSError("none of the clip files can be read")
            except Exception as e:
                self.set_status("Couldn't make the clip pack", "orange")
                self.ui_q.put(("error", f"The clip pack couldn't be saved:\n{e}"))
                return
            self.set_status(f"Clip pack saved ({done} clip{'s' if done != 1 else ''}) ✓", "green")
            self.ui_q.put(("call", lambda: self.pack_done(out, done, missing)))
        threading.Thread(target=work, daemon=True).start()

    def pack_done(self, out, done, missing):
        text = (f"{os.path.basename(out)} has {done} clip{'s' if done != 1 else ''} "
                f"({os.path.getsize(out) / 1e6:.1f} MB).\n\nSend it to a friend (e.g. on Discord). They drag it onto "
                "their Soundpad Recorder, v1.20 or newer.")
        if missing:
            text += "\n\n⚠ Left out, because the file can't be read:\n  " + "\n  ".join(missing[:8])
        if messagebox.askyesno("Share with friends", text + "\n\nShow it in its folder?"):
            subprocess.Popen(f'explorer /select,"{os.path.normpath(out)}"')

    def ask_packs(self, paths):
        """Clip packs from friends: say what's inside, then add the clips."""
        if getattr(self, "_backup_busy", False):
            return
        good, names = [], []
        for p in paths:
            try:
                info = read_backup_info(p)
                names += [str(e.get("title")) for e in info["clips"] if isinstance(e, dict)]
                good.append(p)
            except Exception as e:
                messagebox.showerror(APP_NAME, f"{os.path.basename(p)} can't be used:\n{e}")
        if not good or not names:
            return
        if messagebox.askyesno("Clips from a friend", (
                f"Add {len(names)} clip{'s' if len(names) != 1 else ''}?\n\n"
                + "\n".join(f"  • {n[:60]}" for n in names[:10])
                + (f"\n  ...and {len(names) - 10} more" if len(names) > 10 else "")
                + "\n\nEach gets a free hotkey, like any new clip.")):
            self.start_restore(good, False)

    # ------------------------------------------------------------ sorting
    SORT_LABELS = {"fav": "★", "title": "Recorded clip", "length": "Length", "date": "Added", "vol": "Volume",
                   "hotkey": "Hotkey", "tags": "Tags"}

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
        if col == "vol":
            return lambda c: c.get("vol", 100)
        if col == "tags":
            return lambda c: (not c.get("tags"), ", ".join(c.get("tags") or []).lower())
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
        # ctime on Windows = when the file was created; restored clips remember their real date
        info = (secs, clip.get("added") or stt.st_ctime)
        self.meta[path] = (stt.st_mtime, info)
        return info

    def sp_clash(self, combo):
        """Soundpad hotkeys that are the same key as combo (labels), from the last check."""
        k = combo_id(combo) if combo else None
        return [label for label, keys in self.sp_keys if k in keys] if k else []

    def update_keys_label(self):
        s = self.st
        rows = [(s["clip_a_key"], f"Last {s['clip_a_seconds']} s"), (s["clip_b_key"], f"Last {s['clip_b_seconds']} s")]
        if s["rec_start_key"] and s["rec_start_key"] == s["rec_stop_key"]:
            rows.append((s["rec_start_key"], "Record / stop"))
        else:
            rows += [(s["rec_start_key"], "Record"), (s["rec_stop_key"], "Stop")]
        rows.append((s["stop_all_key"], "Stop playback"))
        for w in self.keys_row.winfo_children():
            w.destroy()
        for key, does in rows:
            if key:
                ttk.Label(self.keys_row, text=keyname(key), style="Key.TLabel").pack(side="left", padx=(0, 6))
                ttk.Label(self.keys_row, text=does, style="Card.TLabel", foreground=C["muted"]).pack(
                    side="left", padx=(0, 18))
        self.status.set("Ready")

    def refresh_list(self, keep_selection=False):
        """Rebuild the list. Row ids are indexes into st["clips"], whatever the sort order."""
        keep = self.tree.selection() if keep_selection else ()
        top = self.tree.yview()[0] if keep_selection else None
        self.tree.delete(*self.tree.get_children())
        order = list(range(len(self.st["clips"])))
        words = self.search.get().lower().split() if hasattr(self, "search") else []
        self.update_tag_filter()
        only = self.tag_filter.get()
        if only != self.ALL_CLIPS:
            order = [i for i in order if self.in_filter(self.st["clips"][i], only)]
        if words:            # every typed word must appear in the name, hotkey or tags
            order = [i for i in order
                     if all(w in " ".join([self.st["clips"][i]["title"], self.st["clips"][i].get("hotkey") or "",
                                           *(self.st["clips"][i].get("tags") or [])]).lower()
                            for w in words)]
            self.count_lbl.config(text=f"{len(order)} of {len(self.st['clips'])} clips"
                                  + ("  - Esc clears" if order else "  - no match"))
        elif only != self.ALL_CLIPS:
            self.count_lbl.config(text=f"{len(order)} of {len(self.st['clips'])} clips")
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
        longest = "Ctrl+Alt+Num 0"
        for i in order:
            c = self.st["clips"][i]
            secs, added = self.clip_info(c)
            length = "?" if secs < 0 else (f"⚠ {secs:.1f} s" if secs < 1.0 else fmt_secs(secs))
            hk = keyname(c["hotkey"]) if c.get("hotkey") else "-"
            if c.get("hotkey") and self.sp_clash(c["hotkey"]):
                hk += "  ⚠ Soundpad"
            longest = max(longest, hk, key=len)
            self.tree.insert("", "end", iid=str(i), tags=("fav",) if c.get("fav") else (),
                             values=("★" if c.get("fav") else "☆", c["title"], length, fmt_added(added),
                                     f"{c.get('vol', 100)}%", hk, ", ".join(c.get("tags") or [])))
        if self.fit(longest) != self.col_widths["hotkey"]:
            self.col_widths["hotkey"] = self.fit(longest)
            self.layout_columns()
        if self.st["clips"]:
            self.empty_lbl.place_forget()
        else:
            self.empty_lbl.place(relx=0.5, rely=0.55, anchor="center")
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
                    self.sp_lbl.config(foreground=C["green"] if "✓" in msg[1] else C["orange"])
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
                elif kind == "call":
                    msg[1]()
                elif kind == "import":
                    self.import_files(msg[1])
                elif kind == "show":
                    self.show_window()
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

    def update_meter(self):
        """Moves the sound meter (only while the window is on screen)."""
        try:
            if self.root.state() != "withdrawn":
                now, buf = time.monotonic(), self.buffer
                live = buf.level() if buf else 0.0
                if live:
                    self.meter_heard = now
                self.meter_val = max(live, self.meter_val - 0.07)          # jumps up, falls smoothly
                self.meter.coords(self.meter_bar, 0, 0, int(self.meter_w * self.meter_val), self.meter_h)
                self.meter.itemconfig(self.meter_bar, fill=C["orange"] if self.meter_val > 0.98 else C["green"])
                text = "nothing playing" if now - self.meter_heard > 3 else ""
                if self.meter_txt.cget("text") != text:
                    self.meter_txt.config(text=text)
        except Exception as e:
            print("meter:", e)
        self.root.after(60, self.update_meter)

    def _auto_stop_manual(self):
        self._auto_stop = False
        self.stop_manual()

    def sp_now(self):
        def work():
            try:
                xml = self.soundpad.send("GetSoundlist()", retries=1)
                ok = True
            except Exception:
                xml, ok = "", False
            if self.direct:
                text = ("Playing into your mic ✓" if addon_on_mic(self.st["fx_mic"])
                        else "Mic add-on is missing ✗  (Settings → Playback)")
            else:
                text = "Soundpad: connected ✓" if ok else "Soundpad: NOT running ✗"
            self.ui_q.put(("sp", text))
            try:
                keys = soundpad_hotkeys(xml) if ok else self.sp_keys
                if keys != self.sp_keys:
                    self.sp_keys = keys
                    self.ui_q.put(("refresh",))
            except Exception as e:
                print("soundpad hotkeys:", e)
        threading.Thread(target=work, daemon=True).start()

    def check_soundpad(self):
        self.sp_now()
        self.root.after(5000, self.check_soundpad)

    # ----------------------------------------------------------- hotkeys
    def register_hotkeys(self):
        self.pause_hotkeys()
        s = self.st
        self.bind_errors = []
        pad_used = {k for k in [s[b] for b, _ in self.BASE_KEYS] + [c.get("hotkey") for c in s["clips"]]
                    if k and "num " in k}

        def add(key, fn):
            if not key:          # key set to OFF
                return
            try:
                ok = pad_check(key, pad_used)
                go = lambda: ok() and fn()
                for code in hotkey_codes(key):
                    self.hotkey_handles.append(keyboard.add_hotkey(code, go, suppress=False))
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
        return next(self.free_hotkeys(self.st["hotkey_pool"]), None)

    def free_hotkeys(self, keys, clips=None, base=None):
        """Those of keys that no clip, record key or Soundpad uses, in order."""
        used = {key_id(c.get("hotkey")) for c in (self.st["clips"] if clips is None else clips)}
        used |= {key_id(k) for k in (base or [self.st[k] for k, _ in self.BASE_KEYS])}
        return (k for k in keys if key_id(k) not in used and not self.sp_clash(k))

    def move_clips_to_pool(self):
        """Give every clip that has a hotkey a new one from the list, keeping their order.
        Returns how many didn't fit (those keep their old hotkey)."""
        pool = {k: n for n, k in enumerate(DEFAULTS["hotkey_pool"])}
        clips = [c for c in self.st["clips"] if c.get("hotkey")]
        clips.sort(key=lambda c: pool.get(c["hotkey"], len(pool)))
        new = list(self.free_hotkeys(self.st["hotkey_pool"], clips=[]))
        for c, k in zip(clips, new):
            c["hotkey"] = k
        taken, left = {key_id(k) for k in new[:len(clips)]}, clips[len(new):]
        for c in left:
            if key_id(c["hotkey"]) in taken:
                c["hotkey"] = None
        return len(left)

    # ----------------------------------------------------------- saving
    def save_last(self, seconds):
        """Runs on the audio thread."""
        self.save_audio(self.buffer.grab(seconds), "Clip",
                        f"Nothing to save (no sound on {self.buffer.dev_name or 'your speaker'})")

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
            key = f"Hotkey:  {keyname(hotkey)}" if hotkey else "No free hotkey left - add keys in Settings"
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
        try:
            self.sp.add(path)
            self.set_status(f"Saved {secs:.1f}s{'' if self.direct else ' → Soundpad'}  [{(hotkey or 'no hotkey').upper()}]", "green")
            sp_ok = True
        except Exception as e:
            self.set_status("Saved, but Soundpad not reachable - will add on first play", "orange")
            print(e)
            sp_ok = False
        return hotkey, sp_ok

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
        tk.Label(win, text="Press the new key combo now...\n(Esc to cancel)", font=(UI_FONT, 11)).pack(expand=True)
        show_ready(win)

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
        if not messagebox.askyesno("Delete", question + ("\n\nThe .wav files are moved to the Recycle Bin." if self.direct else
                                               "\n\nThey'll be removed from Soundpad "
                                               "and the .wav files moved to the Recycle Bin.") + note):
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
                    for kept in (original_backup_path(c["path"]), volume_base_path(c["path"])):
                        if os.path.exists(kept):
                            os.remove(kept)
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

    # ------------------------------------------- Soundpad, or straight into the mic
    def switch_player(self, via, mic=("", ""), parent=None):
        """Change how clips play. Putting the add-on on a mic (or off again) needs Windows' admin OK."""
        parent = parent or self.root
        if getattr(self, "_switching", False):
            return
        on = via == "mic"
        if not messagebox.askyesno("Playback", (
                f"Put the mic add-on on this mic?\n\n  {mic[1]}\n\n"
                "• Windows asks for permission once\n"
                "• All sound on your PC cuts out for a few seconds, so don't do this in a call or a game\n"
                "• Sounds you play in Soundpad itself won't reach this mic until you switch back\n\n"
                "Switching back to Soundpad puts your mic back exactly as it was." if on else
                "Switch back to Soundpad and take the add-on off your mic?\n\n"
                "Windows asks for permission once, and all sound cuts out for a few seconds."), parent=parent):
            return
        self._switching = True
        self.set_status("Changing your mic... say Yes if Windows asks", "orange")

        def work():
            try:
                r = run_mic_setup("install" if on else "remove", mic[0])
                if r.get("ok") and on:
                    r["heard"] = mic_check(mic[0])
            except Exception as e:
                r = {"ok": False, "error": str(e)}
            self.ui_q.put(("call", lambda: self.player_switched(on, mic, r)))
        threading.Thread(target=work, daemon=True).start()

    def player_switched(self, on, mic, r):
        self._switching = False
        if not r.get("ok"):
            self.set_status("Playback wasn't changed", "orange")
            if not r.get("cancelled"):
                messagebox.showerror("Playback", f"Your mic couldn't be changed:\n{r.get('error')}\n\n"
                                     "Clips play the way they did before.")
            return
        self.mic_player.stop()
        self.st["play_via"] = "mic" if on else "soundpad"
        self.st["fx_mic"], self.st["fx_mic_name"] = mic if on else ("", "")
        save_state(self.st)
        self.refresh_player_status()
        if not on:
            self.set_status("Clips play through Soundpad again ✓", "green")
            threading.Thread(target=self.ensure_soundpad, daemon=True).start()
        elif r.get("heard") == "yes":
            self.set_status("Clips now play straight into your mic ✓", "green")
            messagebox.showinfo("Playback", f"It works: a test beep came through {mic[1]}.\n\n"
                                "In Discord and games, keep that mic selected as usual.")
        elif messagebox.askyesno("Playback", (
                f"The add-on is on {mic[1]}, but the test beep didn't come through ({r.get('heard')}).\n\n"
                "Windows may be blocking it on this PC.\n\nSwitch back to Soundpad?")):
            self.switch_player("soundpad")

    def refresh_player_status(self):
        self.sp_status.set("Checking...")
        self.sp_now()

    def pause_hotkeys(self):
        """Unhook every hotkey (so pressing keys while rebinding triggers nothing)."""
        for h in self.hotkey_handles:
            try:
                keyboard.remove_hotkey(h)
            except Exception:
                pass
        self.hotkey_handles = []

    def capture_combo(self, on_done):
        """Wait for the user to press a key combo; Esc cancels -> None. (Ends on the first key let go.)"""
        self.pause_hotkeys()
        held, state = {}, {}

        def on_key(e):
            if state.get("done"):
                return
            if e.event_type == "down":
                held[e.scan_code] = event_key(e)
            elif held:                               # (ignore letting go of the key that opened this)
                state["done"] = True
                combo = join_combo(held.values())
                self.ui_q.put(("call", lambda: finish(None if combo in ("esc", "") else combo)))

        def finish(combo):
            keyboard.unhook(state["hook"])
            on_done(combo)
        state["hook"] = keyboard.hook(on_key)

    def record_keys(self, on_combo):
        """Report every key (combo) pressed until the returned function is called. For macro pads:
        each press counts by itself, however quickly the pad sends it."""
        self.pause_hotkeys()
        mods, down = {}, set()

        def on_key(e):
            name = event_key(e)
            if name in _MOD_NAMES:
                mods.pop(e.scan_code, None)
                if e.event_type == "down":
                    mods[e.scan_code] = name
            elif e.event_type == "up":
                down.discard(e.scan_code)
            elif name and e.scan_code not in down:           # not a held key repeating itself
                down.add(e.scan_code)
                combo = join_combo([*mods.values(), name])
                self.ui_q.put(("call", lambda: on_combo(combo)))
        hook = keyboard.hook(on_key)
        return lambda: keyboard.unhook(hook)

    def change_keys(self):
        win = tk.Toplevel(self.root)
        win.withdraw()                 # build hidden, then show with a dark title bar
        win.title("Settings")
        win.resizable(False, False)
        win.transient(self.root)
        nb = ttk.Notebook(win)
        nb.grid(row=0, column=0, padx=0, pady=(6, 0), sticky="nswe")
        tab_keys, tab_rec, tab_play, tab_app = (ttk.Frame(nb, padding=(0, 6)) for _ in range(4))
        for tab, title in ((tab_keys, "Hotkeys"), (tab_rec, "Recording"), (tab_play, "Playback"), (tab_app, "App")):
            nb.add(tab, text=title)
            tab.columnconfigure(0, weight=1)
        pending = {k: self.st.get(k) or "" for k, _ in self.BASE_KEYS}
        buttons = {}
        busy = {"key": None}
        toggle = tk.BooleanVar(value=bool(pending["rec_start_key"]) and
                               pending["rec_start_key"] == pending["rec_stop_key"])

        keys_box = section(tab_keys, 0, "Record keys", "Click a button, then press the keys you want")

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
            stop_recording()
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
            show_pool()

        off_btns = {}
        for r, (k, label) in enumerate(self.BASE_KEYS):
            ttk.Label(keys_box, text=label).grid(row=r, column=0, sticky="w", pady=3)
            b = ttk.Button(keys_box, width=28, command=lambda k=k: bind(k))
            b.grid(row=r, column=1, padx=6, pady=3)
            buttons[k] = b
            o = ttk.Button(keys_box, text="Off", width=5,
                           command=lambda k=k: (pending.__setitem__(k, ""), refresh_buttons(), show_pool()))
            o.grid(row=r, column=2, pady=3)
            off_btns[k] = o
        ttk.Checkbutton(keys_box, text="Use the START key to stop too (press once to start, again to stop)",
                        variable=toggle, command=refresh_buttons).grid(
            row=len(self.BASE_KEYS), column=0, columnspan=3, sticky="w", pady=(6, 0))

        # ---- keys for new clips
        pool_box = section(tab_keys, 1, "Keys for new clips", "Each new clip gets the next free key")
        mode = tk.StringVar(value=self.st["pool_mode"])
        hold = hold_boxes(self.st)
        labels = {k: v[0] for k, v in KEY_SETS.items()}
        after = tk.StringVar(value=labels.get(self.st["pool_keys"], labels["both"]))
        block = list(self.st["pool_block"])
        move = tk.BooleanVar(value=False)
        rec = {"stop": None}

        ttk.Radiobutton(pool_box, text="Make a rule:", value="rule", variable=mode,
                        command=lambda: show_pool()).grid(row=0, column=0, sticky="w")
        rule_row = ttk.Frame(pool_box)
        rule_row.grid(row=0, column=1, sticky="w", padx=(8, 0))
        hold_btns = []

        def set_hold(n, combo):
            hold[n] = combo
            mode.set("rule")
            show_pool()

        def bind_hold(n):
            if busy["key"]:
                return
            stop_recording()
            busy["key"] = f"hold{n}"
            show_pool()

            def done(combo):
                busy["key"] = None
                if not win.winfo_exists():
                    self.register_hotkeys()
                elif combo:
                    set_hold(n, combo)
                else:
                    show_pool()
            self.capture_combo(done)
        for n in (0, 1):
            b = ttk.Button(rule_row, width=11, command=lambda n=n: bind_hold(n))
            b.pack(side="left")
            hold_btns.append(b)
            ttk.Button(rule_row, text="Off", width=4, command=lambda n=n: set_hold(n, "")).pack(side="left", padx=(3, 0))
            ttk.Label(rule_row, text="+").pack(side="left", padx=5)
        after_box = ttk.Combobox(rule_row, textvariable=after, values=list(labels.values()), state="readonly", width=21)
        after_box.pack(side="left")
        after_box.bind("<<ComboboxSelected>>", lambda e: (mode.set("rule"), show_pool(), after_box.selection_clear()))

        ttk.Radiobutton(pool_box, text="Use my own keys:", value="block", variable=mode,
                        command=lambda: show_pool()).grid(row=1, column=0, sticky="nw", pady=(8, 0))
        own = ttk.Frame(pool_box)
        own.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        lst = tk.Listbox(own, height=5, width=26, bg=C["panel"], fg=C["fg"], selectbackground=C["sel"],
                         highlightthickness=0, relief="flat", activestyle="none", exportselection=False)
        lst.grid(row=0, column=0, rowspan=4, sticky="ns")
        lst_sb = ttk.Scrollbar(own, orient="vertical", command=lst.yview)
        lst_sb.grid(row=0, column=1, rowspan=4, sticky="ns")
        lst.config(yscrollcommand=lst_sb.set)
        rec_btn = ttk.Button(own, text="Record my keys", width=20, command=lambda: toggle_recording())
        rec_btn.grid(row=0, column=2, padx=(8, 0), pady=(0, 4))

        def drop_key():
            for n in reversed(lst.curselection()):
                del block[n]
            show_pool()
        ttk.Button(own, text="Remove selected", width=20, command=drop_key).grid(row=1, column=2, padx=(8, 0), pady=(0, 4))
        ttk.Button(own, text="Start over", width=20,
                   command=lambda: (block.clear(), show_pool())).grid(row=2, column=2, padx=(8, 0))

        preview = ttk.Frame(pool_box)
        preview.grid(row=2, column=0, columnspan=2, sticky="we", pady=(10, 2))
        pool_box.columnconfigure(1, weight=1)
        pool_lbl = ttk.Label(preview, foreground=C["muted"])
        pool_lbl.pack(side="right")
        next_keys = ttk.Frame(preview)
        next_keys.pack(side="left")

        def show_next(free):
            for w in next_keys.winfo_children():
                w.destroy()

            def put(text, style="Card.TLabel", gap=8):
                ttk.Label(next_keys, text=text, style=style).pack(side="left", padx=(0, gap))
            if not free:
                put("No free key: new clips get no hotkey")
                return
            put("Next clip gets")
            put(keyname(free[0]), "KeyNext.TLabel", 10)
            room = 40 - len(keyname(free[0]))
            for n, k in enumerate(free[1:4]):
                room -= len(keyname(k))
                if room < 0:
                    break
                if n == 0:
                    put("then")
                put(keyname(k), "KeyThen.TLabel", 5)
        warn_lbl = tk.Label(pool_box, justify="left", wraplength=560, fg=C["orange"], bg=C["bg"], anchor="w")
        warn_lbl.grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(pool_box, text="Also move the clips I already have onto these keys", variable=move).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(pool_box, foreground=C["muted"], justify="left", text=(
            "Macro pad or extra keys: set them to send F13-F24 or combos like Ctrl+Alt+Shift+1 in the pad's own\n"
            "software, then record them here. A key that just sends \"1\" looks the same as the 1 on your keyboard.")
                  ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def rule():
            return ("+".join(k for k in hold if k),
                    next((k for k, v in labels.items() if v == after.get()), "both"))

        def pool_now():
            return list(block) if mode.get() == "block" else rule_keys(*rule())

        def hold_warning():
            """A hold key that isn't Ctrl, Alt or Shift still does its normal job."""
            for k in "+".join(k for k in hold if k).split("+"):
                if not k or k in _MOD_NAMES:
                    continue
                label = next((lbl for b, lbl in self.BASE_KEYS if same_key(pending[b], k)), None)
                clip = next((c["title"] for c in self.st["clips"] if same_key(c.get("hotkey"), k)), None)
                if label or clip:
                    return f"{keyname(k)} is also used for \"{label or clip}\", which will happen each time you hold it."
                if not re.fullmatch(r"f\d+", k):
                    return f"{keyname(k)} still does its normal job (like typing) while you hold it."
            return ""

        def show_pool():
            for n, b in enumerate(hold_btns):
                b.config(text="Press a key..." if busy["key"] == f"hold{n}" else keyname(hold[n]))
            if list(lst.get(0, "end")) != [keyname(k) for k in block]:
                lst.delete(0, "end")
                lst.insert("end", *[keyname(k) for k in block])
                lst.see("end")
            keys = pool_now()
            free = list(self.free_hotkeys(keys, base=[v or None for v in pending.values()]))
            show_next(free)
            if keys:
                pool_lbl.config(text=f"{len(keys)} key{'s' if len(keys) != 1 else ''}, {len(keys) - len(free)} in use")
                warn_lbl.config(text=(mode.get() == "rule" and hold_warning()) or key_list_warning(keys))
            else:
                pool_lbl.config(text="No keys yet" if mode.get() == "block" else "No keys")
                warn_lbl.config(text="Click \"Record my keys\" and press each key you want, in order."
                                if mode.get() == "block" else
                                "Shift doesn't work with the number pad: Windows turns those keys into arrows.")

        def add_key(combo):
            if not rec["stop"] or not win.winfo_exists():
                return
            if combo == "esc":
                stop_recording()
            elif key_id(combo) not in [key_id(k) for k in block]:
                block.append(combo)
                show_pool()

        def stop_recording():
            if rec["stop"]:
                rec["stop"]()
                rec["stop"] = None
                rec_btn.config(text="Record my keys", style="Card.TButton")

        def toggle_recording():
            if rec["stop"]:
                stop_recording()
            elif not busy["key"]:
                mode.set("block")
                rec_btn.config(text="Done (or press Esc)", style="Card.Accent.TButton")
                rec["stop"] = self.record_keys(add_key)
                lst.focus_set()                      # so Space / Enter are recorded, not clicking buttons
                show_pool()
        for seq in ("<Key>", "<Alt-Key>"):           # keys pressed for recording do nothing else here
            lst.bind(seq, lambda e: "break" if rec["stop"] else None)

        len_box = section(tab_rec, 0, "Clip lengths", "In seconds")
        secs = {}
        for c, (k, label) in enumerate([("clip_a_seconds", "Clip A"), ("clip_b_seconds", "Clip B")]):
            ttk.Label(len_box, text=label).grid(row=0, column=c * 2, padx=(0 if c == 0 else 16, 4))
            v = tk.StringVar(value=str(self.st[k]))
            ttk.Spinbox(len_box, from_=1, to=120, width=5, textvariable=v).grid(row=0, column=c * 2 + 1)
            secs[k] = v

        src_box = section(tab_rec, 1, "What to record")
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
        try:
            speakers, now = output_devices(), default_output()
        except Exception:
            speakers, now = [], ""
        follow = "Windows default speaker"
        picked = self.st.get("rec_device", "")
        if picked and picked not in speakers:
            speakers.insert(0, picked)              # unplugged right now: keep the choice
        spk = tk.StringVar(value=picked or follow)
        spk_row = ttk.Frame(src_box)
        spk_row.grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Label(spk_row, text="Speaker to record:").pack(side="left")
        ttk.Combobox(spk_row, textvariable=spk, values=[follow] + speakers, state="readonly",
                     width=46).pack(side="left", padx=(8, 0))
        ttk.Label(src_box, foreground=C["muted"], justify="left",
                  text="Used by \"Everything you hear\". The default follows Windows when you switch speakers.\n"
                       f"Windows is using: {now or 'no speaker'}"
                  ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(2, 0))

        # ---- how clips play
        via_box = section(tab_play, 0, "Play clips through")
        via = tk.StringVar(value=self.st["play_via"])
        ttk.Radiobutton(via_box, text="Soundpad (default)", value="soundpad", variable=via,
                        command=lambda: show_via()).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(via_box, text="Straight into my mic, without Soundpad (beta)", value="mic", variable=via,
                        command=lambda: show_via()).grid(row=1, column=0, columnspan=3, sticky="w", pady=(3, 0))
        try:
            mics, mic_now = endpoints(1), default_endpoint(1)
        except Exception:
            mics, mic_now = [], ("", "")
        old_mic = (self.st["fx_mic"], self.st["fx_mic_name"])
        if old_mic[0] and old_mic[0] not in [m[0] for m in mics]:
            mics.insert(0, old_mic)                 # unplugged right now: keep the choice
        mic = tk.StringVar(value=old_mic[1] or mic_now[1])
        ttk.Label(via_box, text="My mic:").grid(row=2, column=0, sticky="w", padx=(22, 0), pady=(8, 0))
        mic_pick = ttk.Combobox(via_box, textvariable=mic, values=[m[1] for m in mics], state="readonly", width=44)
        mic_pick.grid(row=2, column=1, sticky="w", padx=8, pady=(8, 0))
        test_btn = ttk.Button(via_box, text="Test", width=8, command=lambda: test_mic())
        test_btn.grid(row=2, column=2, pady=(8, 0))
        mic_lbl = ttk.Label(via_box, foreground=C["muted"], justify="left", wraplength=560)
        mic_lbl.grid(row=3, column=0, columnspan=3, sticky="w", padx=(22, 0), pady=(6, 0))

        hear_box = section(tab_play, 1, "Sound", "Only for \"Straight into my mic\". Soundpad has its own volume")
        hear = tk.StringVar(value=self.st["hear_on"] or follow)
        ttk.Label(hear_box, text="Hear clips on:").grid(row=0, column=0, sticky="w")
        hear_pick = ttk.Combobox(hear_box, textvariable=hear, state="readonly", width=44, values=[follow] + speakers)
        hear_pick.grid(row=0, column=1, columnspan=2, sticky="w", padx=8)
        vols = {}
        for r, (k, label) in enumerate((("hear_vol", "How loud for you:"), ("send_vol", "How loud for others:")), 1):
            vols[k] = tk.DoubleVar(value=self.st[k])
            ttk.Label(hear_box, text=label).grid(row=r, column=0, sticky="w", pady=(8, 0))
            Slider(hear_box, 0, 100, vols[k], length=240, bg=C["panel"]).grid(row=r, column=1, sticky="w", padx=8, pady=(8, 0))
            shown = ttk.Label(hear_box, width=5, foreground=C["muted"])
            shown.grid(row=r, column=2, sticky="w", pady=(8, 0))

            def show_vol(*a, v=vols[k], lbl=shown):
                lbl.config(text=f"{v.get():.0f}%")
            vols[k].trace_add("write", show_vol)
            show_vol()

        def picked_mic():
            return next((m for m in mics if m[1] == mic.get()), ("", ""))

        def show_via():
            on = via.get() == "mic"
            mic_pick.config(state="readonly" if on else "disabled")
            ready = on and self.direct and picked_mic()[0] == self.st["fx_mic"]
            test_btn.config(state="normal" if ready else "disabled")
            mic_lbl.config(text=(
                "" if not on else
                "On ✓  Keep this mic selected in Discord and games. Test plays a short beep into it." if ready
                and addon_on_mic(self.st["fx_mic"]) else
                "The add-on is missing from this mic. Press Save to put it back." if ready else
                "Press Save to set it up. Windows asks for permission once, and sound cuts out for a few seconds."))
        mic_pick.bind("<<ComboboxSelected>>", lambda e: (show_via(), mic_pick.selection_clear()))

        def test_mic():
            test_btn.config(state="disabled", text="...")

            def done(result):
                if win.winfo_exists():
                    test_btn.config(state="normal", text="Test")
                    mic_lbl.config(text="It works ✓  The beep came through your mic." if result == "yes" else
                                   f"The beep didn't come through ({result}).")

            def work():
                try:
                    result = mic_check(self.st["fx_mic"])
                except Exception as e:
                    result = str(e)
                self.ui_q.put(("call", lambda: done(result)))
            threading.Thread(target=work, daemon=True).start()

        folder = tk.StringVar(value=self.st["save_dir"])
        fr = section(tab_rec, 2, "New clips")
        ttk.Label(fr, text="Save in:").grid(row=0, column=0, sticky="w")
        ttk.Label(fr, textvariable=folder, width=48).grid(row=0, column=1, sticky="w", padx=6)

        def browse():
            from tkinter import filedialog
            d = filedialog.askdirectory(parent=win, initialdir=folder.get())
            if d:
                folder.set(os.path.normpath(d))
        ttk.Button(fr, text="Browse...", command=browse).grid(row=0, column=2)

        def reset():
            """Only what's on the open tab (never the save folder or recorded keys)."""
            tab = nb.index("current")
            if tab == 0:
                stop_recording()
                for k, _ in self.BASE_KEYS:
                    pending[k] = DEFAULTS[k]
                toggle.set(False)
                mode.set(DEFAULTS["pool_mode"])
                hold[:] = hold_boxes(DEFAULTS)
                after.set(labels[DEFAULTS["pool_keys"]])
                move.set(False)
                refresh_buttons()
                show_pool()
            elif tab == 1:
                for k, v in secs.items():
                    v.set(str(DEFAULTS[k]))
                src.set("all")
                spk.set(follow)
                auto_norm.set(DEFAULTS["auto_normalize"])
            elif tab == 2:
                via.set(DEFAULTS["play_via"])
                hear.set(follow)
                for k, v in vols.items():
                    v.set(DEFAULTS[k])
                show_via()
            else:
                for v, k in ((pop, "notify_popup"), (snd, "notify_sound"), (to_tray, "close_to_tray"),
                             (auto_upd, "auto_update_check")):
                    v.set(DEFAULTS[k])

        def close():
            stop_recording()
            win.destroy()
            if not busy["key"]:
                self.register_hotkeys()

        def save():
            stop_recording()
            if not pool_now():
                nb.select(tab_keys)
                messagebox.showinfo("Settings", "Your list of keys for new clips is empty.\n\nRecord some keys, "
                                    "or choose \"Make a rule\".", parent=win)
                return
            if move.get() and not messagebox.askyesno("Settings", (
                    "Give all your clips that have a hotkey a new one from this list?\n\n"
                    "Their old hotkeys stop working."), parent=win):
                return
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
                    if pending[k] and same_key(c.get("hotkey"), pending[k]):
                        c["hotkey"] = None
            self.st["pool_mode"], self.st["pool_block"] = mode.get(), list(block)
            self.st["pool_mods"], self.st["pool_keys"] = rule()
            self.st["pool_hold"] = list(hold)
            self.st["hotkey_pool"] = pool_now()
            if move.get():
                left = self.move_clips_to_pool()
                if left:
                    messagebox.showinfo("Settings", f"There weren't enough keys for {left} "
                                        f"clip{'s' if left != 1 else ''}. "
                                        "They keep their old hotkey where it's still free.", parent=win)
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
            source = src.get() if app_name else "all"
            self.st["rec_device"] = "" if spk.get() == follow else spk.get()
            self.st["rec_source"], self.st["rec_app"] = source, app_name   # audio thread restarts within ~3 s
            self.st["hear_on"] = "" if hear.get() == follow else hear.get()
            for k, v in vols.items():
                self.st[k] = int(round(v.get()))
            save_state(self.st)
            if self.buffer:
                self.buffer.keep = self.keep_seconds()
            self.update_keys_label()
            self.refresh_list()
            new_via, new_mic = via.get(), picked_mic()
            close()
            if new_via == "mic" and not new_mic[0]:
                messagebox.showinfo("Playback", "Pick your mic first (Settings → Playback).")
            elif new_via != self.st["play_via"] or (new_via == "mic" and (
                    new_mic[0] != self.st["fx_mic"] or not addon_on_mic(new_mic[0]))):
                self.switch_player(new_via, new_mic)

        auto_upd = tk.BooleanVar(value=self.st.get("auto_update_check", True))
        to_tray = tk.BooleanVar(value=self.st.get("close_to_tray", True))
        auto_norm = tk.BooleanVar(value=self.st.get("auto_normalize", False))
        pop = tk.BooleanVar(value=self.st.get("notify_popup", True))
        snd = tk.BooleanVar(value=self.st.get("notify_sound", True))
        boot = tk.BooleanVar(value=get_autostart() is not None)
        ttk.Checkbutton(fr, text="Auto-level (makes quiet and loud recordings about the same volume)",
                        variable=auto_norm).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        for r, (title, rows) in enumerate((
                ("When a clip is saved", (("Show a pop-up in the corner with its hotkey", pop),
                                          ("Play a short sound", snd))),
                ("Start and close", (("Start with Windows (hidden in the tray, hotkeys ready)", boot),
                                     ("Closing the window keeps the app running in the tray (hotkeys keep working)", to_tray))),
                ("Updates", (("Check GitHub for updates when the app starts", auto_upd),)))):
            box = section(tab_app, r, title)
            for text, var in rows:
                cb = ttk.Checkbutton(box, text=text, variable=var)
                cb.pack(anchor="w", pady=1)
                if var is boot and not getattr(sys, "frozen", False):
                    cb.state(["disabled"])
            on_card(box)

        for card in (keys_box, pool_box, len_box, src_box, via_box, hear_box, fr):
            on_card(card)
        bottom = ttk.Frame(win, padding=(12, 10, 12, 12))
        bottom.grid(row=1, column=0, sticky="we")
        ttk.Button(bottom, text="Reset this tab", command=reset).pack(side="left")
        ttk.Button(bottom, text="Cancel", command=close).pack(side="right")
        ttk.Button(bottom, text="Save", style="Accent.TButton", command=save).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        refresh_buttons()
        show_pool()
        show_via()
        show_ready(win)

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
        show_ready(win)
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
            for kept in (original_backup_path, volume_base_path):
                if os.path.exists(kept(old)):
                    os.replace(kept(old), kept(new_path))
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
        pats = " ".join("*" + e for e in (*AUDIO_EXTS, PACK_EXT))
        paths = filedialog.askopenfilenames(parent=self.root, title="Import audio files",
                                            filetypes=[("Audio files and clip packs", pats), ("All files", "*.*")])
        if paths:
            self.import_files(list(paths))

    def backup_dialog(self):
        from tkinter import filedialog
        if getattr(self, "_backup_busy", False):
            return
        out = filedialog.asksaveasfilename(
            parent=self.root, title="Save the backup somewhere safe (another drive, USB stick, OneDrive...)",
            initialfile=f"Soundpad Recorder backup {datetime.now():%Y-%m-%d}{BACKUP_EXT}",
            defaultextension=BACKUP_EXT, filetypes=[("Soundpad Recorder backup", "*" + BACKUP_EXT)])
        if out:
            self.start_backup(out)

    def start_backup(self, out):
        self._backup_busy = True
        self.set_status("Backing up...", "black")
        st = json.loads(json.dumps(self.st))          # a snapshot, so new clips can't change it halfway

        def work():
            try:
                done, missing = write_backup(st, out)
                self.set_status(f"Backed up {done} clip{'s' if done != 1 else ''} + settings ✓", "green")
                text = (f"Backup saved:\n{out}\n\n{done} clip{'s' if done != 1 else ''}, your hotkeys and settings "
                        f"({os.path.getsize(out) / 1e6:.1f} MB).\n\nKeep it on another drive or in the cloud, so it "
                        "survives if this one fails.")
                if missing:
                    text += (f"\n\n⚠ {len(missing)} not included, because the file can't be read:\n  "
                             + "\n  ".join(missing[:8]))
                self.ui_q.put(("info", text))
            except Exception as e:
                self.set_status("Backup failed", "orange")
                self.ui_q.put(("error", f"The backup couldn't be saved:\n{e}"))
            finally:
                self._backup_busy = False
        threading.Thread(target=work, daemon=True).start()

    def restore_dialog(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(parent=self.root, title="Choose a Soundpad Recorder backup",
                                          filetypes=[("Soundpad Recorder backup", "*" + BACKUP_EXT),
                                                     ("All files", "*.*")])
        if path:
            self.ask_restore(path)

    def ask_restore(self, path):
        if getattr(self, "_backup_busy", False):
            return
        try:
            info = read_backup_info(path)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"That backup can't be used:\n{e}")
            return
        n = len(info["clips"])
        ans = messagebox.askyesnocancel(APP_NAME, (
            f"Backup from {info.get('created', 'an unknown date')} with {n} clip{'s' if n != 1 else ''}.\n\n"
            "Clips you already have are kept, and nothing is deleted.\n\n"
            "Bring back the settings too (record keys, clip lengths, options)?\n\n"
            "Yes = clips + settings\nNo = only the clips"))
        if ans is not None:
            self.start_restore(path, ans)

    def start_restore(self, paths, with_settings):
        self._backup_busy = True
        paths = [paths] if isinstance(paths, str) else paths
        self.set_status("Adding clips...", "black")

        def work():
            try:
                r = {"files": [], "same": 0, "rekeyed": [], "failed": []}
                pack = paths[0].lower().endswith(PACK_EXT)
                try:
                    for path in paths:
                        for k, v in restore_backup(self.st, path, with_settings, self.next_free_hotkey).items():
                            r[k] += v
                finally:                          # keep whatever came back, even if it stopped halfway
                    save_state(self.st)
                    self.ui_q.put(("call", self.after_restore))
                for f in r["files"]:
                    try:
                        self.sp.add(f)
                    except Exception:
                        break                     # Soundpad closed: each clip is added on its first play
                bits = [f"{len(r['files'])} clip{'s' if len(r['files']) != 1 else ''} {'added' if pack else 'restored'}"]
                if r["same"]:
                    bits.append(f"{r['same']} already here")
                self.set_status(", ".join(bits) + (" + settings" if with_settings else "") + " ✓", "green")
                text = ",\n".join(bits) + (".\nYour settings are back too." if with_settings else ".")
                if r["rekeyed"]:
                    text += ("\n\nThese got a different hotkey, because theirs was in use:\n  "
                             + "\n  ".join(r["rekeyed"][:8]))
                if r["failed"]:
                    text += "\n\n⚠ Couldn't be restored:\n  " + "\n  ".join(r["failed"][:8])
                self.ui_q.put(("info", text))
            except Exception as e:
                self.set_status("Couldn't add the clips", "orange")
                self.ui_q.put(("error", f"The clips couldn't be brought in:\n{e}"))
            finally:
                self._backup_busy = False
        threading.Thread(target=work, daemon=True).start()

    def after_restore(self):
        if self.buffer:
            self.buffer.keep = self.keep_seconds()
        said, color = self.status.get(), self.status_lbl.cget("fg")
        self.update_keys_label()                       # (this resets the status line)
        self.status.set(said)
        self.status_lbl.config(fg=color)
        self.register_hotkeys()
        self.refresh_list()

    def import_files(self, paths):
        saved = [p for p in paths if p.lower().endswith((BACKUP_EXT, PACK_EXT))]
        if saved:                          # a backup or a friend's clip pack dropped onto the window
            packs = [p for p in saved if p.lower().endswith(PACK_EXT)]
            if packs:
                self.ask_packs(packs)
            else:
                self.ask_restore(saved[0])
            paths = [p for p in paths if p not in saved]
            if not paths:
                return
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

    def quit(self):
        self._closing = True
        self.mic_player.stop()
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


# Number pad keys have the same scan code as other keys (pad 1 = End, and the keyboard library
# also files it under "1"), so they get names of their own: "num 1", "num star", ...
_PAD_KEYS = {82: "num 0", 79: "num 1", 80: "num 2", 81: "num 3", 75: "num 4", 76: "num 5", 77: "num 6",
             71: "num 7", 72: "num 8", 73: "num 9", 55: "num star", 74: "num minus", 78: "num plus",
             83: "num dot", 53: "num slash", 28: "num enter"}
_PAD_SCANS = {name: code for code, name in _PAD_KEYS.items()}
_VK_NAMES.update({"num star": 0x6A, "num plus": 0x6B, "num minus": 0x6D, "num dot": 0x6E, "num slash": 0x6F,
                  "num enter": 0x10D})                       # (Windows has no code of its own for pad Enter)


def event_key(e):
    """Name of the key in a keyboard event; for number pad keys the pad name."""
    if getattr(e, "is_keypad", False) and e.scan_code in _PAD_KEYS:
        return _PAD_KEYS[e.scan_code]
    name = (e.name or "").lower()
    if len(name) == 1 and (e.scan_code or 0) > 0:          # Shift+1 arrives as "!": use what's on the key
        plain = ctypes.windll.user32.MapVirtualKeyW(ctypes.windll.user32.MapVirtualKeyW(e.scan_code, 1), 2) & 0xFFFF
        name = chr(plain).lower() if plain > 32 else name
    return "plus" if name == "+" else name


def join_combo(names):
    """['shift', 'a', 'left ctrl'] -> 'ctrl+shift+a'."""
    mods = {_MOD_NAMES[n] for n in names if n in _MOD_NAMES}
    return "+".join([m for m in ("ctrl", "alt", "shift", "windows") if m in mods]
                    + sorted({n for n in names if n and n not in _MOD_NAMES},
                             key=lambda n: (len(n) == 1 or n.startswith("num "), n)))      # f9+1, not 1+f9


def hotkey_codes(combo):
    """What to give keyboard.add_hotkey for this combo (a list: each one is added).
    Number pad keys go by scan code, as its names can't say which 1. F13-F24 are added twice: some
    macro pad software sends them without a scan code, and the library then reports minus the key code.
    (Always flat tuples: it misreads nested ones as a separate hotkey per key.)"""
    out = [()]
    for k in combo.split("+"):
        ways = [_PAD_SCANS.get(k, k)]
        if re.fullmatch(r"f(1[3-9]|2[0-4])", k):
            ways.append(-_vk_of(k))
        out = [o + (w,) for o in out for w in ways]
    return ["+".join(o) if all(isinstance(k, str) for k in o) else o for o in out]


def pad_check(combo, pad_combos):
    """Number pad keys share scan codes with other keys (pad 1 = End, and also counts as "1").
    Returns a function that tells, while the keys are down, if it's really this combo."""
    parts = combo.split("+")
    want = {}                             # scan code -> on the pad? (when that key is down)
    for k in parts:
        if k in _PAD_SCANS:
            want[_PAD_SCANS[k]] = True
            continue
        try:
            shared = [c for c in keyboard.key_to_scan_codes(k) if c in _PAD_KEYS]
        except Exception:
            continue
        for c in shared:
            twin = {_PAD_KEYS[c]} | (set(parts) - {k})
            if any(set(p.split("+")) == twin for p in pad_combos):
                want[c] = None if k in "0123456789.,*" else False      # that pad key has its own job
            elif k in "0123456789.,*":
                want[c] = True            # a plain 1 also works on the pad, but not from End

    def ok():
        try:
            down = {e.scan_code: bool(e.is_keypad) for e in list(keyboard._pressed_events.values())}
        except Exception:
            return True
        return all(c not in down or down[c] is on for c, on in want.items())
    return ok


def key_id(combo):
    return combo_id(combo) or (frozenset(combo.split("+")) if combo else None)


# ---- which hotkeys new clips get
_LETTERS = "qwertyuiopasdfghjklzxcvbnm"
KEY_SETS = {"both": ("Numbers, then letters", [*"1234567890", *_LETTERS]),
            "numbers": ("Numbers (1-0)", [*"1234567890"]),
            "letters": ("Letters (Q-M)", [*_LETTERS]),
            "fkeys": ("F1-F12", [f"f{i}" for i in range(1, 13)]),
            "extra": ("F13-F24 (extra keys)", [f"f{i}" for i in range(13, 25)]),
            "pad": ("Number pad (0-9)", [f"num {i}" for i in range(1, 10)] + ["num 0"])}


def rule_keys(hold, keys):
    """The list of hotkeys a rule makes, e.g. ('alt+shift', 'letters') -> alt+shift+q, ..."""
    hold = [k for k in (hold or "").split("+") if k]
    if "shift" in hold and keys == "pad":
        return []                                   # Windows turns Shift + pad into arrows, End, ...
    return [join_combo([*hold, k]) for k in KEY_SETS.get(keys, KEY_SETS["both"])[1]
            if k not in hold and not (k == "f4" and "alt" in hold and "ctrl" not in hold)]      # closes windows


def hold_boxes(st):
    """What the rule's two "hold" boxes show. (v1.21 only saved them joined together.)"""
    if len(st["pool_hold"]) == 2:
        return [str(k or "") for k in st["pool_hold"]]
    first, _, rest = st["pool_mods"].partition("+")
    return [first, rest]


def key_list_warning(keys):
    """What could go wrong with these hotkeys, in one line ('' = nothing)."""
    ids = [i for i in map(combo_id, keys) if i]
    typing = [k for k, i in zip(keys, map(combo_id, keys))
              if i and not i[0] - {"shift"} and (0x30 <= i[1] <= 0x5A or 0x60 <= i[1] <= 0x6F
                                                 or 0xBA <= i[1] <= 0xDE or i[1] in (0x20, 0x0D, 0x08, 0x09, 0x10D))]
    if typing:
        return f"Clips will also play while you type (e.g. {keyname(typing[0])}). Hold Ctrl or Alt to avoid that."
    if any(m == {"ctrl"} and 0x41 <= vk <= 0x5A for m, vk in ids):
        return "Ctrl + a letter is copy, paste, save... in most apps. Add Alt or Shift to avoid that."
    if any(m == {"alt"} and 0x60 <= vk <= 0x69 for m, vk in ids):
        return "Alt + number pad types symbols in Windows. Add Ctrl to avoid that."
    if any("windows" in m for m, _ in ids):
        return "Windows uses many Win + key shortcuts itself, and those would happen too."
    try:
        languages = _u32.GetKeyboardLayoutList(0, None)
    except Exception:
        languages = 1
    if languages > 1 and any(m == {"alt", "shift"} for m, _ in ids):
        return "Windows may switch your keyboard language on Alt+Shift. Add Ctrl if that bothers you."
    return ""


def same_key(a, b):
    if not a or not b:
        return False
    ia, ib = combo_id(a), combo_id(b)
    return key_id(a) == key_id(b) if ia is None or ib is None else ia == ib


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
    """'ctrl+alt+num 1' -> 'Ctrl+Alt+Num 1'."""
    return "+".join(p.title() for p in k.split("+")) if k else "Not set"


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
    "1.24.1": "• The More menu and the right-click menu now match the rest of the app",
    "1.25": "• New (beta): clips can play straight into your mic, without Soundpad\n"
            "   - turn it on in Settings → Playback. Soundpad stays the default\n"
            "   - Windows asks for permission once, and sound cuts out for a few seconds\n"
            "   - pick where you hear clips, and how loud they are for you and for others\n"
            "   - switching back to Soundpad puts your mic back as it was",
    "1.24": "• New look for the main window: clearer status, more room for clip names\n"
            "• Settings: cleaner tabs, and the next hotkeys are shown as keys\n"
            "• The update bar isn't yellow any more: yellow is only for favorites",
    "1.23.1": "• Fixed: the clip editor opened with white boxes that filled in slowly.\n"
              "   Windows now appear all at once, fully drawn",
    "1.23": "• New look for the clip editor: a bigger waveform, and effects sorted into\n"
            "   Audio, Voice and Creative\n"
            "• Cleaner buttons, tick boxes and sliders everywhere\n"
            "• Windows 11: the modern Segoe UI Variable font",
    "1.22": "• Keys for new clips: the keys you hold are now two boxes you can set to any key\n"
            "   (Settings → Hotkeys: click a box and press the key, or Off to hold just one)",
    "1.21": "• Choose which hotkeys new clips get: Settings → Hotkeys → Keys for new clips.\n"
            "   Make a rule (like Alt+Shift+a letter), or record your own block of keys\n"
            "   from a macro pad or a keyboard with extra keys\n"
            "• Number pad keys can now be separate from the normal number keys\n"
            "• Fixed: Ctrl+Alt+an arrow key (or End, Home...) could play a clip on Ctrl+Alt+a number\n"
            "• Settings are sorted into tabs: Hotkeys, Recording and App",
    "1.20": "• Volume per clip: double-click a clip's Volume, or right-click → Volume...\n"
            "• Share with friends: select clips → right-click → Share with friends...\n"
            "   They drag the file onto their app (v1.20 or newer)\n"
            "• Tags: right-click → Tags. Once you have one, a filter appears by the search box\n"
            "• Reminder: drag audio files or whole folders onto the window to import them",
    "1.19": "• Live sound meter next to \"Listening\": it moves when the app can hear your PC,\n"
            "   so you can see it's working before you need a clip\n"
            "• More ▾ → Back up everything: all clips, hotkeys and settings in one file\n"
            "• More ▾ → Restore from backup: brings them back, on this PC or a new one.\n"
            "   It never deletes or overwrites clips you already have\n"
            "• The app still opens if the drive with your clips folder is missing",
    "1.18": "• Fixed: after switching speakers / headset, the app kept recording the old one\n"
            "   (\"no PC audio in the buffer\"). It now follows Windows within a few seconds\n"
            "• New: Settings → What to record → Speaker to record. Leave it on Windows'\n"
            "   default speaker, or pick a specific one",
    "1.17": "• Back to playing your sounds through Soundpad (the Steam app), like v1.13.\n"
            "   The built-in player / virtual mic from v1.14-1.16 has been removed.\n"
            "• Auto-tune, Crowd and all other effects and presets are still here",
    "1.13": "• New effect: Auto-tune - pick a note (C to B) and the voice is held on it,\n"
            "   or tick Key's scale to snap to that key's notes like a singer\n"
            "• New effect: Crowd - sounds like lots of people saying it. People = how many,\n"
            "   Spread = how out of sync they are\n"
            "• 10 new presets: Auto-tune (one note), Auto-tune robot, Auto-tune singer,\n"
            "   Auto-tune chipmunk, Crowd, Small group, Stadium crowd, Angry mob, Choir,\n"
            "   Chipmunk army",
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
    "bg": "#17191d",        # window
    "panel": "#22252b",     # list, inputs, buttons, cards
    "panel_hi": "#2d3139",  # hover / headings
    "border": "#363b45",
    "track": "#434954",     # the empty part of a slider
    "cut": "#121417",       # trimmed-off part of the waveform
    "fg": "#e6e8ec",
    "muted": "#9298a3",
    "accent": "#e7474f",    # red: main button, selection, what's switched on
    "accent_hi": "#f2626a",
    "sel": "#5a2227",       # selected rows
    "green": "#4ade80",     # working / listening
    "orange": "#fb923c",    # warnings
    "fav": "#fcd34d",       # favorites
    "red": "#f87171",
    "banner_bg": "#2d3139",   # the update bar
    "banner_fg": "#e6e8ec",
}
STATUS_COLORS = {"black": C["fg"], "green": C["green"], "orange": C["orange"], "red": C["red"]}


UI_FONT = UI_HEAD = "Segoe UI"       # Windows 11 has a newer version of it, see apply_dark_theme


def _rgb(c):
    return np.array([int(c[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)


def draw_shape(root, w, h, r, fill, border=None, mark=None):
    """A smooth rounded box as a see-through PNG image. (Drawn here because an update is only
    this one file.) mark: "tick" or "dot" in white."""
    import base64
    import struct
    import zlib
    y, x = np.mgrid[0:h, 0:w].astype(np.float32) + 0.5
    qx, qy = np.abs(x - w / 2) - w / 2 + r, np.abs(y - h / 2) - h / 2 + r
    d = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - r    # < 0 inside
    alpha = np.clip(0.5 - d, 0, 1)
    inner = np.clip(-0.5 - d, 0, 1)[..., None]
    rgb = _rgb(border or fill) * (1 - inner) + _rgb(fill) * inner
    if mark:
        if mark == "dot":
            m = np.hypot(x - w / 2, y - h / 2) - w * 0.2
        else:
            pts, m = [(0.25, 0.52), (0.43, 0.70), (0.76, 0.32)], 99.0
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                ax, ay, bx, by = ax * w, ay * h, bx * w, by * h
                t = np.clip(((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2), 0, 1)
                m = np.minimum(m, np.hypot(x - ax - t * (bx - ax), y - ay - t * (by - ay)) - w * 0.06)
        m = np.clip(0.5 - m, 0, 1)[..., None]
        rgb = rgb * (1 - m) + 255 * m
    px = np.dstack([rgb, alpha * 255]).round().astype(np.uint8)
    raw = b"".join(b"\0" + row.tobytes() for row in px)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return tk.PhotoImage(master=root, data=base64.b64encode(png))


def rounded_style(root, s, k):
    """Rounded buttons, cards, tick boxes and radio buttons. k = display scale (1 = 100%)."""
    art = root.art = {}                      # Tk forgets images nobody holds on to

    def px(n):
        return max(1, round(n * k))

    # Windows repeats the middle of these images to fill a button or card. Keep the middle big:
    # with a small one a card takes thousands of copies, and drawing it a quarter of a second.
    def box(name, fill, border, size=96, r=6, mark=None):
        art[name] = draw_shape(root, px(size), px(size), px(r), fill, border, mark)
        return art[name]
    for style, fill, hover, down, line in (("TButton", C["panel"], C["panel_hi"], C["border"], C["border"]),
                                           ("Card.TButton", C["panel_hi"], C["border"], C["track"], C["track"]),
                                           ("Accent.TButton", C["accent"], C["accent_hi"], C["sel"], C["accent"])):
        el = "Round" + style.replace(".", "") + ".button"
        s.element_create(el, "image", box(style, fill, line),
                         ("disabled", box(style + "off", C["bg"], C["panel_hi"])),
                         ("pressed", box(style + "down", down, line)),
                         ("active", box(style + "hover", hover, line)),
                         ("focus", box(style + "focus", fill, C["fg"])),
                         border=px(8), padding=0, sticky="nswe", width=px(24), height=px(24))
        s.layout(style, [(el, {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})]})])
    s.element_create("Round.card", "image", box("card", C["panel"], C["border"], 160, 8), border=px(10),
                     padding=0, sticky="nswe", width=px(24), height=px(24))
    s.layout("Card.TFrame", [("Round.card", {"sticky": "nswe"})])
    # hotkeys drawn as keys
    for style, fill, line in (("Key", C["panel_hi"], C["track"]), ("KeyNext", C["sel"], C["accent"]),
                              ("KeyThen", C["panel_hi"], C["border"])):
        el = f"Round.{style}"
        s.element_create(el, "image", box(style, fill, line, r=5), border=px(6), padding=0, sticky="nswe",
                         width=px(18), height=px(18))
        s.layout(style + ".TLabel", [(el, {"sticky": "nswe", "children": [
            ("Label.padding", {"sticky": "nswe", "children": [("Label.label", {"sticky": ""})]})]})])
    # tabs: plain text, with a red line under the open one
    for name, bg, mark in (("tab", C["bg"], C["bg"]), ("tabhover", C["panel"], C["panel"]), ("tabon", C["bg"], C["accent"])):
        im = art[name] = tk.PhotoImage(master=root, width=px(96), height=px(40))
        im.put(bg, to=(0, 0, px(96), px(40)))
        im.put(mark, to=(0, px(40) - px(3), px(96), px(40)))
    s.element_create("Line.tab", "image", art["tab"], ("selected", art["tabon"]), ("active", art["tabhover"]),
                     border=(1, 1, 1, px(4)), padding=0, sticky="nswe", width=px(20), height=px(20))
    s.layout("TNotebook.Tab", [("Line.tab", {"sticky": "nswe", "children": [
        ("Notebook.padding", {"sticky": "nswe", "children": [("Notebook.label", {"sticky": ""})]})]})])
    s.configure("TNotebook", background=C["bg"], bordercolor=C["bg"], lightcolor=C["bg"], darkcolor=C["bg"],
                borderwidth=0, tabmargins=(6, 0, 0, 0))
    s.configure("TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=(16, 7), font=(UI_FONT, 10, "bold"))
    s.map("TNotebook.Tab", background=[], padding=[], expand=[], lightcolor=[], bordercolor=[],
          foreground=[("selected", C["fg"]), ("active", C["fg"])])
    # slim scrollbar without arrows
    s.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    for kind, r, mark in (("check", 4, "tick"), ("radio", 8, "dot")):
        el = f"Round.{kind}"
        s.element_create(el, "image", box(kind, C["panel"], C["muted"], 16, r),
                         ("disabled", "selected", box(kind + "offon", C["border"], C["border"], 16, r, mark)),
                         ("disabled", box(kind + "off", C["bg"], C["border"], 16, r)),
                         ("selected", "active", box(kind + "onhover", C["accent_hi"], C["accent_hi"], 16, r, mark)),
                         ("selected", box(kind + "on", C["accent"], C["accent"], 16, r, mark)),
                         ("active", box(kind + "hover", C["panel_hi"], C["fg"], 16, r)),
                         ("focus", box(kind + "focus", C["panel"], C["fg"], 16, r)),
                         padding=0, sticky="w", width=px(22))
        cls = "Checkbutton" if kind == "check" else "Radiobutton"
        s.layout("T" + cls, [(cls + ".padding", {"sticky": "nswe", "children": [
            (el, {"side": "left", "sticky": ""}), (cls + ".label", {"side": "left", "sticky": "nswe"})]})])
    for size, name, fill in ((14, "thumb", "#ffffff"), (14, "thumb_off", C["muted"]), (16, "thumb_hi", "#ffffff")):
        box(name, fill, fill, size, size / 2)


class Slider(tk.Canvas):
    """A slider with a round handle and a filled track (used like ttk.Scale).
    set_on(False) greys it out while its effect is off; it can still be dragged."""

    def __init__(self, parent, from_, to, variable, length=120, command=None, bg=None):
        self.k = parent._root().ui_scale
        self.w, self.h = round(length * self.k), round(20 * self.k)
        super().__init__(parent, width=self.w, height=self.h, bg=bg or C["bg"], highlightthickness=0,
                         cursor="hand2", takefocus=1)
        self.lo, self.hi, self.var, self.command = from_, to, variable, command
        self.art, self.on, self.hot = parent._root().art, True, False
        self.pad = round(9 * self.k)
        self.trace = variable.trace_add("write", lambda *a: self.draw())
        self.bind("<Button-1>", self.move)
        self.bind("<B1-Motion>", self.move)
        for seq, step in (("<Left>", -1), ("<Down>", -1), ("<Right>", 1), ("<Up>", 1)):
            self.bind(seq, lambda e, d=step: self.set(self.var.get() + d * self.key_step()))
        for seq, hot in (("<Enter>", True), ("<Leave>", False), ("<FocusIn>", True), ("<FocusOut>", False)):
            self.bind(seq, lambda e, h=hot: self.heat(h))
        self.bind("<Destroy>", lambda e: self.forget_var())
        self.draw()

    def key_step(self):
        return 1 if self.hi - self.lo > 5 else 0.05

    def forget_var(self):
        try:
            self.var.trace_remove("write", self.trace)
        except Exception:
            pass

    def heat(self, hot):
        self.hot = hot
        self.draw()

    def set_on(self, on):
        if on != self.on:
            self.on = on
            self.draw()

    def move(self, e):
        self.set(self.lo + (e.x - self.pad) / (self.w - 2 * self.pad) * (self.hi - self.lo))

    def set(self, value):
        self.var.set(max(self.lo, min(self.hi, value)))
        if self.command:
            self.command(self.var.get())

    def draw(self):
        self.delete("all")
        frac = max(0.0, min(1.0, (float(self.var.get()) - self.lo) / (self.hi - self.lo)))
        x, y, a = self.pad + frac * (self.w - 2 * self.pad), self.h / 2, self.pad
        wide = max(2, round(4 * self.k))
        # from the middle when 0 is in the middle (volume, pitch)
        zero = self.pad + (0 - self.lo) / (self.hi - self.lo) * (self.w - 2 * self.pad) if self.lo < 0 < self.hi else a
        self.create_line(a, y, self.w - a, y, fill=C["track"], width=wide, capstyle="round")
        if abs(x - zero) > 1:
            self.create_line(zero, y, x, y, fill=C["accent"] if self.on else C["muted"], width=wide, capstyle="round")
        self.create_image(x, y, image=self.art["thumb_hi" if self.hot else "thumb" if self.on else "thumb_off"])


def apply_dark_theme(root):
    global UI_FONT, UI_HEAD
    fonts = root.tk.splitlist(root.tk.call("font", "families"))
    if "Segoe UI Variable Text" in fonts and "Segoe UI Variable Display" in fonts:
        UI_FONT, UI_HEAD = "Segoe UI Variable Text", "Segoe UI Variable Display"
    s = ttk.Style(root)
    s.theme_use("clam")
    root.ui_scale = max(1.0, root.winfo_fpixels("1i") / 96)
    s.configure(".", background=C["bg"], foreground=C["fg"], fieldbackground=C["panel"],
                bordercolor=C["border"], lightcolor=C["panel"], darkcolor=C["panel"],
                troughcolor=C["panel"], selectbackground=C["sel"], selectforeground=C["fg"],
                insertcolor=C["fg"], font=(UI_FONT, 9))
    s.configure("TButton", padding=(10, 5))                                     # (shapes: rounded_style)
    s.map("TButton", background=[], foreground=[("disabled", C["muted"])])
    s.configure("Card.TButton", background=C["panel"])
    s.configure("Card.Accent.TButton", background=C["panel"])
    s.configure("Banner.TButton", background=C["banner_bg"])
    s.configure("Banner.Accent.TButton", background=C["banner_bg"])
    s.configure("Accent.TButton", foreground="#ffffff", font=(UI_FONT, 9, "bold"))
    try:      # row height from the real font size, so rows don't overlap on scaled (125-200%) displays
        line = int(root.tk.call("font", "metrics", f"{{{UI_FONT}}} 9", "-linespace"))
    except Exception:
        line = 16
    s.configure("Treeview", background=C["panel"], fieldbackground=C["panel"], foreground=C["fg"],
                font=(UI_FONT, 10), rowheight=max(28, int(line * 1.75)), borderwidth=0)
    s.map("Treeview", background=[("selected", C["sel"])], foreground=[("selected", "#ffffff")])
    s.configure("Treeview.Heading", background=C["panel_hi"], foreground=C["muted"], relief="flat",
                font=(UI_FONT, 9, "bold"))
    s.map("Treeview.Heading", background=[("active", C["border"])])
    s.configure("TCheckbutton", background=C["bg"], indicatorbackground=C["panel"],
                indicatorforeground=C["accent"])
    s.map("TCheckbutton", background=[("active", C["bg"])])
    s.configure("TSpinbox", fieldbackground=C["panel"], arrowcolor=C["fg"], background=C["panel"])
    s.configure("Vertical.TScrollbar", background=C["track"], gripcount=0, arrowsize=11, borderwidth=0,
                bordercolor=C["panel"], lightcolor=C["track"], darkcolor=C["track"])
    s.map("Vertical.TScrollbar", background=[("disabled", C["panel"]), ("active", C["muted"])],
          lightcolor=[("disabled", C["panel"])], darkcolor=[("disabled", C["panel"])])
    s.configure("TRadiobutton", background=C["bg"], indicatorbackground=C["panel"],
                indicatorforeground=C["accent"])
    s.map("TRadiobutton", background=[("active", C["bg"])])
    s.configure("TEntry", fieldbackground=C["panel"], foreground=C["fg"])
    s.configure("TCombobox", fieldbackground=C["panel"], background=C["panel"], foreground=C["fg"],
                arrowcolor=C["fg"])
    s.map("TCombobox", fieldbackground=[("readonly", C["panel"])], foreground=[("readonly", C["fg"])])
    rounded_style(root, s, root.ui_scale)
    s.configure("CardIn.TFrame", background=C["panel"])
    for w in ("TLabel", "TCheckbutton", "TRadiobutton"):               # the same things on a card
        s.configure("Card." + w, background=C["panel"])
        s.map("Card." + w, background=[("active", C["panel"])])
    s.configure("Card.TCombobox", fieldbackground=C["bg"], background=C["panel_hi"])
    s.map("Card.TCombobox", fieldbackground=[("readonly", C["bg"])], foreground=[("readonly", C["fg"])])
    s.configure("Key.TLabel", background=C["panel"], font=(UI_FONT, 9, "bold"), padding=(7, 2))
    s.configure("KeyNext.TLabel", background=C["panel"], font=(UI_FONT, 11, "bold"), padding=(10, 4))
    s.configure("KeyThen.TLabel", background=C["panel"], font=(UI_FONT, 9), foreground=C["muted"], padding=(8, 3))
    s.configure("Card.TSpinbox", fieldbackground=C["bg"], background=C["panel_hi"])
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


def section(parent, row, title, hint=""):
    """A titled card. Fill it with plain widgets, then on_card(it) gives them the card's colours."""
    head = ttk.Frame(parent)
    head.grid(row=2 * row, column=0, sticky="we", padx=14, pady=(8, 3))
    ttk.Label(head, text=title, font=(UI_FONT, 10, "bold")).pack(side="left")
    ttk.Label(head, text=hint, foreground=C["muted"]).pack(side="left", padx=(10, 0))
    card = ttk.Frame(parent, style="Card.TFrame", padding=(14, 9))
    card.grid(row=2 * row + 1, column=0, sticky="we", padx=12)
    return card


def on_card(card):
    for w in card.winfo_children():
        kind = w.winfo_class()
        if kind == "Label":
            w.config(bg=C["panel"])
        elif kind == "Listbox":
            w.config(bg=C["bg"])
        elif kind == "TFrame" and not str(w.cget("style")):
            w.config(style="CardIn.TFrame")
        elif kind in ("TLabel", "TCheckbutton", "TRadiobutton", "TButton", "TSpinbox", "TCombobox") \
                and not str(w.cget("style")):
            w.config(style="Card." + kind)
        on_card(w)


def show_ready(win):
    """Show a window that was built hidden, once everything in it is drawn (no white boxes filling in)."""
    dark_titlebar(win)

    def cloak(on):                              # DWMWA_CLOAK: open and drawing, but not on screen yet
        try:
            v = ctypes.c_int(on)
            return ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 13, ctypes.byref(v), 4) == 0
        except Exception:
            return False
    hwnd = _u32.GetParent(c_void_p(win.winfo_id()))
    cloak(1)
    try:
        win.deiconify()
        win.update()
    finally:
        cloak(0)


def work_area(x, y):
    """(left, top, right, bottom) of the usable part of the monitor at this point."""
    try:
        dll = ctypes.WinDLL("user32")
        dll.MonitorFromPoint.restype, dll.MonitorFromPoint.argtypes = c_void_p, [c_longlong, c_uint]
        dll.GetMonitorInfoW.argtypes = [c_void_p, c_void_p]
        info = (c_long * 10)(40)
        mon = dll.MonitorFromPoint((int(y) << 32) | (int(x) & 0xFFFFFFFF), 2)
        if dll.GetMonitorInfoW(mon, info):
            return tuple(info[5:9])
    except Exception:
        pass
    return None


class PopupMenu:
    """Shows a tk.Menu in the app's own style. (Windows draws tk menus itself, with a light border.)
    The tk.Menu stays the source of labels, states and commands."""

    def __init__(self, menu, x, y, right=False, parent=None):
        self.menu, self.parent, self.child, self.hot, self.timer = menu, parent, None, None, None
        self.top = parent.top if parent else self
        if menu.cget("postcommand"):
            menu.tk.call(menu.cget("postcommand"))
        root = menu._root()
        k = root.ui_scale
        if not parent:
            old = getattr(root, "popup", None)
            if old:
                old.close()
            root.popup, self.current, self.before = self, self, root.focus_get()
        self.win = win = tk.Toplevel(parent.win if parent else root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)

        # ---- the rows
        font, pad, row, sep = (UI_FONT, 9), round(5 * k), round(28 * k), round(9 * k)
        wide = lambda text: int(menu.tk.call("font", "measure", font, text))
        self.rows, y0, need = [], pad, 0                      # rows: (menu index, kind, enabled, top)
        last = menu.index("end")
        entries = []
        for i in range(0 if last is None else last + 1):
            kind = menu.type(i)
            if kind == "separator":
                entries.append((None, y0))
                y0 += sep
                continue
            label, _, keys = menu.entrycget(i, "label").partition("   ")            # "Rename...   F2"
            ticked = kind == "checkbutton" and str(menu.getvar(str(menu.entrycget(i, "variable")))) in ("1", "True", "true")
            entries.append(((label, keys.strip(), ticked, kind), y0))
            self.rows.append((i, kind, str(menu.entrycget(i, "state")) != "disabled", y0))
            need = max(need, wide(label) + (wide(keys) + round(24 * k) if keys or kind == "cascade" else 0))
            y0 += row
        self.row, self.h = row, y0 + pad
        tick = round(20 * k) if any(r[1] == "checkbutton" for r in self.rows) else 0
        self.w = max(round(170 * k), need + tick + round(36 * k))

        # ---- where it goes: always completely on screen
        l, t, r, b = work_area(x, y) or (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
        shown = min(self.h, b - t - 16)                       # very long: the mouse wheel scrolls it
        if right:
            x -= self.w
        if x + self.w > r:
            x = (parent.win.winfo_rootx() - self.w + 4) if parent else r - self.w
        if y + shown > b:
            y = max(t, (b if parent else min(y, b)) - shown)
        self.cv = cv = tk.Canvas(win, width=self.w, height=shown, bg=C["panel"], highlightthickness=0,
                                 scrollregion=(0, 0, self.w, self.h), yscrollincrement=row)
        cv.pack()
        win.geometry(f"{self.w}x{shown}+{int(max(l, x))}+{int(y)}")
        self.glow = draw_shape(root, self.w - 2 * pad, row, round(5 * k), C["border"])
        self.hi = cv.create_image(pad, -100, image=self.glow, anchor="nw")
        for item, top in entries:
            if item is None:
                cv.create_line(pad * 2, top + sep // 2, self.w - pad * 2, top + sep // 2, fill=C["border"])
                continue
            label, keys, ticked, kind = item
            on = next(r[2] for r in self.rows if r[3] == top)
            mid, ink = top + row // 2, C["fg"] if on else C["track"]
            cv.create_text(pad * 3 + tick, mid, text=label, anchor="w", font=font, fill=ink)
            if ticked:
                cv.create_text(pad * 3, mid, text="✓", anchor="w", font=font, fill=C["accent_hi"])
            if keys or kind == "cascade":
                cv.create_text(self.w - pad * 3, mid, text=keys or "›", anchor="e", font=font,
                               fill=C["muted"] if on else C["track"])
        cv.bind("<Motion>", self.on_move)
        cv.bind("<Leave>", lambda e: None if self.child else self.light(None))
        cv.bind("<ButtonRelease-1>", self.on_click)
        if self.h > shown:
            cv.bind("<MouseWheel>", lambda e: (cv.yview_scroll(-1 if e.delta > 0 else 1, "units"), self.on_move(e)))
        self.round_corners()
        show_ready(win)
        if not parent and win.winfo_exists():
            win.grab_set()                                    # clicks elsewhere in the app come here: close
            win.focus_force()
            win.bind("<Button>", self.on_press)
            win.bind("<Key>", self.on_key)
            win.bind("<FocusOut>", lambda e: win.after(60, self.check_focus))

    def round_corners(self):
        """Windows 11: rounded with a thin border. Windows 10: just the border."""
        ok = False
        try:
            self.win.update_idletasks()
            hwnd = c_void_p(_u32.GetParent(c_void_p(self.win.winfo_id())))
            r, g, b = (int(C["track"][i:i + 2], 16) for i in (1, 3, 5))
            setattrib = ctypes.windll.dwmapi.DwmSetWindowAttribute
            ok = setattrib(hwnd, 33, byref(c_int(2)), 4) == 0             # DWMWA_WINDOW_CORNER_PREFERENCE
            setattrib(hwnd, 34, byref(c_int(r | g << 8 | b << 16)), 4)    # DWMWA_BORDER_COLOR
        except Exception:
            pass
        if not ok:
            self.cv.create_rectangle(0, 0, self.w - 1, self.h - 1, outline=C["track"])

    # ---- mouse
    def row_at(self, y):
        y = self.cv.canvasy(y)
        return next((n for n, r in enumerate(self.rows) if r[3] <= y < r[3] + self.row), None)

    def on_move(self, e):
        self.top.current = self
        n = self.row_at(e.y) if 0 <= e.x < self.w else None
        if n != self.hot:
            self.light(n)
            if self.timer:
                self.win.after_cancel(self.timer)
            self.timer = self.win.after(180, self.hover_done)

    def hover_done(self):
        """The mouse rested on a row: open its submenu, or close another row's."""
        self.timer = None
        if self.top.current is self and self.hot is not None:
            if self.rows[self.hot][1] == "cascade":
                self.open_child()
            else:
                self.close_child()

    def on_click(self, e):
        if self.hot is not None and self.row_at(e.y) == self.hot:
            self.run(self.hot)

    def on_press(self, e):
        p = self.top
        while p:
            w = p.win
            if w.winfo_exists() and (0 <= e.x_root - w.winfo_rootx() < w.winfo_width()
                                     and 0 <= e.y_root - w.winfo_rooty() < w.winfo_height()):
                return
            p = p.child
        self.top.close()

    def check_focus(self):
        try:
            gone = self.win.winfo_exists() and self.win.focus_displayof() is None    # another program is in front
        except Exception:
            gone = True
        if gone:
            self.close()

    # ---- keyboard
    def on_key(self, e):
        m = self.top.current
        if e.keysym in ("Down", "Up", "Tab"):
            able = [n for n, r in enumerate(m.rows) if r[2]]
            if able:
                step = -1 if e.keysym == "Up" else 1
                m.light(able[(able.index(m.hot) + step) % len(able)] if m.hot in able else able[0 if step > 0 else -1])
        elif e.keysym in ("Return", "space") and m.hot is not None:
            m.run(m.hot, by_key=True)
        elif e.keysym == "Right" and m.hot is not None and m.rows[m.hot][1] == "cascade":
            m.run(m.hot, by_key=True)
        elif e.keysym in ("Left", "Escape") and m.parent:
            self.top.current = m.parent
            m.parent.close_child()
        elif e.keysym == "Escape":
            self.top.close()
        return "break"

    # ---- doing it
    def light(self, n):
        self.hot = n if n is not None and self.rows[n][2] else None
        x = self.cv.coords(self.hi)[0]
        self.cv.coords(self.hi, x, self.rows[self.hot][3] if self.hot is not None else -100)
        if self.hot is not None and self.h > self.cv.winfo_height():          # keep it in view (long menus)
            top = self.rows[self.hot][3]
            if top < self.cv.canvasy(0) or top + self.row > self.cv.canvasy(self.cv.winfo_height()):
                self.cv.yview_moveto(max(0, top - self.row) / self.h)

    def open_child(self):
        i, top = self.rows[self.hot][0], self.rows[self.hot][3]
        if self.child and self.child.index == i:
            return self.child
        self.close_child()
        sub = self.menu.nametowidget(self.menu.entrycget(i, "menu"))
        self.child = PopupMenu(sub, self.win.winfo_rootx() + self.w - 4,
                               self.win.winfo_rooty() + int(top - self.cv.canvasy(0)) - self.rows[0][3], parent=self)
        self.child.index = i
        return self.child

    def close_child(self):
        if self.child:
            self.child.close_child()
            self.child.win.destroy()
            self.child = None

    def run(self, n, by_key=False):
        i, kind, enabled, _ = self.rows[n]
        if not enabled:
            return
        if kind == "cascade":
            child = self.open_child()
            if by_key:
                self.top.current = child
                child.light(0)
            return
        self.top.close()
        self.menu.invoke(i)

    def close(self):
        root = self.menu._root()
        if getattr(root, "popup", None) is self:
            root.popup = None
        self.close_child()
        if self.win.winfo_exists():
            had_focus = self.win.focus_displayof() is not None
            self.win.destroy()
            try:
                if had_focus and self.before:
                    self.before.focus_force()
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
    if "--mic-setup" in sys.argv:           # our own admin helper (see run_mic_setup)
        raise SystemExit(mic_setup_main(sys.argv[sys.argv.index("--mic-setup") + 1:]))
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
    its update bar then offers the next update. Returns False if this isn't an installed update."""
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
                               "Your clips and settings are fine. The update bar will offer a fixed "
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
    return _kept_path(ORIG_DIR, path)


def _kept_path(folder, path):
    import hashlib
    h = hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()[:10]
    return os.path.join(folder, f"{os.path.splitext(os.path.basename(path))[0]} [{h}].wav")


# Volume per clip: Soundpad has no volume per sound, so the clip's file itself is made louder or
# quieter. The 100% version is kept here, so changing it again and again never loses quality.
VOL_DIR = os.path.join(DATA_DIR, "volumes")


def volume_base_path(path):
    return _kept_path(VOL_DIR, path)


def volume_source(path):
    """The clip at 100% volume."""
    base = volume_base_path(path)
    return base if os.path.exists(base) else path


def max_volume(audio):
    """Highest volume (%) that doesn't distort. At least 100, at most 400."""
    peak = int(np.abs(audio.astype(np.int32)).max()) if audio.size else 0
    return max(100, min(400, int(100 * 0.98 * 32767 / max(peak, 1))))


def set_clip_volume(clip, pct):
    """Rewrite the clip's file at pct % of its recorded volume. Returns the volume really used."""
    path = clip["path"]
    base = volume_base_path(path)
    audio, rate = read_wav16(volume_source(path))
    pct = max(5, min(int(pct), max_volume(audio)))
    if pct == clip.get("vol", 100):
        return pct
    clip.setdefault("added", os.stat(path).st_ctime)          # rewriting may reset the file's date
    made = False
    if not os.path.exists(base):
        os.makedirs(VOL_DIR, exist_ok=True)
        shutil.copyfile(path, base + ".tmp")
        os.replace(base + ".tmp", base)
        made = True
    try:
        write_wav16(path, audio if pct == 100 else
                    np.clip(np.rint(audio * (pct / 100)), -32768, 32767).astype(np.int16), rate)
    except Exception:
        if made:
            os.remove(base)
        raise
    if pct == 100:
        os.remove(base)
        clip.pop("vol", None)
    else:
        clip["vol"] = pct
    return pct


def forget_volume(clip):
    """The clip's file was replaced (edited / restored): what it is now counts as 100%."""
    clip.pop("vol", None)
    try:
        if os.path.exists(volume_base_path(clip["path"])):
            os.remove(volume_base_path(clip["path"]))
    except OSError as e:
        print("volume copy:", e)


def clean_tags(tags):
    """Tidy tag names: no #, no doubles, max 24 letters."""
    out = []
    for t in tags if isinstance(tags, (list, tuple)) else []:
        t = " ".join(str(t).replace(",", " ").split()).lstrip("# ")[:24].strip()
        if t and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out


# ------------------------------------------------------------- backup / restore
# A backup is a zip: backup.json (settings + clip list) and the .wav files.
BACKUP_EXT = ".sprbackup"
PACK_EXT = ".sprclips"             # the same kind of file, with only some clips: for friends
BACKUP_FORMAT = 1
MAX_CLIP_BYTES = 300_000_000       # refuse nonsense sizes in files that come from someone else
# only settings that make sense on another PC; never folders, clips or "already seen" flags
BACKUP_SETTINGS = [k for k in DEFAULTS if k not in ("save_dir", "clips", "seen_help",
                                                    "play_via", "fx_mic", "fx_mic_name", "hear_on")]     # this PC only


def _sha1(f):
    import hashlib
    h = hashlib.sha1()
    for block in iter(lambda: f.read(1 << 20), b""):
        h.update(block)
    return h.hexdigest()


def write_backup(st, out, pack=False):
    """Save st's clips + settings into the file `out`. Returns (clips saved, [titles not readable]).
    pack=True: for a friend - only sound, name, tags; no settings, hotkeys, dates or originals."""
    import zipfile
    tmp, done, missing = out + ".tmp", 0, []
    clips = []
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for i, c in enumerate(st["clips"]):
                try:
                    with open(c["path"], "rb") as f:
                        sha = _sha1(f)
                    entry = {"title": c["title"], "hotkey": c.get("hotkey"), "fav": bool(c.get("fav")),
                             "added": c.get("added") or os.stat(c["path"]).st_ctime,
                             "sha1": sha, "file": f"clips/{i:04d}.wav", "tags": c.get("tags") or []}
                    if pack:
                        entry = {k: entry[k] for k in ("title", "sha1", "file", "tags")}
                    z.write(c["path"], entry["file"])
                except OSError:
                    missing.append(c["title"])
                    continue
                orig = original_backup_path(c["path"])      # "Restore original" of an edited clip
                base = volume_base_path(c["path"])          # the clip at 100% volume
                if c.get("vol") and os.path.exists(base) and not pack:
                    entry.update(vol=c["vol"], base=f"volumes/{i:04d}.wav")
                    with open(base, "rb") as f:
                        entry["base_sha1"] = _sha1(f)
                    z.write(base, entry["base"])
                if os.path.exists(orig) and not pack:
                    entry["original"] = f"originals/{i:04d}.wav"
                    z.write(orig, entry["original"])
                clips.append(entry)
                done += 1
            z.writestr("backup.json", json.dumps({
                "app": "SoundpadRecorder", "format": BACKUP_FORMAT, "version": VERSION, "pack": pack,
                "created": f"{datetime.now():%d %b %Y %H:%M}", "clips": clips,
                "settings": {k: st[k] for k in BACKUP_SETTINGS if k in st}}, indent=1))
        with zipfile.ZipFile(tmp) as z:                     # read it back before calling it a backup
            bad = z.testzip()
            if bad:
                raise OSError(f"{bad} was damaged while saving")
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return done, missing


def read_backup_info(path):
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            info = json.loads(z.read("backup.json").decode("utf-8"))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise ValueError("It isn't a Soundpad Recorder backup, or the file is damaged.")
    if not isinstance(info, dict) or info.get("app") != "SoundpadRecorder" or not isinstance(info.get("clips"), list):
        raise ValueError("It isn't a Soundpad Recorder backup.")
    if info.get("format", 0) > BACKUP_FORMAT:
        raise ValueError("It was made by a newer version of the app. Update this one first.")
    return info


def restore_backup(st, path, with_settings=True, free_hotkey=lambda: None):
    """Add a backup's clips (and settings) to st. Never deletes or overwrites a clip.
    Returns {"files": [new paths], "same": n, "rekeyed": [...], "failed": [...]}."""
    import zipfile
    info = read_backup_info(path)
    res = {"files": [], "same": 0, "rekeyed": [], "failed": []}
    pack = bool(info.get("pack")) or path.lower().endswith(PACK_EXT)
    with_settings = with_settings and not pack
    base = [k for k, _ in App.BASE_KEYS]
    if with_settings:
        got = info.get("settings") or {}
        for k in BACKUP_SETTINGS:
            if k in got and type(got[k]) is type(DEFAULTS[k]):
                st[k] = got[k]
            elif k in base and k in got and got[k] is None:
                st[k] = got[k]
        for c in st["clips"]:                       # a record key wins over a clip hotkey, as in Settings
            if c.get("hotkey") and c["hotkey"] in [st[k] for k in base]:
                c["hotkey"] = None
    os.makedirs(st["save_dir"], exist_ok=True)
    os.makedirs(ORIG_DIR, exist_ok=True)
    os.makedirs(VOL_DIR, exist_ok=True)

    here, lost = set(), {}                          # sha1s of clips we have; title -> clip whose file is gone
    for c in st["clips"]:
        for f_path in {c["path"], volume_source(c["path"])}:       # at its volume and at 100%
            try:
                with open(f_path, "rb") as f:
                    here.add(_sha1(f))
            except OSError:
                if not pack:
                    lost.setdefault(c["title"], c)

    def extract(z, name, dest):
        tmp = dest + ".tmp"
        if z.getinfo(name).file_size > MAX_CLIP_BYTES:
            raise ValueError("it's too big to be a clip")
        try:
            with z.open(name) as src, open(tmp, "wb") as f:
                shutil.copyfileobj(src, f)          # zipfile checks the CRC while reading
            with wave.open(tmp, "rb") as w:
                w.getnframes()
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    wanted = {e.get("hotkey") for e in info["clips"] if isinstance(e, dict)}
    with zipfile.ZipFile(path) as z:
        for e in info["clips"]:
            title = str(e.get("title") or "Clip") if isinstance(e, dict) else "?"
            try:
                if e.get("sha1") in here or (e.get("base_sha1") and e["base_sha1"] in here):
                    res["same"] += 1
                    continue
                dest = unique_clip_path(st["save_dir"], clean_title(title) or "Clip")
                extract(z, e["file"], dest)
                vol = e.get("vol") if e.get("base") and not pack else None
                if isinstance(vol, int) and 5 <= vol <= 400:
                    try:
                        extract(z, e["base"], volume_base_path(dest))
                    except Exception as err:
                        print("volume copy:", err)
                        vol = None
                else:
                    vol = None
                extra = {**({"vol": vol} if vol else {}), **({"tags": clean_tags(e.get("tags"))}
                                                            if clean_tags(e.get("tags")) else {})}
                if e.get("original") and not pack:
                    try:
                        extract(z, e["original"], original_backup_path(dest))
                    except Exception as err:
                        print("original:", err)
                res["files"].append(dest)
                old = lost.pop(title, None)
                if old:                             # still in the list, only its file was gone
                    old["path"] = dest
                    old.pop("vol", None)
                    old.update(extra)
                    if isinstance(e.get("added"), (int, float)):
                        old["added"] = e["added"]
                    continue
                key = free_hotkey() if pack else e.get("hotkey") or None
                used = {c.get("hotkey") for c in st["clips"]} | {st[k] for k in base}
                if key and key in used and not pack:
                    # a free one, but not one that another clip in the backup is about to get back
                    key = next((k for k in st["hotkey_pool"] if k not in used and k not in wanted), None)
                    res["rekeyed"].append(f"{title}: {keyname(key) if key else 'no hotkey'}")
                clip = {"path": dest, "title": title[:200], "hotkey": key, **extra}
                if e.get("fav") and not pack:
                    clip["fav"] = True
                if isinstance(e.get("added"), (int, float)) and not pack:
                    clip["added"] = e["added"]
                st["clips"].append(clip)
            except OSError as err:
                if getattr(err, "errno", None) == 28:
                    raise OSError("The disk is full.")
                res["failed"].append(f"{title}: {err}")
            except Exception as err:
                res["failed"].append(f"{title}: {err}")
    return res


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
    W, H = 960, 200
    PAD = 10                      # room beside the waveform so the end handles aren't cut off
    GRAB = 9                      # px tolerance for grabbing a trim handle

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

        if win.winfo_screenheight() < 780 * app.root.ui_scale:       # small screens: keep Save on the screen
            self.H = 140
        ttk.Label(win, text=self.clip["title"], font=(UI_HEAD, 14, "bold")).pack(anchor="w", padx=16, pady=(12, 0))
        ttk.Label(win, foreground=C["muted"],
                  text="Drag the red handles to trim  ·  click / drag the waveform to scrub  ·  "
                       "Space = play / stop  ·  [ and ] = set start / end at the cursor").pack(anchor="w", padx=16)

        self.cv = tk.Canvas(win, width=self.W + 2 * self.PAD, height=self.H, bg=C["panel"], highlightthickness=1,
                            highlightbackground=C["border"], cursor="hand2",
                            scrollregion=(-self.PAD, 0, self.W + self.PAD, self.H))
        self.cv.pack(padx=16, pady=(8, 6))
        self.compute_peaks()

        play = ttk.Frame(win)
        play.pack(fill="x", padx=16)
        for text, cmd in [("▶ Play trimmed", self.play_selection), ("▶ From cursor", self.play_from_cursor),
                          ("■ Stop", self.stop), (None, None), ("[ Start here", self.start_at_cursor),
                          ("] End here", self.end_at_cursor), ("Reset trim", self.reset_trim)]:
            if text:
                ttk.Button(play, text=text, command=cmd, takefocus=0).pack(side="left", padx=(0, 6))
            else:
                ttk.Frame(play, width=12).pack(side="left")
        self.times = {}
        for name in ("Full clip", "Cursor", "Length", "End", "Start"):            # packed from the right
            self.times[name] = ttk.Label(play, width=7, anchor="e")
            self.times[name].pack(side="right")
            ttk.Label(play, text=name, foreground=C["muted"]).pack(side="right", padx=(8, 0))

        fx = ttk.Frame(win, style="Card.TFrame", padding=(14, 8))
        fx.pack(fill="x", padx=16, pady=(10, 0))
        ttk.Label(fx, text="Volume", style="Card.TLabel").pack(side="left")
        self.vol = tk.DoubleVar(value=0.0)
        Slider(fx, from_=-20, to=20, variable=self.vol, length=260, bg=C["panel"],
               command=lambda v: self.on_fx()).pack(side="left", padx=6)
        self.vol_lbl = ttk.Label(fx, width=9, style="Card.TLabel")
        self.vol_lbl.pack(side="left")
        ttk.Button(fx, text="0 dB", width=5, command=lambda: (self.vol.set(0), self.on_fx()), style="Card.TButton",
                   takefocus=0).pack(side="left")
        ttk.Button(fx, text="Normalize", command=self.normalize, style="Card.TButton",
                   takefocus=0).pack(side="left", padx=6)
        self.fi_var, self.fo_var = tk.StringVar(value="0"), tk.StringVar(value="0")
        for label, var in (("Fade out", self.fo_var), ("Fade in", self.fi_var)):
            ttk.Label(fx, text="s", style="Card.TLabel").pack(side="right", padx=(3, 0))
            sb = ttk.Spinbox(fx, from_=0, to=5, increment=0.1, width=5, textvariable=var, style="Card.TSpinbox",
                             command=self.on_fx, format="%.1f")
            sb.pack(side="right")
            sb.bind("<KeyRelease>", lambda e: self.on_fx())
            ttk.Label(fx, text=label, style="Card.TLabel").pack(side="right", padx=(18, 6))

        self.build_effects(win)

        row2 = ttk.Frame(win)
        row2.pack(fill="x", padx=16, pady=(12, 14))
        self.restore_btn = ttk.Button(row2, text="↺ Restore original", command=self.restore, takefocus=0)
        self.restore_btn.pack(side="left")
        ttk.Button(row2, text="Save changes", style="Accent.TButton", command=self.save_trim, width=18,
                   takefocus=0).pack(side="right")
        ttk.Button(row2, text="Save as new clip", command=self.save_as_new, takefocus=0).pack(side="right", padx=6)
        ttk.Button(row2, text="Close", command=self.close, takefocus=0).pack(side="right")

        win.update_idletasks()                                # waveform as wide as everything below it
        self.W = max(self.W, win.winfo_reqwidth() - 2 * 16 - 2 * self.PAD - 2)
        self.cv.config(width=self.W + 2 * self.PAD, scrollregion=(-self.PAD, 0, self.W + self.PAD, self.H))
        self.cv.xview_moveto(0)
        self.compute_peaks()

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
        show_ready(win)
        if not win.winfo_exists():
            return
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
        cv.create_rectangle(-self.PAD, 0, xs, self.H, fill=C["cut"], width=0)          # cut regions darker
        cv.create_rectangle(xe, 0, self.W + self.PAD, self.H, fill=C["cut"], width=0)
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
                           fill=(C["orange"] if clipped else C["accent"]) if inside else C["track"])
        for x in (xs, xe):                                                       # trim handles
            cv.create_line(x, 0, x, self.H, fill=C["accent_hi"], width=2)
            for y in (0, self.H - 16):
                cv.create_rectangle(x - 6, y, x + 7, y + 16, fill=C["accent_hi"], width=0)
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
        for name, frames in (("Start", self.start), ("End", self.end), ("Length", self.end - self.start),
                             ("Cursor", self.cursor), ("Full clip", self.n)):
            self.times[name].config(text=fmt_time(frames / r))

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
        top = ttk.Frame(win)
        top.pack(fill="x", padx=16, pady=(12, 6))
        ttk.Label(top, text="Effects", font=(UI_HEAD, 12, "bold")).pack(side="left", padx=(0, 16))
        ttk.Label(top, text="Preset", foreground=C["muted"]).pack(side="left")
        self.preset_var = tk.StringVar()
        cb = ttk.Combobox(top, textvariable=self.preset_var, values=list(EFFECT_PRESETS), state="readonly", width=25,
                          height=min(25, len(EFFECT_PRESETS)))
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: (self.apply_preset(self.preset_var.get()), self.cv.focus_set()))
        ttk.Button(top, text="Clear effects", takefocus=0,
                   command=lambda: (self.set_effects(EFFECT_DEFAULTS), self.preset_var.set(""))).pack(side="left")
        self.fx_lbl = ttk.Label(top, foreground=C["muted"])
        self.fx_lbl.pack(side="right")

        self.ev, self.sliders, self.groups = {}, {}, {}
        groups = [
            ("Audio", [("Echo", "echo_on", [("Delay", "echo_delay", 50, 1000), ("Amount", "echo_amount", 0, 100)]),
                       ("Reverb", "reverb_on", [("Size", "reverb_size", 0, 100), ("Mix", "reverb_mix", 0, 100)]),
                       ("Bass boost", "bass_on", [("", "bass", 0, 24)]),
                       ("Muffled", "muffle_on", [("", "muffle", 0, 100)])]),
            ("Voice", [("Pitch", "pitch_on", [("", "pitch", -12, 12)]),
                       ("Robot", "robot_on", [("Tone", "robot_tone", 20, 200)]),
                       ("Phone / radio", "phone_on", [("Grit", "phone_grit", 0, 100)]),
                       ("Auto-tune", "tune_on", [("Note", "tune_note", 0, 11),
                                                 ("check", "tune_scale", "Key's scale", 0)])]),
            ("Creative", [("Stutter", "stutter_on", [("Repeats", "stutter_reps", 1, 6), ("Length", "stutter_ms", 60, 400)]),
                          ("Crowd", "crowd_on", [("People", "crowd_size", 2, 30), ("Spread", "crowd_spread", 0, 100)]),
                          ("Speed", "speed_on", [("", "speed", 0.5, 2.0)]),
                          ("Reverse clip", "reverse", [("check", "reverse_end", "Reverse result", 0)])])]
        cols = ttk.Frame(win)
        cols.pack(fill="x", padx=16)
        line = round(27 * self.app.root.ui_scale)
        for c, (group, items) in enumerate(groups):
            cols.columnconfigure(c, weight=1, uniform="fx")
            card = ttk.Frame(cols, style="Card.TFrame", padding=(14, 8, 10, 8))
            card.grid(row=0, column=c, sticky="nswe", padx=(0 if c == 0 else 5, 0 if c == 2 else 5))
            card.columnconfigure(2, weight=1)
            ttk.Label(card, text=group, style="Card.TLabel", font=(UI_FONT, 10, "bold")).grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 2))
            count = ttk.Label(card, style="Card.TLabel", foreground=C["accent_hi"])      # "2 on"
            count.grid(row=0, column=2, columnspan=2, sticky="e")
            self.groups[group] = (count, [on_key for _, on_key, _ in items])
            r = 1
            for name, on_key, controls in items:
                v = self.ev[on_key] = tk.BooleanVar(value=self.efx[on_key])
                ttk.Checkbutton(card, text=name, variable=v, style="Card.TCheckbutton", takefocus=0,
                                command=self.on_effects).grid(row=r, column=0, sticky="w")
                for label, key, lo, hi in controls:
                    card.rowconfigure(r, minsize=line)
                    if label == "check":                    # a second tick box
                        v2 = self.ev[key] = tk.BooleanVar(value=self.efx[key])
                        ttk.Checkbutton(card, text=lo, variable=v2, style="Card.TCheckbutton", takefocus=0,
                                        command=lambda k=on_key: self.on_effects(
                                            turn_on=None if k == "reverse" else k)).grid(
                            row=r, column=1, columnspan=3, sticky="w", padx=(6, 0))
                        r += 1
                        continue
                    ttk.Label(card, text=label, style="Card.TLabel", foreground=C["muted"]).grid(
                        row=r, column=1, sticky="e", padx=(6, 2))
                    var = self.ev[key] = tk.DoubleVar(value=self.efx[key])
                    sl = Slider(card, from_=lo, to=hi, variable=var, length=112, bg=C["panel"],
                                command=lambda val, k=on_key: self.on_effects(turn_on=k))
                    sl.grid(row=r, column=2, sticky="e")
                    self.sliders.setdefault(on_key, []).append(sl)
                    lbl = self.ev[key + "_lbl"] = ttk.Label(card, width=7, style="Card.TLabel", anchor="e")
                    lbl.grid(row=r, column=3, sticky="e")
                    r += 1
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
        for on_key, sliders in self.sliders.items():
            for sl in sliders:
                sl.set_on(self.efx[on_key])
        for count, keys in self.groups.values():
            on = sum(self.efx[k] for k in keys)
            count.config(text=f"{on} on" if on else "")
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
        x = e.x - self.PAD
        near = min(abs(x - self.x_of(self.start)), abs(x - self.x_of(self.end))) <= self.GRAB
        self.cv.config(cursor="sb_h_double_arrow" if near else "hand2")

    def on_press(self, e):
        x = e.x - self.PAD
        self.cv.focus_set()
        xs, xe = self.x_of(self.start), self.x_of(self.end)
        if abs(x - xs) <= self.GRAB and abs(x - xs) <= abs(x - xe):
            self.drag = "start"
        elif abs(x - xe) <= self.GRAB:
            self.drag = "end"
        else:
            self.drag = "cursor"
            self.was_playing = self.player.playing
            self.cursor = self.frame_of(x)
            self.snippet()
        self.on_drag(e)

    def on_drag(self, e):
        x = e.x - self.PAD
        f = self.frame_of(x)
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
                shutil.copy2(volume_source(self.path), backup)
            write_wav16(self.path, trimmed, self.rate)
        except Exception as e:
            messagebox.showerror("Edit clip", f"Couldn't save:\n{e}", parent=self.win)
            return
        self.saved_over()
        self.reload(trimmed)
        self.app.set_status(f"Saved {self.clip['title']} ({fmt_time(len(trimmed) / self.rate)})", "green")

    def saved_over(self):
        had = "vol" in self.clip
        forget_volume(self.clip)
        if had:
            save_state(self.app.st)
            self.app.refresh_list(keep_selection=True)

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
        self.saved_over()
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


def _mm_id(dev):
    p = c_void_p()
    _vcall(dev, 5, (POINTER(c_void_p),), byref(p))
    try:
        return ctypes.wstring_at(p.value)
    finally:
        _ole32.CoTaskMemFree.argtypes = [c_void_p]
        _ole32.CoTaskMemFree.restype = None
        _ole32.CoTaskMemFree(p)


def endpoints(flow):
    """[(id, name)] of the connected speakers / headphones (flow 0) or mics (flow 1)."""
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
    return _in_com_thread(work) or []


def default_endpoint(flow):
    """(id, name) of Windows' default speaker (0) or mic (1) right now, ("", "") if there is none."""
    def work():
        enum, dev = _mm_enum(), c_void_p()
        try:
            _vcall(enum, 4, (c_int, c_int, POINTER(c_void_p)), flow, 0, byref(dev))
            return _mm_id(dev), _mm_name(dev)
        except OSError:
            return "", ""
        finally:
            _release(dev)
            _release(enum)
    return _in_com_thread(work) or ("", "")


def output_devices():
    """Names of the connected speakers / headphones."""
    return [name for _, name in endpoints(0)]


def default_output():
    """Name of Windows' default speaker right now ("" if there is none)."""
    return default_endpoint(0)[1]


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
IID_IAudioRenderClient = _guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2")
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


# ------------------------------------------------------- playing straight into the mic
# A small Windows audio effect (micfx/sprmicfx.cpp, built into this file as MICFX_DLL) sits on the
# mic. Windows runs it inside its own audio service, and it adds whatever we put in a piece of
# shared memory to the mic, so every program that uses the mic hears it. With nothing to play, or
# with this app closed, the mic passes through untouched.
MICFX_CLSID = "{6F1C2D3A-5B7E-4E21-9A44-53D0A1C0FFEE}"
MICFX_SHM = "Global\\SoundpadRecorderMicFx"
_FX = "{d04e05a6-594b-4fb6-a80d-01af5eed7d1d},"      # effect slots of a device
_FX_MODES = "{d3993a3f-99c2-4402-b5ec-a92a0367664b},7"
_FX_OFF = "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},5"  # "disable all enhancements"
_CAPTURE_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
_OURS_KEY = r"SOFTWARE\SoundpadRecorder\MicAddon"
_APO_KEY = r"SOFTWARE\Classes\AudioEngine\AudioProcessingObjects" + "\\" + MICFX_CLSID
_CLSID_KEY = r"SOFTWARE\Classes\CLSID" + "\\" + MICFX_CLSID


def _mic_guid(mic_id):
    g = mic_id.rsplit(".", 1)[-1]
    if not re.fullmatch(r"\{[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}", g):
        raise ValueError("that isn't a mic")
    return g


def _reg_get(key, name):
    import winreg
    try:
        return winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None


class MicSetup:
    """Puts the add-on on a mic and takes it off again, remembering what was there before.
    Runs as admin. The places it works in can be changed, so tests never touch the real ones."""

    def __init__(self, root=None, prog=None, data=None, restart=None):
        import winreg
        self.reg = winreg
        self.root = winreg.HKEY_LOCAL_MACHINE if root is None else root
        self.prog = prog or os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "SoundpadRecorder")
        self.data = data or os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "SoundpadRecorder")
        self.restart = restart or restart_windows_audio

    def fx_key(self, guid):              # admins may only read and set values here, so ask for just that
        try:
            return self.reg.OpenKey(self.root, f"{_CAPTURE_KEY}\\{guid}\\FxProperties", 0,
                                    self.reg.KEY_QUERY_VALUE | self.reg.KEY_SET_VALUE)
        except FileNotFoundError:
            raise RuntimeError("this mic doesn't allow add-ons")

    def attached(self):
        try:
            with self.reg.OpenKey(self.root, _OURS_KEY) as k:
                return [self.reg.EnumValue(k, i)[0] for i in range(self.reg.QueryInfoKey(k)[1])]
        except FileNotFoundError:
            return []

    def attach(self, guid):
        r = self.reg
        with self.fx_key(guid) as fx:
            has = lambda n: _reg_get(fx, _FX + str(n)) is not None
            new_style = any(has(n) for n in (5, 6, 7, 13, 14, 15))
            if has(15):                              # a list of effects: join it
                slot, val = _FX + "15", ([v for v in _reg_get(fx, _FX + "15")[0] if v != MICFX_CLSID] + [MICFX_CLSID], r.REG_MULTI_SZ)
            elif (has(1) or has(2)) and not new_style:
                slot, val = _FX + "2", (MICFX_CLSID, r.REG_SZ)       # the way older drivers do it
            else:
                slot, val = _FX + "7", (MICFX_CLSID, r.REG_SZ)
            change = {slot: val}
            if slot != _FX + "2" and _reg_get(fx, _FX_MODES) is None:
                change[_FX_MODES] = (["{C18E2F7E-933D-4965-B7D1-1EEF228D2AF3}"], r.REG_MULTI_SZ)
            if (_reg_get(fx, _FX_OFF) or (0,))[0]:
                change[_FX_OFF] = (0, r.REG_DWORD)
            before = {n: _reg_get(fx, n) for n in change}
            with r.CreateKey(self.root, _OURS_KEY) as k:             # saved before anything changes
                r.SetValueEx(k, guid, 0, r.REG_SZ, json.dumps({"slot": slot, "before": before}))
            for n, (v, kind) in change.items():
                r.SetValueEx(fx, n, 0, kind, v)

    def detach(self, guid):
        r = self.reg
        with r.OpenKey(self.root, _OURS_KEY, 0, r.KEY_QUERY_VALUE | r.KEY_SET_VALUE) as k:
            saved = json.loads(_reg_get(k, guid)[0])
            try:
                with self.fx_key(guid) as fx:
                    now = _reg_get(fx, saved["slot"])
                    if now and MICFX_CLSID in now[0]:            # else someone replaced us: theirs to keep
                        for n, old in saved["before"].items():
                            if old:
                                r.SetValueEx(fx, n, 0, old[1], old[0])
                            elif _reg_get(fx, n):
                                r.DeleteValue(fx, n)
            except RuntimeError:
                pass                                             # that mic no longer exists
            r.DeleteValue(k, guid)

    def files(self):
        import base64
        import hashlib
        import zlib
        dll = zlib.decompress(base64.b64decode(MICFX_DLL))
        path = os.path.join(self.prog, f"sprmicfx-{hashlib.sha256(dll).hexdigest()[:10]}.dll")
        os.makedirs(self.prog, exist_ok=True)
        try:
            with open(path, "rb") as f:
                same = f.read() == dll
        except OSError:
            same = False
        if not same:
            with open(path, "wb") as f:
                f.write(dll)
        os.makedirs(self.data, exist_ok=True)                    # its log: Windows' audio service writes here
        subprocess.run([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe"), self.data,
                        "/grant", "*S-1-5-19:(OI)(CI)M", "/q"], capture_output=True, creationflags=0x08000000)
        return path

    def register(self, dll):
        r = self.reg
        for key, vals in ((_CLSID_KEY, {"": "Soundpad Recorder mic"}),
                          (_CLSID_KEY + r"\InprocServer32", {"": dll, "ThreadingModel": "Both"}),
                          (_APO_KEY, {"FriendlyName": "Soundpad Recorder mic", "Copyright": "Soundpad Recorder",
                                      "MajorVersion": 1, "MinorVersion": 0, "Flags": 14, "MinInputConnections": 1,
                                      "MaxInputConnections": 1, "MinOutputConnections": 1, "MaxOutputConnections": 1,
                                      "MaxInstances": 0xFFFFFFFF, "NumAPOInterfaces": 1,
                                      "APOInterface0": "{FD7F2B29-24D0-4B5C-B177-592C39F9CA10}"})):
            with r.CreateKey(self.root, key) as k:
                for n, v in vals.items():
                    r.SetValueEx(k, n, 0, r.REG_SZ if isinstance(v, str) else r.REG_DWORD, v)

    def install(self, guid):
        for g in self.attached():
            self.detach(g)
        try:
            with self.fx_key(guid):
                pass                                 # may we write there at all?
            self.register(self.files())
            self.attach(guid)
        except Exception:
            self.remove()
            raise
        self.restart()

    def remove(self):
        for g in self.attached():
            self.detach(g)
        for key in (_CLSID_KEY + r"\InprocServer32", _CLSID_KEY, _APO_KEY, _OURS_KEY, _OURS_KEY.rsplit("\\", 1)[0]):
            try:
                self.reg.DeleteKey(self.root, key)
            except OSError:
                pass                                 # not there (or not only ours)
        self.restart()
        for folder, names in ((self.prog, r"sprmicfx-\w+\.dll"), (self.data, r"micfx\.log")):
            for _ in range(10):                      # Windows may need a moment to let go of the file
                left = [f for f in (os.listdir(folder) if os.path.isdir(folder) else []) if re.fullmatch(names, f)]
                for f in left:
                    try:
                        os.remove(os.path.join(folder, f))
                    except OSError:
                        time.sleep(0.3)
                if not left:
                    break
            try:
                os.rmdir(folder)                     # only works when empty
            except OSError:
                pass


def restart_windows_audio():
    """So Windows loads (or lets go of) the add-on. Other audio services that were running come back too."""
    script = ("$d=@(Get-Service AudioEndpointBuilder -DependentServices|?{$_.Status -eq 'Running'}|%{$_.Name});"
              "Stop-Service AudioEndpointBuilder -Force;Start-Service AudioEndpointBuilder;Start-Service Audiosrv;"
              "foreach($s in $d){Start-Service $s -ErrorAction SilentlyContinue};"
              "if((Get-Service Audiosrv).Status -ne 'Running'){exit 1}")
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, timeout=90,
                      stdin=subprocess.DEVNULL, creationflags=0x08000000).returncode:
        raise RuntimeError("Windows' sound didn't restart. Restart your PC to get it back.")


def mic_setup_main(args, setup=None):
    """The admin helper: --mic-setup install|remove|check <mic id or -> <result file>"""
    action, mic, out = args[:3]
    res = {"ok": True}
    try:
        if action != "check":
            setup = setup or MicSetup()
            setup.install(_mic_guid(mic)) if action == "install" else setup.remove()
    except Exception as e:
        res = {"ok": False, "error": str(e) or e.__class__.__name__}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f)
    return 0 if res["ok"] else 1


class _SHELLEXECUTEINFO(Structure):
    _fields_ = [("cbSize", c_ulong), ("fMask", c_ulong), ("hwnd", c_void_p), ("lpVerb", c_wchar_p), ("lpFile", c_wchar_p),
                ("lpParameters", c_wchar_p), ("lpDirectory", c_wchar_p), ("nShow", c_int), ("hInstApp", c_void_p),
                ("lpIDList", c_void_p), ("lpClass", c_wchar_p), ("hkeyClass", c_void_p), ("dwHotKey", c_ulong),
                ("hIcon", c_void_p), ("hProcess", c_void_p)]


def run_mic_setup(action, mic_id="", verb="runas"):
    """Runs this app again as admin, just for the mic change. Returns {"ok": ..., "error"/"cancelled": ...}"""
    os.makedirs(DATA_DIR, exist_ok=True)
    out = os.path.join(DATA_DIR, "mic_setup.json")
    if os.path.exists(out):
        os.remove(out)
    args = ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) + ["--mic-setup", action, mic_id or "-", out]
    info = _SHELLEXECUTEINFO(cbSize=sizeof(_SHELLEXECUTEINFO), fMask=0x40 | 0x400, lpVerb=verb, lpFile=sys.executable,
                             lpParameters=subprocess.list2cmdline(args), nShow=0)
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        if not _sh32.ShellExecuteExW(byref(info)):
            if ctypes.get_last_error() == 1223:                  # said No to Windows' question
                return {"ok": False, "cancelled": True, "error": "cancelled"}
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    _k32.WaitForSingleObject.argtypes = [c_void_p, c_ulong]
    done = _k32.WaitForSingleObject(info.hProcess, 150_000) == 0
    _k32.CloseHandle.argtypes = [c_void_p]
    _k32.CloseHandle(info.hProcess)
    try:
        with open(out, encoding="utf-8") as f:
            res = json.load(f)
        os.remove(out)
        return res
    except (OSError, ValueError):
        return {"ok": False, "error": "it stopped halfway" if done else "it took too long"}


def addon_on_mic(mic_id, root=None):
    """Is our add-on on this mic right now? (Windows updates and other sound apps can take it off.)"""
    import winreg
    root = winreg.HKEY_LOCAL_MACHINE if root is None else root
    try:
        with winreg.OpenKey(root, _CLSID_KEY + r"\InprocServer32") as k:
            if not os.path.exists(_reg_get(k, "")[0]):
                return False
        with winreg.OpenKey(root, f"{_CAPTURE_KEY}\\{_mic_guid(mic_id)}\\FxProperties", 0, winreg.KEY_QUERY_VALUE) as k:
            return any(MICFX_CLSID in v[0] for v in (_reg_get(k, _FX + n) for n in ("2", "7", "15")) if v)
    except (OSError, ValueError, TypeError):
        return False


class MicRing:
    """The shared memory the add-on reads from. It exists only while some program uses the mic."""

    HEAD, FRAMES = 88, 96000                         # must match ShmHeader in sprmicfx.cpp

    def __init__(self):
        self.map = self.view = None
        self.beat, self.beat_at = None, 0.0

    def open(self):
        if self.view:
            return True
        _k32.OpenFileMappingW.restype = _k32.MapViewOfFile.restype = c_void_p
        _k32.OpenFileMappingW.argtypes = [c_ulong, c_int, c_wchar_p]
        _k32.MapViewOfFile.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong, c_size_t]
        self.map = _k32.OpenFileMappingW(6, 0, MICFX_SHM)
        if self.map:
            self.view = _k32.MapViewOfFile(self.map, 6, 0, 0, self.HEAD + self.FRAMES * 8 * 4)
            if not self.view:
                self.close()
        return bool(self.view)

    def close(self):
        if self.view:
            _k32.UnmapViewOfFile.argtypes = [c_void_p]
            _k32.UnmapViewOfFile(self.view)
        if self.map:
            _k32.CloseHandle.argtypes = [c_void_p]
            _k32.CloseHandle(self.map)
        self.map = self.view = None

    def num(self, at, kind=c_longlong):
        return kind.from_address(self.view + at).value

    def live(self):
        """(rate, channels) while Windows is running the add-on, else None."""
        if not self.open():
            return None
        beat, now = self.num(32), time.monotonic()
        if beat != self.beat:
            first, self.beat, self.beat_at = self.beat is None, beat, now
            if first:
                self.beat_at = 0.0                   # one look isn't proof: it must move
        rate, ch = self.num(8, c_uint32), self.num(12, c_uint32)
        ok = now - self.beat_at < 0.25 and self.num(0, c_uint32) == 0x4D525053 and 8000 <= rate <= 384000 and 1 <= ch <= 8
        return (rate, ch) if ok else None

    def waiting(self):
        return max(0, self.num(16) - self.num(24))

    def write(self, x):
        """Queue float32 frames (n, channels)."""
        at, n, size = self.num(16), len(x), x.shape[1] * 4
        i = at % self.FRAMES
        first = min(n, self.FRAMES - i)
        x = np.ascontiguousarray(x, np.float32)
        ctypes.memmove(self.view + self.HEAD + i * size, x.ctypes.data, first * size)
        if n > first:
            ctypes.memmove(self.view + self.HEAD, x.ctypes.data + first * size, (n - first) * size)
        c_longlong.from_address(self.view + 16).value = at + n

    def clear(self):
        if self.view:
            c_longlong.from_address(self.view + 16).value = self.num(24)


def to_format(audio, rate, to_rate, to_ch):
    """int16 frames -> float32 (-1..1) at another rate and number of channels."""
    x = audio.astype(np.float32) / 32768
    if x.shape[1] != to_ch:
        x = np.repeat(x.mean(axis=1, keepdims=True), to_ch, axis=1)
    if rate != to_rate and len(x) > 1:
        at = np.arange(int(round(len(x) * to_rate / rate))) * (rate / to_rate)
        x = np.stack([np.interp(at, np.arange(len(x)), x[:, c]) for c in range(to_ch)], axis=1).astype(np.float32)
    return x


class SoundStream:
    """A shared-mode Windows sound stream in 16 bit at any rate (Windows converts it).
    Use on one thread with COM set up. flow 0 = play, 1 = record."""

    def __init__(self, flow, dev_id, rate, ch):
        self.client, self.service, self.ch, self.flow = c_void_p(), c_void_p(), ch, flow
        enum, dev = _mm_enum(), c_void_p()
        try:
            _vcall(enum, 5, (c_wchar_p, POINTER(c_void_p)), dev_id, byref(dev))
            _vcall(dev, 3, (POINTER(GUID), c_ulong, c_void_p, POINTER(c_void_p)), byref(IID_IAudioClient), 0x17, None,
                   byref(self.client))
            wfx = WAVEFORMATEX(1, ch, rate, rate * ch * 2, ch * 2, 16, 0)
            _vcall(self.client, 3, (c_int, c_ulong, c_longlong, c_longlong, POINTER(WAVEFORMATEX), c_void_p),
                   0, 0x80000000 | 0x08000000, 1_000_000 if flow == 0 else 20_000_000, 0, byref(wfx), None)
            n = c_uint32()
            _vcall(self.client, 4, (POINTER(c_uint32),), byref(n))
            self.size = n.value
            _vcall(self.client, 14, (POINTER(GUID), POINTER(c_void_p)),
                   byref(IID_IAudioRenderClient if flow == 0 else IID_IAudioCaptureClient), byref(self.service))
        except Exception:
            self.close()
            raise
        finally:
            _release(dev)
            _release(enum)

    def start(self):
        _vcall(self.client, 10)

    def queued(self):
        n = c_uint32()
        _vcall(self.client, 6, (POINTER(c_uint32),), byref(n))
        return n.value

    def write(self, x):
        p = c_void_p()
        _vcall(self.service, 3, (c_uint32, POINTER(c_void_p)), len(x), byref(p))
        x = np.ascontiguousarray(x, np.int16)
        ctypes.memmove(p, x.ctypes.data, x.nbytes)
        _vcall(self.service, 4, (c_uint32, c_ulong), len(x), 0)

    def read(self):
        out = []
        while True:
            n = c_uint32()
            _vcall(self.service, 5, (POINTER(c_uint32),), byref(n))
            if not n.value:
                return np.concatenate(out) if out else np.zeros((0, self.ch), np.int16)
            p, frames, fl = c_void_p(), c_uint32(), c_ulong()
            _vcall(self.service, 3, (POINTER(c_void_p), POINTER(c_uint32), POINTER(c_ulong), c_void_p, c_void_p),
                   byref(p), byref(frames), byref(fl), None, None)
            size = frames.value * self.ch * 2
            raw = bytes(size) if fl.value & 2 or not p.value else ctypes.string_at(p, size)
            _vcall(self.service, 4, (c_uint32,), frames)
            out.append(np.frombuffer(raw, np.int16).reshape(-1, self.ch))

    def close(self):
        try:
            if self.client:
                _vcall(self.client, 11)
        except OSError:
            pass
        _release(self.service)
        _release(self.client)
        self.service = self.client = None


class MicPlayer:
    """Plays clips into the mic and to your own speakers. Has the same methods as Soundpad, so the
    rest of the app doesn't care which one it uses. A new clip replaces the one that's playing."""

    LEAD = 0.06                                      # seconds queued ahead in the mic

    def __init__(self, st, soundpad, on_error=print):
        self.st, self.soundpad, self.on_error = st, soundpad, on_error
        self.turn, self.stopped = 0, -1
        self.lock, self.cache = threading.Lock(), collections.OrderedDict()

    # ---- keeps Soundpad's list right too if it happens to be open, so switching back just works
    def alive(self):
        return True

    def index_of(self, path):
        return path

    def add(self, path):
        try:
            self.soundpad.send(f'DoAddSound("{path}")', retries=1)
        except Exception:
            pass

    def remove(self, path):
        try:
            if self.soundpad.alive():
                self.soundpad.remove(path)
        except Exception:
            pass
        return True

    # ---- playing
    def load(self, path):
        info = os.stat(path)
        key = (os.path.normcase(path), info.st_mtime_ns, info.st_size)
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        got = decode_audio_file(path)
        with self.lock:
            self.cache[key] = got
            while len(self.cache) > 20:
                self.cache.popitem(last=False)
        return got

    def play(self, path, speakers=True, mic=True):
        audio, rate = self.load(path)
        with self.lock:
            self.turn += 1
            turn = self.turn
        for on, job in ((speakers, self.to_speakers), (mic, self.to_mic)):
            if on:
                threading.Thread(target=self.run, args=(job, turn, audio, rate), daemon=True).start()

    def stop(self):
        with self.lock:
            self.turn += 1
            self.stopped = self.turn

    def run(self, job, *args):
        _ole32.CoInitializeEx(None, 0)
        try:
            job(*args)
        except Exception as e:
            self.on_error(f"Playback: {e}")
        finally:
            _ole32.CoUninitialize()

    def to_speakers(self, turn, audio, rate):
        want = self.st.get("hear_on", "")
        dev = next((i for i, name in endpoints(0) if name == want), None) if want else None
        dev = dev or default_endpoint(0)[0]
        if not dev:
            return
        out = SoundStream(0, dev, rate, audio.shape[1])
        try:
            at, started = 0, False
            while self.turn == turn:
                room = out.size - out.queued()
                if at < len(audio) and room:
                    part = audio[at:at + room]
                    out.write(part * (self.st.get("hear_vol", 100) / 100))
                    at += len(part)
                    if not started:
                        out.start()
                        started = True
                elif at >= len(audio) and room == out.size:
                    break
                time.sleep(0.01)
        finally:
            out.close()

    def to_mic(self, turn, audio, rate):
        ring, x, fmt, at, last = MicRing(), None, None, 0.0, time.monotonic()     # at: seconds played so far
        secs = len(audio) / rate
        try:
            with self.lock:                              # drop what the previous clip still had waiting
                if self.turn == turn and ring.open():
                    ring.clear()
            wait = last + 0.12                           # is anyone listening? it takes two looks to know
            while not ring.live() and ring.view and time.monotonic() < wait:
                time.sleep(0.01)
            last = time.monotonic()
            while at < secs:
                now = time.monotonic()
                live = ring.live()
                with self.lock:
                    if self.turn != turn:
                        break
                    if live:
                        if live != fmt:
                            fmt, x = live, to_format(audio, rate, *live)
                        n = int(self.LEAD * fmt[0]) - ring.waiting()
                        if n > 0:
                            i = round(at * fmt[0])       # (int() would repeat a sample now and then)
                            part = x[i:i + n]
                            if not len(part):
                                break
                            ring.write(part * (self.st.get("send_vol", 100) / 100))
                            at = (i + len(part)) / fmt[0]
                    else:                                # nobody uses the mic: the clip still moves on
                        at += now - last
                last = now
                time.sleep(0.01)
            end = time.monotonic() + 0.5                 # let the last bit play before letting go
            while self.turn == turn and ring.live() and ring.waiting() and time.monotonic() < end:
                time.sleep(0.01)
        finally:
            with self.lock:                              # done or stopped (a newer clip clears it itself)
                if self.turn in (turn, self.stopped):
                    ring.clear()
            ring.close()


def mic_check(mic_id, tries=3):
    """Plays a short quiet beep into the mic and listens for it there. Returns "yes" or what's wrong.
    The recording is only measured, never kept."""
    def work():
        why = ""
        for n in range(tries):                           # right after the sound restarts it may need a moment
            if n:
                time.sleep(1.5)
            ring = mic = None
            try:
                mic, ring = SoundStream(1, mic_id, 48000, 1), MicRing()
                mic.start()
                end, live = time.monotonic() + 2, None
                while not live and time.monotonic() < end:
                    time.sleep(0.03)
                    live = ring.live()
                if not live:
                    why = "Windows didn't start the add-on"
                    continue
                t = np.arange(int(live[0] * 0.6)) / live[0]
                beep = 0.05 * np.sin(2 * np.pi * 1000 * t) * np.minimum(1, np.minimum(t, t[::-1]) * 100)
                mic.read()
                ring.write(np.repeat(beep[:, None], live[1], axis=1))
                time.sleep(1.0)
                x = mic.read()[:, 0] / 32768
                tone = np.exp(-2j * np.pi * 1000 * np.arange(2400) / 48000) * np.hanning(2400)
                hits = sum(0.02 < 4 * abs(np.dot(x[i:i + 2400], tone)) / 2400 < 0.08 for i in range(0, len(x) - 2400, 2400))
                if hits >= 6:
                    return "yes"
                why = "the mic stayed quiet"
            except OSError as e:
                why = f"the mic couldn't be opened: {e}"
            finally:
                if ring:
                    ring.close()
                if mic:
                    mic.close()
        return why
    return _in_com_thread(work, 25) or "it took too long"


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
        self.head = tk.Label(inner, bg=C["panel"], font=(UI_HEAD, 12, "bold"), anchor="w")
        self.head.pack(fill="x")
        self.line = tk.Label(inner, bg=C["panel"], fg=C["fg"], font=(UI_FONT, 10), anchor="w")
        self.line.pack(fill="x")
        self.key = tk.Label(inner, bg=C["panel"], fg=C["accent_hi"], font=(UI_HEAD, 13, "bold"), anchor="w")
        self.key.pack(fill="x", pady=(2, 0))
        self.extra = tk.Label(inner, bg=C["panel"], fg=C["orange"], font=(UI_FONT, 9), anchor="w")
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


# ---- the mic add-on: micfx/sprmicfx.dll (zlib + base64), source in micfx/sprmicfx.cpp ----
MICFX_DLL = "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"


if __name__ == "__main__":
    main()
