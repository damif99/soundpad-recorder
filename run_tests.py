"""
Release check: run this before every release. It must end with ALL PASSED.

    python run_tests.py                 everything (about a minute)
    python run_tests.py backup capture  only these groups

Safe to run while you use the PC: it works in temporary folders with a pretend Soundpad and
pretend hotkeys, and never touches your real clips, settings, Soundpad list or Windows settings.
Its windows open on a hidden desktop, so nothing pops up or takes focus from a game.
The "capture" group plays a very quiet tone for a few seconds.

Old versions of the app go in old_exes/ (e.g. v1.5.exe). Updates run INSIDE those, so the new
code is really started in each one.
"""
import ast
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "soundpad_recorder.py")
NEED_EXES = ("v1.5.exe",)                     # the old version people really use

# Runs before the app starts, in our Python and inside the old exes: no contact with the real PC.
ISOLATE = r'''
def _isolate():
    global LEGACY_STATE_FILE
    assert os.path.exists(os.path.join(os.environ["APPDATA"], "SPR_TEST")), "not a test folder"
    LEGACY_STATE_FILE = os.path.join(DATA_DIR, "none.json")
    DEFAULTS["save_dir"] = os.path.join(os.environ["APPDATA"], "clips")
    fake = {"list": [], "cmds": [], "msgs": [], "keys": {}, "answer": True}
    def send(self, cmd, retries=5):
        fake["cmds"].append(cmd)
        if cmd.startswith("DoAddSound"):
            fake["list"].append(cmd[cmd.index('"') + 1:cmd.rindex('"')])
        if cmd.startswith("GetSoundlist"):
            from xml.sax.saxutils import quoteattr
            return "<Soundlist>" + "".join(f'<Sound index="{i + 1}" url={quoteattr(u)} title="x"/>'
                                           for i, u in enumerate(fake["list"])) + "</Soundlist>"
        return "R-200"
    Soundpad.send = send
    App.ensure_soundpad = lambda self: None
    def no_tray(*a, **k): raise RuntimeError("off in tests")
    globals()["TrayIcon"] = no_tray
    globals()["set_autostart"] = lambda on: None
    globals()["get_autostart"] = lambda: None
    globals()["play_chime"] = lambda ok=True: None
    globals()["fetch_latest_release"] = lambda *a, **k: (VERSION, "", "")
    globals()["move_to_recycle_bin"] = lambda p: (os.remove(p), True)[1]
    globals()["cleanup_stale_temp_dirs"] = lambda: None
    fake["setup"], fake["setup_says"], fake["heard"] = [], {"ok": True}, "yes"     # never the real mic
    globals()["run_mic_setup"] = lambda *a, **k: (fake["setup"].append(a), dict(fake["setup_says"]))[1]
    globals()["mic_check"] = lambda *a, **k: fake["heard"]
    fake["on_mic"] = addon_on_mic
    globals()["addon_on_mic"] = lambda mic, root=None: bool(mic) and (fake["setup"] or [("",)])[-1][:2] == ("install", mic)
    fake["real_hotkeys"] = keyboard.add_hotkey, keyboard.remove_hotkey
    keyboard.add_hotkey = lambda k, fn, **kw: fake["keys"].__setitem__(k, fn) or k
    keyboard.remove_hotkey = lambda k: fake["keys"].pop(k, None)
    keyboard.unhook_all = lambda: None
    for n in ("showinfo", "showwarning", "showerror", "askyesno", "askyesnocancel", "askokcancel"):
        setattr(messagebox, n, lambda t="", m="", n=n, **k: (fake["msgs"].append((n, m)), fake["answer"])[1])
    return fake
'''


DESKTOP = "SoundpadRecorderTests"


def hide_windows():
    """Put this process's windows on a separate desktop nobody sees."""
    import ctypes
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateDesktopW.restype = ctypes.c_void_p
    u.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                 ctypes.c_void_p]
    u.SetThreadDesktop.argtypes = [ctypes.c_void_p]
    h = u.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, None)
    if not h or not u.SetThreadDesktop(h):
        raise OSError(f"no hidden desktop (error {ctypes.get_last_error()})")


def run_hidden(exe, env, timeout, args=""):
    """Run a program on the hidden desktop and wait for it."""
    import ctypes
    from ctypes import wintypes as w

    class SI(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("r", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("title", w.LPWSTR)] + [
            (n, w.DWORD) for n in ("x", "y", "xs", "ys", "xc", "yc", "fill", "flags")] + [
            ("show", w.WORD), ("cb2", w.WORD), ("r2", ctypes.c_void_p), ("i", w.HANDLE), ("o", w.HANDLE), ("e", w.HANDLE)]

    class PI(ctypes.Structure):
        _fields_ = [("p", w.HANDLE), ("t", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD,
                                 ctypes.c_void_p, w.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.CloseHandle.argtypes = [w.HANDLE]
    si, pi = SI(), PI()
    si.cb, si.lpDesktop = ctypes.sizeof(SI), DESKTOP
    block = ctypes.create_unicode_buffer("".join(f"{a}={b}\0" for a, b in sorted(env.items(), key=lambda x: x[0].upper())) + "\0")
    if not k.CreateProcessW(exe, ctypes.create_unicode_buffer(f'"{exe}" {args}'), None, None, False, 0x400, block, None,
                            ctypes.byref(si), ctypes.byref(pi)):
        raise OSError(f"couldn't start it (error {ctypes.get_last_error()})")
    done = k.WaitForSingleObject(pi.p, int(timeout * 1000)) == 0
    k.CloseHandle(pi.t)
    k.CloseHandle(pi.p)
    if not done:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pi.pid)], capture_output=True)
        raise TimeoutError("it hung")


# ------------------------------------------------------------------ test groups (each its own process)
class T:
    def __init__(self):
        self.out = []

    def ok(self, what, cond, detail=""):
        self.out.append(["PASS" if cond else "FAIL", what, "" if cond else str(detail)[:600]])

    def skip(self, what, why):
        self.out.append(["SKIP", what, why])


def load():
    sys.path.insert(0, HERE)
    import soundpad_recorder as s
    exec(ISOLATE, s.__dict__)
    return s, s._isolate()


def make_app(s, seen=True, **st):
    if seen:
        s.save_state({"seen_help": True, "last_seen_version": s.VERSION, "auto_update_check": False, **st})
    app = s.App()

    def run(secs, until=None):
        end = time.time() + secs
        while time.time() < end and not (until and until()):
            app.root.update()
            time.sleep(0.01)
        return until() if until else True
    return app, run


def noise(secs, seed=1, level=5000):
    import numpy as np
    return np.random.default_rng(seed).normal(0, level, (int(48000 * secs), 2)).clip(-32000, 32000).astype(np.int16)


def group_code(t):
    import re
    src = open(SRC, encoding="utf-8").read()
    ast.parse(src)
    ver = re.search(r'^VERSION = "([^"]+)"', src, re.M).group(1)
    s, _ = load()
    t.ok("What's new has an entry for this version", ver in s.CHANGELOG, ver)
    t.ok("versions compare correctly", s.version_tuple("1.10") > s.version_tuple("1.9") > s.version_tuple("1.8.9"))
    launcher = open(os.path.join(HERE, "launcher.py"), encoding="utf-8").read()
    ast.parse(launcher)
    upd = os.path.join(os.environ["APPDATA"], "u.sprupdate")
    import zipfile
    with zipfile.ZipFile(upd, "w") as z:
        z.writestr("manifest.json", json.dumps({"app": "SoundpadRecorder", "version": ver}))
        z.write(SRC, "soundpad_recorder.py")
    t.ok("update file installs", s.install_update_file(upd) == ver and
         open(os.path.join(s.UPDATE_DIR, "soundpad_recorder.py"), encoding="utf-8").read() == src)


def group_app(t):
    s, fake = load()
    tk, ttk = s.tk, s.ttk
    app, run = make_app(s)
    run(1.2)
    t.ok("app starts", app.root.title().endswith("v" + s.VERSION))
    t.ok("window appears by itself", run(3, lambda: app.root.state() == "normal" and app.root.winfo_viewable()))
    t.ok("record hotkeys are set", {"f9", "f10", "f6", "f7", "f8"} <= set(fake["keys"]), fake["keys"].keys())

    # clip saving, all the way into the list and Soundpad (the buffer is fed by hand)
    class Buf(s.ReplayBuffer):
        healthy = True

        def should_restart(self):          # else the audio thread would start recording your real speaker
            return False
    b = Buf(10)
    b.dev_name = "Test speaker"
    real, app.buffer = app.buffer, b
    for i in range(10):
        b._push(noise(0.1, i).tobytes())
    app.save_last(5)
    run(0.5)
    c = app.st["clips"]
    t.ok("clip saved with a hotkey", len(c) == 1 and c[0]["hotkey"] == "ctrl+alt+1" and os.path.exists(c[0]["path"]), c)
    t.ok("clip added to Soundpad", c and c[0]["path"] in fake["list"], fake["list"])
    t.ok("clip shown in the list", len(app.tree.get_children()) == 1)
    fake["keys"]["ctrl+alt+1"]()
    t.ok("its hotkey plays it", run(3, lambda: any(x.startswith("DoPlaySound") for x in fake["cmds"])), fake["cmds"])
    b.chunks.clear()
    app.save_last(5)
    run(0.3)
    t.ok("empty buffer says which speaker", "Test speaker" in app.status.get() and len(c) == 1, app.status.get())
    b.mute_until = 0                       # (the "nothing saved" chime above mutes for a moment)
    b.start_manual()
    b._push(noise(0.5).tobytes())
    app.stop_manual()
    run(0.4)
    t.ok("manual recording saved", len(c) == 2, app.status.get())

    app.do_rename(c[1], "Renamed & clip")
    run(0.8)
    t.ok("rename moves the file and Soundpad entry", os.path.exists(c[1]["path"]) and
         c[1]["path"].endswith("Renamed & clip.wav") and c[1]["path"] in fake["list"], c[1])
    app.search.set("renamed")
    t.ok("search", len(app.tree.get_children()) == 1)
    app.search.set("")
    src = os.path.join(os.environ["APPDATA"], "horn.wav")
    s.write_wav16(src, noise(0.4), 48000)
    app.import_files([src])
    t.ok("import a sound file", run(4, lambda: len(c) == 3), fake["msgs"])
    app.toggle_favorite([0])
    app.tree.selection_set("0", "1")
    app.delete_selected()
    run(0.5)
    t.ok("delete removes clips but keeps favorites", len(c) == 2 and c[0].get("fav"), c)

    def wins():
        return [w for w in app.root.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_viewable()]

    def find(w, cls, text=None):
        out = []
        for x in w.winfo_children():
            if isinstance(x, cls) and (text is None or str(x.cget("text")) == text):
                out.append(x)
            out += find(x, cls, text)
        return out
    app.change_keys()
    run(0.4)
    w = wins()[-1]
    t.ok("Settings opens and fits the screen", w.title() == "Settings" and w.winfo_height() < w.winfo_screenheight(),
         w.winfo_height())
    find(w, ttk.Button, "Save")[0].invoke()
    run(0.3)
    t.ok("Settings saves", not w.winfo_exists() and json.load(open(s.STATE_FILE, encoding="utf-8"))["clip_a_key"] == "f9")
    app.show_help()
    run(0.2)
    app.show_whats_new([s.VERSION])
    run(0.3)
    t.ok("Help and What's new open", True)
    for w in wins():
        w.destroy()
    app.tree.selection_set("0")
    app.edit_selected()
    run(0.8)
    t.ok("clip editor opens", any(isinstance(x, tk.Toplevel) for x in wins()), fake["msgs"][-2:])
    for w in wins():
        w.destroy()

    # sound meter
    b._push(noise(0.05, level=9000).tobytes())
    app.update_meter()
    app.root.update()
    t.ok("meter moves with sound", app.meter.coords(app.meter_bar)[2] > app.meter_w * 0.5, app.meter.coords(app.meter_bar))
    t.ok("meter says nothing playing when quiet", run(5, lambda: app.meter_txt.cget("text") == "nothing playing"))
    app.buffer = real
    t.ok("no error boxes", not [m for m in fake["msgs"] if m[0] == "showerror"], fake["msgs"])
    a = time.time()
    app.quit()
    t.ok("quits quickly", time.time() - a < 4, time.time() - a)


def group_keys(t):
    """Keys for new clips, the number pad, macro pads. Key presses are made up and handed to the
    keyboard library directly: nothing is typed on this PC and the real keyboard isn't read."""
    import keyboard
    from keyboard import _winkeyboard as wk
    s, fake = load()
    lis = keyboard._listener
    lis.start_if_necessary = lambda: None
    lis.init()
    # name: (scan code, virtual key, extended)
    K = {"ctrl": (29, 0xA2, 0), "alt": (56, 0xA4, 0), "shift": (42, 0xA0, 0), "1": (2, 0x31, 0), "a": (30, 0x41, 0),
         "pad1": (79, 0x61, 0), "end": (79, 0x23, 1), "padenter": (28, 0x0D, 1), "enter": (28, 0x0D, 0),
         "padplus": (78, 0x6B, 0), "f13": (100, 0x7C, 0), "f24": (118, 0x87, 0), "f13soft": (0, 0x7C, 0),
         "up": (72, 0x26, 1), "esc": (1, 0x1B, 0), "f1": (59, 0x70, 0), "f3": (61, 0x72, 0)}
    held = []

    def feed(k, kind):
        sc, vk, ext = K[k]
        names = list(wk.get_event_names(sc, vk, ext, tuple(m for m in held if m == "shift")))
        e = keyboard.KeyboardEvent(kind, sc or -vk, name=names[0] if names else None,
                                   is_keypad=(sc, vk, ext) in wk.keypad_keys)
        lis.direct_callback(e)
        while not lis.queue.empty():
            e = lis.queue.get()
            if lis.pre_process_event(e):
                lis.invoke_handlers(e)

    def press(*keys):
        for k in keys:
            held.append(k)
            feed(k, "down")
        for k in reversed(keys):
            held.remove(k)
            feed(k, "up")

    clips = [{"path": f"C:\\x\\{i}.wav", "title": h, "hotkey": h} for i, h in enumerate(
        ("ctrl+alt+1", "ctrl+alt+num 1", "ctrl+end", "ctrl+num 1", "f13", "f24", "alt+shift+a", "num enter", "ctrl+1", "ctrl+alt+8",
         "f1+a", "f1+num 1", "f13+1"))]
    app, run = make_app(s, clips=clips)
    run(0.3)
    names, hits = {c["path"]: c["title"] for c in clips}, []
    app.play_path = lambda p: hits.append(names[p])
    fakes = keyboard.add_hotkey, keyboard.remove_hotkey
    keyboard.add_hotkey, keyboard.remove_hotkey = fake["real_hotkeys"]
    app.register_hotkeys()
    t.ok("every kind of key can be set", not app.bind_errors, app.bind_errors)

    def played(*keys):
        hits.clear()
        press(*keys)
        time.sleep(0.05)
        return sorted(hits)
    for keys, want in ((("ctrl", "alt", "1"), ["ctrl+alt+1"]), (("ctrl", "alt", "pad1"), ["ctrl+alt+num 1"]),
                       (("ctrl", "pad1"), ["ctrl+num 1"]), (("ctrl", "end"), ["ctrl+end"]), (("ctrl", "1"), ["ctrl+1"]),
                       (("f13",), ["f13"]), (("f13soft",), ["f13"]), (("f24",), ["f24"]),
                       (("alt", "shift", "a"), ["alt+shift+a"]), (("padenter",), ["num enter"]), (("enter",), []), (("ctrl", "alt", "up"), []),
                       (("f1", "a"), ["f1+a"]), (("f1", "pad1"), ["f1+num 1"]), (("f1", "end"), []),
                       (("f13soft", "1"), ["f13", "f13+1"]), (("f13", "pad1"), ["f13", "f13+1"]),
                       (("pad1",), []), (("a",), [])):
        got = played(*keys)
        t.ok(f"{'+'.join(keys)} plays {want[0] if want else 'nothing'}", got == want, got)
    del clips[1]
    app.st["clips"][:] = clips
    app.register_hotkeys()
    t.ok("without a pad hotkey, ctrl+alt+1 works on the pad too", played("ctrl", "alt", "pad1") == ["ctrl+alt+1"], hits)

    for keys, want in ((("ctrl", "alt", "pad1"), "ctrl+alt+num 1"), (("shift", "1"), "shift+1"), (("esc",), None),
                       (("alt", "shift", "a"), "alt+shift+a"), (("padplus",), "num plus"), (("f13soft",), "f13")):
        got = []
        app.capture_combo(got.append)
        press(*keys)
        run(2, lambda: bool(got))
        t.ok(f"Set hotkey reads {'+'.join(keys)}", got == [want], got)

    # rules
    t.ok("rule: alt + letters", s.rule_keys("alt", "letters")[:3] == ["alt+q", "alt+w", "alt+e"])
    t.ok("rule: default is the old list", s.rule_keys(s.DEFAULTS["pool_mods"], s.DEFAULTS["pool_keys"]) == s.DEFAULTS["hotkey_pool"])
    t.ok("rule: never Alt+F4", "alt+f4" not in s.rule_keys("alt", "fkeys") and "alt+shift+f4" not in s.rule_keys("alt+shift", "fkeys"))
    t.ok("every rule key is usable", all(s.combo_id(k) for m in ("", "ctrl", "ctrl+alt+shift") for r in s.KEY_SETS
                                         for k in s.rule_keys(m, r)))
    t.ok("warns about plain letters, not about F13 or ctrl+alt", bool(s.key_list_warning(["a"])) and bool(s.key_list_warning(["num 1"]))
         and not s.key_list_warning(["f13"]) and not s.key_list_warning(["ctrl+alt+a"]))

    # the Settings window
    def find(w, cls, text=None):
        out = []
        for x in w.winfo_children():
            if isinstance(x, cls) and (text is None or str(x.cget("text")).startswith(text)):
                out.append(x)
            out += find(x, cls, text)
        return out

    def settings():
        app.change_keys()
        run(0.3)
        return [w for w in app.root.winfo_children() if isinstance(w, s.tk.Toplevel) and w.winfo_viewable()][-1]
    app.st["clips"][:] = [{"path": f"C:\\x\\{i}.wav", "title": str(i), "hotkey": h}
                          for i, h in enumerate(("ctrl+alt+2", None, "ctrl+alt+1", "ctrl+alt+3"))]
    w = settings()

    def box(now, *keys):
        """Click the box showing `now`, then press keys."""
        find(w, s.ttk.Button, now)[-1].invoke()
        t.ok(f"box {now} asks for a key", bool(find(w, s.ttk.Button, "Press a key")))
        press(*keys)
        run(0.3)

    def next_key():
        return next((x.cget("text") for x in find(w, s.ttk.Label) if str(x.cget("style")) == "KeyNext.TLabel"), None)

    def says(text):
        return any(text in str(x.cget("text")) for x in find(w, s.ttk.Label) + find(w, s.tk.Label))
    t.ok("boxes start as Ctrl and Alt", bool(find(w, s.ttk.Button, "Ctrl")) and bool(find(w, s.ttk.Button, "Alt")))
    box("Ctrl", "shift")
    t.ok("box set to Shift", next_key() == "Alt+Shift+1")
    box("Shift", "esc")
    t.ok("Esc leaves the box as it was", next_key() == "Alt+Shift+1")
    box("Shift", "f1")
    t.ok("a box can be any key", next_key() == "Alt+F1+1")
    box("F1", "f3")
    app.st["stop_all_key"], keep = "f3", app.st["stop_all_key"]
    find(w, s.ttk.Button, "Cancel")[0].invoke()
    w = settings()
    t.ok("Cancel keeps the old rule", next_key() == "Ctrl+Alt+4")
    box("Ctrl", "f3")
    t.ok("warns when a hold key already does something", says("F3 is also used for"))
    app.st["stop_all_key"] = keep
    offs = find(w, s.ttk.Button, "Off")
    offs[-2].invoke()
    t.ok("Off: hold just one key", next_key() == "Alt+1")
    find(w, s.ttk.Button, "Save")[0].invoke()
    run(0.3)
    t.ok("rule saved", app.st["pool_hold"] == ["", "alt"] and app.st["hotkey_pool"][:2] == ["alt+1", "alt+2"], app.st["pool_hold"])
    t.ok("v1.21 rules show in the boxes", s.hold_boxes({"pool_hold": [], "pool_mods": "ctrl+alt+shift"}) == ["ctrl", "alt+shift"]
         and s.hold_boxes({"pool_hold": [], "pool_mods": "alt"}) == ["alt", ""])
    w = settings()
    t.ok("rule remembered", next_key() == "Alt+1")
    find(w, s.ttk.Radiobutton, "Use my own keys")[0].invoke()
    fake["msgs"].clear()
    find(w, s.ttk.Button, "Save")[0].invoke()
    t.ok("won't save an empty list", bool(w.winfo_exists()) and "empty" in str(fake["msgs"]), fake["msgs"])
    find(w, s.ttk.Button, "Record my keys")[0].invoke()
    for k in (("f13",), ("f24",), ("f13",), ("ctrl", "shift", "1"), ("f1",)):       # f13 twice counts once
        press(*k)
    # a pad that presses the next key before letting go of the last
    feed("f3", "down"); feed("a", "down"); feed("a", "down"); feed("f3", "up"); feed("a", "up")
    run(0.3)
    lst = find(w, s.tk.Listbox)[0]
    want = ["F13", "F24", "Ctrl+Shift+1", "F1", "F3", "A"]
    t.ok("records a block of keys in order", list(lst.get(0, "end")) == want, lst.get(0, "end"))
    press("esc")
    run(0.2)
    press("f24", "1")
    run(0.2)
    t.ok("Esc stops recording", lst.size() == 6 and bool(find(w, s.ttk.Button, "Record my keys")))
    lst.selection_set(3, 5)
    find(w, s.ttk.Button, "Remove selected")[0].invoke()
    t.ok("remove keys", list(lst.get(0, "end")) == want[:3], lst.get(0, "end"))
    find(w, s.ttk.Button, "Save")[0].invoke()
    run(0.3)
    t.ok("block saved, clips untouched", app.st["hotkey_pool"] == ["f13", "f24", "ctrl+shift+1"] and app.st["pool_mode"] == "block"
         and [c["hotkey"] for c in app.st["clips"]] == ["ctrl+alt+2", None, "ctrl+alt+1", "ctrl+alt+3"], app.st["clips"])
    t.ok("next clip gets the first key", app.next_free_hotkey() == "f13", app.next_free_hotkey())
    app.st["clips"][3]["hotkey"] = "f13"
    t.ok("used keys are skipped", app.next_free_hotkey() == "f24")
    app.st["clips"][3]["hotkey"] = "ctrl+alt+3"
    app.st["clips"].append({"path": "C:\\x\\9.wav", "title": "9", "hotkey": "ctrl+alt+4"})
    w = settings()
    t.ok("Settings remembers the block", find(w, s.tk.Listbox)[0].size() == 3)
    find(w, s.ttk.Checkbutton, "Also move")[0].invoke()
    fake["answer"], n = False, len(fake["msgs"])
    find(w, s.ttk.Button, "Save")[0].invoke()
    t.ok("moving clips asks first", bool(w.winfo_exists()) and app.st["clips"][0]["hotkey"] == "ctrl+alt+2" and len(fake["msgs"]) > n)
    fake["answer"] = True
    find(w, s.ttk.Button, "Save")[0].invoke()
    run(0.3)
    t.ok("clips move in order, the extra one keeps its key", [c["hotkey"] for c in app.st["clips"]] ==
         ["f24", None, "f13", "ctrl+shift+1", "ctrl+alt+4"], [c["hotkey"] for c in app.st["clips"]])
    t.ok("no free key left -> none", app.next_free_hotkey() is None)
    w = settings()
    nb = find(w, s.ttk.Notebook)[0]
    t.ok("four tabs", [nb.tab(i, "text") for i in nb.tabs()] == ["Hotkeys", "Recording", "Playback", "App"])
    spin = find(w, s.ttk.Spinbox)[0]
    spin.set("33")
    find(w, s.ttk.Button, "Reset this tab")[0].invoke()
    t.ok("reset only touches the open tab", spin.get() == "33")
    find(w, s.ttk.Button, "Save")[0].invoke()
    run(0.3)
    t.ok("reset tab goes back to ctrl+alt", app.st["hotkey_pool"] == s.DEFAULTS["hotkey_pool"] and app.st["clip_a_seconds"] == 33
         and len(app.st["pool_block"]) == 3, app.st["hotkey_pool"][:3])
    # (app.quit unhooks through the library, so give it the pretend one back)
    app.pause_hotkeys()
    keyboard.add_hotkey, keyboard.remove_hotkey = fakes
    t.ok("no error boxes", not [m for m in fake["msgs"] if m[0] == "showerror"], fake["msgs"])
    app.quit()


def group_settings(t):
    """Settings files from other versions, damaged ones, and a missing drive."""
    s, fake = load()
    free = next(d for d in "ZYXWVUTSRQ" if not os.path.exists(d + ":\\"))
    app, run = make_app(s, save_dir=free + ":\\Gone\\Clips", player="auto", vmic_everywhere=True, vol_me=100,
                        record_key="f5", clips=[{"path": free + ":\\Gone\\a.wav", "title": "a", "hotkey": "ctrl+alt+1"}])
    t.ok("starts with old settings and a missing drive", run(3, lambda: bool(fake["msgs"])) and
         "can't be reached" in fake["msgs"][0][1], fake["msgs"])
    t.ok("new clips go to a folder that exists", os.path.isdir(app.st["save_dir"]), app.st["save_dir"])
    t.ok("clip with a missing file still listed", len(app.tree.get_children()) == 1)
    app.quit()
    with open(s.STATE_FILE, "w") as f:
        f.write('{"clips": [')
    app, run = make_app(s, seen=False)
    run(1)
    t.ok("starts with a damaged settings file", app.st["clip_a_key"] == "f9")
    app.quit()


def group_capture(t):
    """Real recording from your speakers, and following a speaker switch (only pretended to Windows)."""
    import ctypes
    s, _ = load()
    ctypes.windll.ole32.CoInitializeEx(None, 0)
    b = s.ReplayBuffer(2)
    for i in range(3):
        b._push(noise(0.05, i).tobytes())
    t.ok("keeps what was pushed", len(b.grab(2)) == 7200, len(b.grab(2)))
    t.ok("level is high for loud sound", b.level() > 0.7, b.level())
    b._push(bytes(400))
    t.ok("level is zero for silence", b.level() == 0)
    b.mute_until = time.monotonic() + 9
    b._push(noise(0.05).tobytes())
    t.ok("own chime is kept out", b.level() == 0)
    real, outs = s.default_output(), s.output_devices()
    if not real:
        return t.skip("real recording", "no speaker on this PC")
    state = {"def": real, "pick": ""}
    s.default_output = lambda: state["def"]
    b = s.ReplayBuffer(6, device_fn=lambda: state["pick"])
    tone = subprocess.Popen([sys.executable, "-c", (
        "import numpy as np, pyaudiowpatch as p\n"
        "pa=p.PyAudio(); t=np.arange(48000*12)/48000\n"
        "x=(150*np.sin(2*np.pi*440*t)).astype(np.int16)\n"
        "s=pa.open(format=p.paInt16,channels=2,rate=48000,output=True); s.write(np.repeat(x[:,None],2,1).tobytes())")])
    try:
        time.sleep(1.5)
        b.start()
        time.sleep(1.5)
        t.ok("records what is playing", len(b.grab(5)) > b.rate * 0.8, f"{len(b.grab(5))} samples from {b.dev_name}")
        t.ok("meter hears it", b.level() > 0, b.peak)
        t.ok("no needless restart", not b.should_restart())
        other = next((o for o in outs if o != real), None)
        if other:
            state["def"] = other
            t.ok("notices a speaker switch", b.should_restart())
            b.start()
            t.ok("records the new speaker", b.dev_name == other, b.dev_name)
            state["def"] = real
            t.ok("notices switching back", b.should_restart())
            b.start()
            time.sleep(1.2)
            t.ok("records again after switching back", len(b.grab(5)) > b.rate * 0.6, len(b.grab(5)))
            state["pick"] = other
            t.ok("uses the speaker picked in Settings", b.should_restart() and other in b.start()[0], b.dev_name)
            state["pick"] = "Unplugged speaker"
            t.ok("unplugged pick falls back", b.should_restart() and "isn't connected" in b.start()[0], b.dev_name)
            t.ok("and stays there", not b.should_restart())
        else:
            t.skip("speaker switch", "only one speaker on this PC")
    finally:
        tone.kill()
        b.close()
    t.ok("all audio connections closed", s._pa_open == 0, s._pa_open)


def drop_files(s, app, paths):
    """What Explorer does when files are dropped on a window: the real Windows message."""
    import ctypes
    k, u = ctypes.windll.kernel32, ctypes.windll.user32
    k.GlobalAlloc.restype = k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalLock.argtypes = k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    data = b"\x14\0\0\0" + bytes(12) + b"\1\0\0\0" + ("\0".join(paths) + "\0\0").encode("utf-16-le")
    h = k.GlobalAlloc(0x42, ctypes.c_size_t(len(data)))
    ctypes.memmove(k.GlobalLock(h), data, len(data))
    k.GlobalUnlock(h)
    hwnd = s._u32.GetParent(s.c_void_p(app.root.winfo_id()))
    get = u.GetWindowLongW
    get.argtypes = [ctypes.c_void_p, ctypes.c_int]
    accepts = bool(get(hwnd, -20) & 0x10)                      # WS_EX_ACCEPTFILES
    u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    u.PostMessageW(hwnd, 0x233, h, None)
    return accepts


def group_list(t):
    """Drag & drop, volume per clip, tags, sharing."""
    import numpy as np
    s, fake = load()
    tmp = os.environ["APPDATA"]
    app, run = make_app(s)
    run(0.6)
    t.ok("empty list explains what to do", bool(app.empty_lbl.winfo_manager()))
    folder = os.path.join(tmp, "my sounds é")
    os.makedirs(folder)
    for i, n in enumerate(("one.wav", "two.wav")):
        s.write_wav16(os.path.join(folder, n), noise(0.3, i + 1, 3000), 48000)
    one = os.path.join(tmp, "single 😀.wav")
    s.write_wav16(one, noise(0.3, 7, 3000), 48000)
    accepts = drop_files(s, app, [one, folder])
    c = app.st["clips"]
    t.ok("dropping a file and a folder imports all 3", run(5, lambda: len(c) == 3) and accepts, (accepts, fake["msgs"], c))
    run(0.3)
    t.ok("hint goes away, tags stay hidden until used", not app.empty_lbl.winfo_manager() and not app.tag_box.winfo_manager()
         and "tags" not in app.tree["displaycolumns"])

    def peak(p):
        return int(np.abs(s.read_wav16(p)[0].astype(int)).max())

    def raw(p):
        with open(p, "rb") as f:
            return f.read()
    a, before = c[0], raw(c[0]["path"])
    full = peak(a["path"])
    app.set_volumes([a], 50)
    t.ok("volume 50% halves it", run(3, lambda: a.get("vol") == 50) and abs(peak(a["path"]) - full / 2) <= 1, a)
    run(0.3)
    t.ok("volume shown in the list", app.tree.set("0", "vol") == "50%" and app.tree.set("1", "vol") == "100%")
    for v in (5, 130, 20):
        s.set_clip_volume(a, v)
    s.set_clip_volume(a, 100)
    t.ok("back to 100% is bit-for-bit the original", raw(a["path"]) == before and "vol" not in a
         and not os.listdir(s.VOL_DIR), a)
    got = s.set_clip_volume(a, 9999)
    t.ok("can't be made to distort", 32000 <= peak(a["path"]) <= 32300 or got == 400, (got, peak(a["path"])))
    loud = got
    real_write = s.write_wav16

    def busy(*x):
        raise PermissionError("in use")
    s.write_wav16 = busy
    try:
        s.set_clip_volume(c[1], 50)
    except PermissionError:
        pass
    s.write_wav16 = real_write
    t.ok("file in use: nothing changes", "vol" not in c[1] and len(os.listdir(s.VOL_DIR)) == 1, os.listdir(s.VOL_DIR))
    app.do_rename(a, "renamed")
    run(0.5)
    s.set_clip_volume(a, 100)
    t.ok("volume survives a rename", raw(a["path"]) == before)
    s.set_clip_volume(a, 60)
    ed = s.ClipEditor(app, 0)
    run(0.4)
    ed.end = ed.n // 2
    ed.save_trim()
    t.ok("editing keeps the full-volume original", "vol" not in a and raw(s.original_backup_path(a["path"])) == before
         and not os.path.exists(s.volume_base_path(a["path"])), a)
    ed.restore()
    ed.close()
    t.ok("restore original works after a volume change", np.array_equal(s.read_wav16(a["path"])[0],
         s.read_wav16(one)[0]))

    def dialog():
        run(0.3)
        return [w for w in app.root.winfo_children() if isinstance(w, s.tk.Toplevel) and w.winfo_viewable()][-1]

    def press(w, text):
        for x in w.winfo_children():
            if isinstance(x, s.ttk.Button) and str(x.cget("text")) == text:
                x.invoke()
                return True
            if press(x, text):
                return True
        return False
    app.tree.selection_set("1")
    app.volume_dialog()
    w = dialog()
    press(w, "Back to 100%")
    press(w, "Save")
    run(0.4)
    t.ok("volume window opens and closes", not w.winfo_exists() and not [m for m in fake["msgs"] if m[0] == "showerror"], fake["msgs"])

    app.tree.selection_set("0", "1")
    app.new_tag_dialog([c[0], c[1]])
    w = dialog()
    next(x for x in w.winfo_children() if isinstance(x, s.ttk.Entry)).insert(0, "#Memes, Loud ones")
    press(w, "Add")
    run(0.2)
    app.tag_clips([c[2]], ["memes", "Games"])
    t.ok("tags added, same tag not doubled", app.all_tags() == ["Games", "Loud ones", "Memes"], app.all_tags())
    t.ok("filter and column appear", bool(app.tag_box.winfo_manager()) and "tags" in app.tree["displaycolumns"])
    t.ok("all columns fit in the window", sum(app.tree.column(x, "width") for x in app.tree["displaycolumns"])
         <= app.tree.winfo_width() < app.root.winfo_width() - 20,
         [app.tree.column(x, "width") for x in app.tree["displaycolumns"]] + [app.tree.winfo_width()])
    # nothing gets pushed out or cut off, whatever the window size
    app.show_update_banner("9.9", "https://x", "")
    c.extend({"path": c[0]["path"], "title": f"more {i}", "hotkey": None} for i in range(30))
    for size in ("940x520", "640x340", "1500x900"):
        app.root.geometry(size)
        app.refresh_list()
        run(0.3)
        shown = [x for x in app.tree["displaycolumns"]]
        t.ok(f"{size}: buttons and columns fit", app.del_btn.winfo_rooty() + app.del_btn.winfo_height() <=
             app.root.winfo_rooty() + app.root.winfo_height() and app.tree.winfo_height() > 60 and
             sum(app.tree.column(x, "width") for x in shown) <= app.tree.winfo_width() and {"title", "hotkey"} <= set(shown),
             (shown, app.tree.winfo_height()))
        did = []
        app.volume_dialog, app.play_selected = lambda: did.append("vol"), lambda: did.append("play")
        for col, want in (("vol", "vol"), ("hotkey", "play")):
            app.tree.see("0")
            app.root.update()
            box = app.tree.bbox("0", col) if col in shown else None
            if box:
                did.clear()
                app.on_double_click(type("E", (), {"x": box[0] + 5, "y": box[1] + 5}))
                t.ok(f"{size}: double-click on {col}", did == [want], did)
        del app.volume_dialog, app.play_selected
    del c[3:]
    app.banner.pack_forget()
    app.root.geometry("940x520")
    app.refresh_list()
    run(0.3)
    app.tag_filter.set("# Loud ones")
    app.refresh_list()
    n_loud = len(app.tree.get_children())
    app.tag_filter.set(app.ALL_CLIPS)
    app.search.set("games")
    n_search = len(app.tree.get_children())
    app.search.set("")
    t.ok("filter and search find tags", (n_loud, n_search) == (2, 1), (n_loud, n_search))
    app.tree.selection_set("0", "1")
    app.fill_tag_menu()
    t.ok("tag menu lists them", app.tag_menu.index("end") == 4, app.tag_menu.index("end"))
    app.update_selection_ui()
    t.ok("right-click menu entries line up", [app.menu.entrycget(i, "label") for i in (5, 6, 7, 8, 9, 11)] ==
         ["Volume...", "Tags", "Share 2 clips with friends...", "Show in folder", "★ Favorite 2 clips", "Delete 2 clips"],
         [app.menu.entrycget(i, "label") for i in (5, 6, 7, 8, 9, 11)])
    for col in app.SORT_LABELS:
        app.sort_by(col)

    # the menus
    def pop():
        return getattr(app.root, "popup", None)

    def mouse(p, label, click=True):
        n = next(n for n, r in enumerate(p.rows) if p.menu.entrycget(r[0], "label").startswith(label))
        y = p.rows[n][3] + p.row // 2
        e = type("E", (), {"x": 30, "y": y})          # (Tk drops made-up mouse events while a menu is open)
        p.on_move(e)
        if click:
            p.on_click(e)

    def key(*names):
        for k in names:
            pop().on_key(type("E", (), {"keysym": k}))
    more_btn = next(w for f in app.root.winfo_children() for w in f.winfo_children()
                    if isinstance(w, s.ttk.Button) and "More" in str(w.cget("text")))
    more_btn.invoke()
    run(0.2)
    w = pop().win
    l, top_, r_, b_ = s.work_area(w.winfo_rootx(), w.winfo_rooty())
    t.ok("More menu opens on screen, under its button", w.winfo_viewable() and w.winfo_rootx() >= l
         and w.winfo_rootx() + w.winfo_width() <= r_ and w.winfo_rooty() >= more_btn.winfo_rooty() + more_btn.winfo_height(),
         w.geometry())
    called, app.check_online = [], lambda silent: called.append(silent)
    mouse(pop(), "Check for updates")
    t.ok("clicking an entry runs it and closes the menu", called == [False] and pop() is None, called)
    del app.check_online
    more_btn.invoke()
    run(0.1)
    pop().on_press(type("E", (), {"x_root": -5000, "y_root": -5000}))
    t.ok("clicking elsewhere closes it", pop() is None)

    app.tree.selection_set("0")
    app.root.update()
    x, y, _, _ = app.tree.bbox("0", "title")
    app.tree.event_generate("<Button-3>", x=x + 5, y=y + 5)
    run(0.2)
    t.ok("right-click opens the clip menu", pop() and len(pop().rows) == 11, pop())
    mouse(pop(), "Tags", click=False)
    t.ok("resting on Tags opens its submenu", run(2, lambda: pop().child is not None))
    sub = pop().child
    ticks = [sub.cv.itemcget(i, "text") for i in sub.cv.find_all() if sub.cv.type(i) == "text"].count("✓")
    t.ok("submenu lists the tags and ticks this clip's", len(sub.rows) == len(app.all_tags()) + 1
         and ticks == len(c[0]["tags"]), (ticks, c[0]["tags"]))
    mouse(sub, "Games")
    t.ok("ticking a tag works", "Games" in c[0]["tags"] and pop() is None, c[0]["tags"])
    s.PopupMenu(app.menu, 100, 100)
    app.root.update()
    key(*["Down"] * 7, "Right", "Down")
    names = [pop().current.menu.entrycget(pop().current.rows[pop().current.hot][0], "label")]
    key("Up", "Return")
    t.ok("arrow keys and Enter work", names == ["Loud ones"] and "Games" not in c[0]["tags"] and pop() is None, (names, c[0]["tags"]))
    s.PopupMenu(app.menu, 100, 100)
    key(*["Down"] * 7, "Right", "Escape", "Escape")
    t.ok("Esc closes the submenu, then the menu", pop() is None)
    app.tree.selection_set("0", "1")
    app.update_selection_ui()
    s.PopupMenu(app.menu, 99999, 99999)
    w = pop().win
    l, top_, r_, b_ = s.work_area(w.winfo_rootx(), w.winfo_rooty())
    t.ok("stays on screen in the corner", w.winfo_rootx() + w.winfo_width() <= r_ and w.winfo_rooty() + w.winfo_height() <= b_, w.geometry())
    mouse(pop(), "Rename")
    t.ok("greyed-out entries do nothing", pop() is not None)
    pop().close()
    app.tag_clips(c, [f"tag {i}" for i in range(80)])
    s.PopupMenu(app.menu, 100, 100)
    key(*["Down"] * 3, "Right", "Up")
    sub = pop().current
    t.ok("a very long tag list fits and scrolls", sub.menu is app.tag_menu and sub.win.winfo_height() < app.root.winfo_screenheight()
         and sub.cv.canvasy(sub.win.winfo_height()) >= sub.rows[-1][3] + sub.row, sub.win.geometry())
    pop().close()
    app.tag_clips(c, [f"tag {i}" for i in range(80)], on=False)

    # share with a friend: pack -> dropped onto another list
    s.set_clip_volume(a, 50)
    a["fav"] = True
    pack = os.path.join(tmp, "for you.sprclips")
    fake["answer"] = False                                       # "Show it in its folder?" -> no
    app.start_share([a, c[2]], pack)
    t.ok("pack is saved", run(5, lambda: any("Send it to a friend" in m[1] for m in fake["msgs"])), fake["msgs"][-2:])
    info = s.read_backup_info(pack)
    t.ok("pack holds nothing private", set(info["clips"][0]) == {"title", "sha1", "file", "tags"} and not info["settings"]
         and tmp not in json.dumps(info), info)
    sent, mine = raw(a["path"]), os.path.join(tmp, "friend")
    app.st["save_dir"] = mine
    app.st["clips"][:] = [{"path": os.path.join(tmp, "x", "renamed.wav"), "title": "renamed", "hotkey": "ctrl+alt+1"}]
    fake["answer"] = True
    drop_files(s, app, [pack])
    t.ok("friend drops it and gets the clips", run(6, lambda: any("2 clips added" in m[1] for m in fake["msgs"])), fake["msgs"][-2:])
    f = app.st["clips"]
    t.ok("same sound, own free hotkeys, tags kept", len(f) == 3 and raw(f[1]["path"]) == sent and
         [x["hotkey"] for x in f] == ["ctrl+alt+1", "ctrl+alt+2", "ctrl+alt+3"] and "Memes" in f[1]["tags"]
         and "vol" not in f[1] and not f[1].get("fav") and f[0]["path"].endswith("x\\renamed.wav"), f)
    drop_files(s, app, [pack])
    t.ok("adding it twice changes nothing", run(6, lambda: any("2 already here" in m[1] for m in fake["msgs"])) and len(f) == 3)

    # backup keeps volume + tags
    s.set_clip_volume(f[1], 40)
    out = os.path.join(tmp, "v.sprbackup")
    s.write_backup(app.st, out)
    st2 = {**json.loads(json.dumps(s.DEFAULTS)), "save_dir": os.path.join(tmp, "pcx"), "clips": []}
    s.restore_backup(st2, out)
    g = st2["clips"][0]
    ok = g.get("vol") == 40 and "Memes" in g["tags"]
    s.set_clip_volume(g, 100)
    t.ok("backup keeps volume, tags and the 100% version", ok and raw(g["path"]) == sent, g)
    t.ok("no error boxes", not [m for m in fake["msgs"] if m[0] == "showerror"], [m for m in fake["msgs"] if m[0] == "showerror"])
    app.quit()


def group_editor(t):
    """The clip editor's controls, used with a (made-up) mouse."""
    s, fake = load()
    p = os.path.join(os.environ["APPDATA"], "e.wav")
    s.write_wav16(p, noise(2, 1, 3000), 48000)
    app, run = make_app(s, clips=[{"path": p, "title": "e", "hotkey": None}])
    run(0.3)
    import ctypes

    def walk(w):
        yield w
        for x in w.winfo_children():
            yield from walk(x)
    a = time.process_time()                                     # (own work only: other tests run at the same time)
    app.change_keys()
    took = time.process_time() - a
    t.ok("Settings opens quickly", took < 0.6, took)
    [w for w in app.root.winfo_children() if isinstance(w, s.tk.Toplevel) and w.winfo_viewable()][-1].destroy()
    a = time.process_time()
    ed = s.ClipEditor(app, 0)
    took = time.process_time() - a
    left = [str(w) for w in walk(ed.win) if ctypes.windll.user32.GetUpdateRect(ctypes.c_void_p(w.winfo_id()), None, 0)]
    c = ctypes.c_int(0)
    ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(s._u32.GetParent(s.c_void_p(ed.win.winfo_id()))), 14,
                                               ctypes.byref(c), 4)
    cloaked = c.value & 1                                       # 1 = hidden by the app itself
    ed.player.play = lambda *a, **k: None                       # silent
    run(0.4)

    def drag(w, x1, x2, y=8):
        w.event_generate("<Button-1>", x=int(x1), y=y)
        w.event_generate("<B1-Motion>", x=int(x2), y=y)
        w.event_generate("<ButtonRelease-1>", x=int(x2), y=y)
        app.root.update()
    t.ok("opens fully drawn and quickly", not left and cloaked == 0 and took < 0.6, (left, cloaked, took))
    t.ok("waveform fills the window", ed.win.winfo_width() - ed.cv.winfo_width() <= 34,
         (ed.win.winfo_width(), ed.cv.winfo_width()))
    t.ok("editor fits the screen", ed.win.winfo_height() < min(700, ed.win.winfo_screenheight()), ed.win.winfo_height())
    drag(ed.cv, ed.PAD, ed.PAD + ed.W / 4)
    drag(ed.cv, ed.PAD + ed.W, ed.PAD + ed.W * 3 / 4)
    t.ok("trim handles follow the mouse", abs(ed.start - ed.n / 4) < 200 and abs(ed.end - ed.n * 3 / 4) < 200, (ed.start, ed.end))
    drag(ed.cv, ed.PAD + ed.W / 2, ed.PAD + ed.W / 2)
    t.ok("cursor goes where you click", abs(ed.cursor - ed.n / 2) < 200, ed.cursor)
    keys = {k for k, v in s.EFFECT_DEFAULTS.items()}
    t.ok("every effect setting has a control", keys <= set(ed.ev), keys - set(ed.ev))
    bad = []
    for on_key, sliders in ed.sliders.items():
        for sl in sliders:
            ed.set_effects(s.EFFECT_DEFAULTS)
            drag(sl, 0, sl.w)
            top = sl.var.get()
            if top != sl.hi or not ed.efx[on_key] or not sl.on:
                bad.append((on_key, top, sl.hi))
            drag(sl, sl.w, 0)
            if sl.var.get() != sl.lo:
                bad.append((on_key, sl.var.get(), sl.lo))
    t.ok("every slider reaches both ends and switches its effect on", not bad and len(ed.sliders) == 11, bad)
    ed.set_effects({**s.EFFECT_DEFAULTS, "echo_on": True, "bass_on": True})
    t.ok("groups say how many are on", [c.cget("text") for c, _ in ed.groups.values()] == ["2 on", "", ""])
    ed.apply_preset(next(iter(s.EFFECT_PRESETS)))
    t.ok("presets still work", s.effects_active(ed.efx))
    traces = len(ed.vol.trace_info())
    ed.close()
    run(0.2)
    t.ok("sliders clean up after closing", traces == 1 and not ed.vol.trace_info())
    t.ok("no error boxes", not [m for m in fake["msgs"] if m[0] == "showerror"], fake["msgs"])
    app.quit()


def group_effects(t):
    import numpy as np
    s, _ = load()
    x = np.arange(int(48000 * 0.8)) / 48000
    a = (9000 * np.sin(2 * np.pi * 180 * x) * (1 + 0.3 * np.sin(2 * np.pi * 5 * x))).astype(np.int16)
    a = np.repeat(a[:, None], 2, 1)
    bad = []
    for name, e in s.EFFECT_PRESETS.items():
        try:
            y = s.apply_effects(a, 48000, {**s.EFFECT_DEFAULTS, **e})
            if len(y) < 4800 or not np.isfinite(np.asarray(y, float)).all() or (s.effects_active({**s.EFFECT_DEFAULTS, **e})
                                                                               and np.abs(y.astype(int)).max() < 50):
                bad.append(name)
        except Exception as err:
            bad.append(f"{name}: {err!r}")
    t.ok(f"all {len(s.EFFECT_PRESETS)} effect presets make sound", not bad, bad)


def group_backup(t):
    import zipfile
    s, fake = load()
    tmp = os.environ["APPDATA"]
    d1, d2 = os.path.join(tmp, "pc1"), os.path.join(tmp, "pc2")
    os.makedirs(d1)
    clips = []
    for i, name in enumerate(["Laugh", "Café & naïve 😀", "Boom"]):
        p = os.path.join(d1, f"{name}.wav")
        s.write_wav16(p, noise(0.3, i + 10), 48000)
        clips.append({"path": p, "title": name, "hotkey": f"ctrl+alt+{i + 1}", **({"fav": True} if i == 1 else {})})
    os.makedirs(s.ORIG_DIR, exist_ok=True)
    s.write_wav16(s.original_backup_path(clips[0]["path"]), noise(0.6, 50), 48000)
    pc1 = {**json.loads(json.dumps(s.DEFAULTS)), "save_dir": d1, "clip_a_seconds": 7, "rec_start_key": "f4", "stop_all_key": None,
           "clips": clips + [{"path": os.path.join(d1, "gone.wav"), "title": "Gone", "hotkey": None}]}
    out = os.path.join(tmp, "b.sprbackup")
    t.ok("backup counts clips and names unreadable ones", s.write_backup(pc1, out) == (3, ["Gone"]))
    t.ok("no private paths in the backup", d1 not in zipfile.ZipFile(out).read("backup.json").decode("utf-8")
         and "save_dir" not in s.read_backup_info(out)["settings"])

    def raw(p):
        return open(p, "rb").read()
    pc2 = {**json.loads(json.dumps(s.DEFAULTS)), "save_dir": d2, "clips": []}
    r = s.restore_backup(pc2, out, True)
    t.ok("new PC: every clip identical", [raw(c["path"]) for c in pc2["clips"]] == [raw(c["path"]) for c in clips], r)
    t.ok("new PC: names, hotkeys, favorites", [(c["title"], c["hotkey"], bool(c.get("fav"))) for c in pc2["clips"]]
         == [(c["title"], c["hotkey"], bool(c.get("fav"))) for c in clips], pc2["clips"])
    t.ok("new PC: settings back, folder kept", (pc2["clip_a_seconds"], pc2["rec_start_key"], pc2["stop_all_key"],
         pc2["save_dir"]) == (7, "f4", None, d2), pc2)
    t.ok("edited clip can still restore its original", raw(s.original_backup_path(pc2["clips"][0]["path"]))
         == raw(s.original_backup_path(clips[0]["path"])))
    t.ok("recorded date kept", abs(pc2["clips"][0]["added"] - os.stat(clips[0]["path"]).st_ctime) < 2)
    before = json.dumps(pc2)
    r = s.restore_backup(pc2, out, True)
    t.ok("restoring twice adds nothing", r["same"] == 3 and not r["files"] and json.dumps(pc2) == before, r)

    os.makedirs(os.path.join(tmp, "pc3"))
    mine = os.path.join(tmp, "pc3", "Laugh.wav")
    s.write_wav16(mine, noise(0.2, 99), 48000)
    keep = raw(mine)
    pc3 = {**json.loads(json.dumps(s.DEFAULTS)), "save_dir": os.path.join(tmp, "pc3"),
           "clips": [{"path": mine, "title": "Laugh", "hotkey": "ctrl+alt+1"},
                     {"path": os.path.join(tmp, "nope", "Boom.wav"), "title": "Boom", "hotkey": "f12"}]}
    r = s.restore_backup(pc3, out, False)
    t.ok("your own clip with the same name is untouched", raw(mine) == keep and pc3["clips"][0]["path"] == mine)
    t.ok("taken hotkey gets a free one", len(r["rekeyed"]) == 1 and
         len({c["hotkey"] for c in pc3["clips"]}) == len(pc3["clips"]) == 4, (r, pc3["clips"]))
    t.ok("lost file comes back to its clip", raw(pc3["clips"][1]["path"]) == raw(clips[2]["path"])
         and pc3["clips"][1]["hotkey"] == "f12", pc3["clips"][1])
    t.ok("'only clips' leaves settings alone", pc3["clip_a_seconds"] == 5)

    def refused(name, data):
        p = os.path.join(tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        try:
            s.read_backup_info(p)
            return False
        except ValueError:
            return True
    good = raw(out)
    t.ok("junk and cut-off files are refused", refused("junk", b"hello") and refused("cut", good[:len(good) // 2]))
    evil = os.path.join(tmp, "evil.sprbackup")
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("x.wav", b"not audio")
        z.writestr("backup.json", json.dumps({"app": "SoundpadRecorder", "format": 1, "settings": {"clip_a_seconds": "x", "clips": 5},
                   "clips": [{"title": "..\\..\\evil", "file": "x.wav"}, {"title": "nofile"}, 7]}))
    pc4 = {**json.loads(json.dumps(s.DEFAULTS)), "save_dir": os.path.join(tmp, "pc4"), "clips": []}
    r = s.restore_backup(pc4, evil, True)
    t.ok("bad entries are skipped safely", len(r["failed"]) == 3 and not pc4["clips"] and pc4["clip_a_seconds"] == 5
         and not os.listdir(pc4["save_dir"]), r)

    # through the real window
    app, run = make_app(s, save_dir=d1, clips=clips)
    run(0.6)
    out2 = os.path.join(tmp, "ui.sprbackup")
    app.start_backup(out2)
    t.ok("window: backup finishes", run(8, lambda: any("Backup saved" in m[1] for m in fake["msgs"])), fake["msgs"])
    app.st["clips"].clear()
    app.st["save_dir"] = os.path.join(tmp, "pc5")
    app.ask_restore(out2)
    t.ok("window: restore finishes", run(8, lambda: any("3 clips restored" in m[1] for m in fake["msgs"])), fake["msgs"])
    run(0.3)
    t.ok("window: list, hotkeys, Soundpad and disk updated", len(app.tree.get_children()) == 3 and
         "ctrl+alt+3" in fake["keys"] and len(fake["list"]) == 3 and
         len(json.load(open(s.STATE_FILE, encoding="utf-8"))["clips"]) == 3, fake["list"])
    app.quit()


def private_registry(folder):
    """A registry file of our own, only visible to this process. The real registry isn't touched."""
    import ctypes
    a = ctypes.WinDLL("advapi32")
    a.RegLoadAppKeyW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    h = ctypes.c_void_p()
    err = a.RegLoadAppKeyW(os.path.join(folder, "test.hiv"), ctypes.byref(h), 0xF003F, 0, 0)
    if err:
        raise OSError(f"no private registry ({err})")
    return h.value


def group_mic(t):
    """Playing straight into the mic: setup and undo (private registry), the sound, and Settings."""
    import ctypes, hashlib, threading, winreg as w
    import numpy as np
    s, fake = load()
    tmp = os.environ["APPDATA"]
    # ---- setup and undo
    root = private_registry(tmp)
    unite, ours = "{27384E53-9860-0AC3-9519-C60EBCAA2C71}", s.MICFX_CLSID
    default = ["{C18E2F7E-933D-4965-B7D1-1EEF228D2AF3}"]
    F = s._FX
    kinds = {"soundpad": {F + "7": (unite, 1), s._FX_MODES: (default, 7)}, "plain": {}, "list": {F + "15": ([unite], 7), F + "7": (unite, 1)},
             "older": {F + "1": (unite, 1), F + "2": (unite, 1)}, "turned off": {s._FX_OFF: (1, 4)}}
    ids = {}
    for n, (kind, vals) in enumerate(kinds.items()):
        g = "{01ddb36b-ff1f-4ad1-b103-82d6be0897%02x}" % n
        ids[kind] = "{0.0.1.00000000}." + g
        with w.CreateKey(root, f"{s._CAPTURE_KEY}\\{g}\\FxProperties") as k:
            for name, (v, ty) in vals.items():
                w.SetValueEx(k, name, 0, ty, v)

    def fx(kind):
        with w.OpenKey(root, f"{s._CAPTURE_KEY}\\{s._mic_guid(ids[kind])}\\FxProperties") as k:
            return {w.EnumValue(k, i)[0]: w.EnumValue(k, i)[1:] for i in range(w.QueryInfoKey(k)[1])}
    prog, data, restarts = os.path.join(tmp, "prog"), os.path.join(tmp, "data"), []
    make = lambda: s.MicSetup(root, prog, data, lambda: restarts.append(1))
    out = os.path.join(tmp, "r.json")
    expect = {"soundpad": (F + "7", ours), "plain": (F + "7", ours), "list": (F + "15", [unite, ours]), "older": (F + "2", ours),
              "turned off": (F + "7", ours)}
    good = undone = True
    for kind in kinds:
        code = s.mic_setup_main(["install", ids[kind], out], make())
        slot, want = expect[kind]
        now = fx(kind)
        good &= code == 0 and now[slot][0] == want and fake["on_mic"](ids[kind], root) and not (now.get(s._FX_OFF) or (0,))[0]
        good &= kind == "older" or now[s._FX_MODES][0] == default
        undone &= s.mic_setup_main(["remove", "-", out], make()) == 0 and fx(kind) == kinds[kind] and not fake["on_mic"](ids[kind], root)
    t.ok("add-on goes on every kind of mic", good, {k: fx(k) for k in kinds})
    t.ok("taking it off puts each mic back exactly", undone, {k: fx(k) for k in kinds})
    t.ok("nothing left behind afterwards", not os.path.exists(prog) and not os.path.exists(data) and
         all(not _key(w, root, k) for k in (s._CLSID_KEY, s._APO_KEY, s._OURS_KEY)))
    m = make()
    m.install(s._mic_guid(ids["soundpad"]))
    dll = glob.glob(os.path.join(prog, "sprmicfx-*.dll"))
    built = os.path.join(HERE, "micfx", "sprmicfx.dll")
    raw = open(dll[0], "rb").read() if len(dll) == 1 else b""
    copy = os.path.join(tmp, "copy.dll")                       # (loading it would keep the real one in use)
    open(copy, "wb").write(raw)
    t.ok("the add-on's file is complete", raw[:2] == b"MZ" and ctypes.WinDLL(copy).DllGetClassObject is not None and
         (not os.path.exists(built) or open(built, "rb").read() == raw), dll)
    m.install(s._mic_guid(ids["soundpad"]))
    m.install(s._mic_guid(ids["plain"]))
    t.ok("installing twice or on another mic keeps the first one's settings", fx("soundpad") == kinds["soundpad"] and
         F + "7" in fx("plain"), fx("soundpad"))
    with w.OpenKey(root, f"{s._CAPTURE_KEY}\\{s._mic_guid(ids['plain'])}\\FxProperties", 0, w.KEY_SET_VALUE) as k:
        w.SetValueEx(k, F + "7", 0, 1, unite)                # e.g. Soundpad puts itself back meanwhile
    m.remove()
    t.ok("an add-on someone else put there since then stays", fx("plain")[F + "7"][0] == unite, fx("plain"))
    n = len(restarts)
    code = s.mic_setup_main(["install", "{0.0.1.00000000}.{00000000-0000-0000-0000-000000000000}", out], make())
    r = json.load(open(out))
    t.ok("a mic that can't have it: clear message, nothing left", code == 1 and "doesn't allow" in r["error"] and
         not _key(w, root, s._CLSID_KEY) and not os.path.exists(prog), r)
    t.ok("a wrong mic id is refused", s.mic_setup_main(["install", "..\\..\\Run", out], make()) == 1)
    t.ok("backups don't carry the mic choice to another PC", not {"play_via", "fx_mic", "hear_on"} & set(s.BACKUP_SETTINGS) and
         "send_vol" in s.BACKUP_SETTINGS)

    # ---- the sound: a pretend add-on that takes 10 ms at a time from the same kind of shared memory
    s.MICFX_SHM = "Local\\SprTest%d" % os.getpid()
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateFileMappingW.restype = k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.CreateFileMappingW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_wchar_p]
    k32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_size_t]
    size, N = 88 + 96000 * 8 * 4, 96000
    view = k32.MapViewOfFile(k32.CreateFileMappingW(ctypes.c_void_p(-1), None, 4, 0, size, s.MICFX_SHM), 6, 0, 0, size)
    head = np.ctypeslib.as_array((ctypes.c_uint32 * 4).from_address(view))
    pos = np.ctypeslib.as_array((ctypes.c_longlong * 3).from_address(view + 16))
    got, on = [], {"run": True, "live": True, "gaps": 0}

    def engine(rate, ch):
        head[:] = 0x4D525053, 1, rate, ch
        ring = np.ctypeslib.as_array((ctypes.c_float * (N * ch)).from_address(view + 88)).reshape(N, ch)
        nxt = time.perf_counter()
        while on["run"]:
            nxt += 0.01
            time.sleep(max(0, nxt - time.perf_counter()))
            if not on["live"]:
                continue
            a, b = int(pos[1]), int(pos[0])
            take = min(rate // 100, b - a) if 0 <= b - a <= N else 0
            if take > 0:
                got.append(ring[np.arange(a, a + take) % N].copy())
            pos[1], pos[2] = (a if take >= 0 and 0 <= b - a <= N else b) + take, pos[2] + 1
    st = dict(s.DEFAULTS, play_via="mic")
    said = []
    player = s.MicPlayer(st, s.Soundpad(), said.append)
    x = np.stack([8000 * np.sin(2 * np.pi * 440 * np.arange(48000) / 48000)] * 2, 1).astype(np.int16)
    wav = os.path.join(tmp, "tone.wav")
    s.write_wav16(wav, x, 48000)
    pos[0] = pos[1] = N - 500                                   # so it wraps around the end of the ring
    th = threading.Thread(target=engine, args=(48000, 1), daemon=True)
    th.start()
    player.play(wav, speakers=False)
    time.sleep(1.5)
    y = np.concatenate(got)[:, 0] if got else np.zeros(1)
    t.ok("the whole clip arrives in the mic, unchanged", len(y) == 48000 and np.abs(y - x[:, 0] / 32768).max() < 1e-4,
         (len(y), said))
    got.clear()
    st["send_vol"] = 50
    player.play(wav, speakers=False)
    time.sleep(0.4)
    player.stop()
    time.sleep(0.05)
    n = sum(map(len, got))
    time.sleep(0.3)
    t.ok("volume for others works", got and abs(np.abs(np.concatenate(got)).max() - 4000 / 32768) < 0.002)
    t.ok("stop is immediate", 0.2 * 48000 < n < 0.5 * 48000 and sum(map(len, got)) == n, (n, sum(map(len, got))))
    got.clear()
    st["send_vol"] = 100
    quiet = os.path.join(tmp, "quiet.wav")
    s.write_wav16(quiet, x // 8, 48000)
    player.play(wav, speakers=False)
    time.sleep(0.3)
    player.play(quiet, speakers=False)
    time.sleep(1.4)
    y = np.abs(np.concatenate(got)[:, 0])
    t.ok("a new clip replaces the one playing", 47000 < len(y) - np.nonzero(y > 0.05)[0].max() <= 48100, len(y))
    got.clear()
    on["live"] = False
    time.sleep(0.4)
    player.play(wav, speakers=False)
    time.sleep(0.5)
    on["live"] = True
    time.sleep(1.0)
    n = sum(map(len, got))
    t.ok("nobody using the mic: the clip moves on instead of waiting", 0.2 * 48000 < n < 0.75 * 48000, n)
    on["run"] = False
    th.join()
    t.ok("sound is converted to the mic's own format", s.to_format(x, 48000, 16000, 1).shape == (16000, 1) and
         abs(np.abs(s.to_format(x, 48000, 44100, 2)).max() - 8000 / 32768) < 0.001)

    # ---- hearing it yourself: the real Windows calls, with silence
    if s.default_endpoint(0)[0]:
        s.write_wav16(wav, np.zeros((24000, 2), np.int16), 48000)
        begin = time.time()
        import ctypes as c
        c.windll.ole32.CoInitializeEx(None, 0)
        player.to_speakers(player.turn, *player.load(wav))
        t.ok("plays on your own speakers, at normal speed", 0.4 < time.time() - begin < 1.5 and not said, (time.time() - begin, said))
    else:
        t.skip("plays on your own speakers", "this PC has no speaker right now")
    t.ok("mics and speakers are listed with their ids", all(i.startswith("{0.0.1") for i, _ in s.endpoints(1)) and
         all(i.startswith("{0.0.0") for i, _ in s.endpoints(0)))

    # ---- in the app
    s.endpoints = lambda flow: [(ids["soundpad"], "Mic A"), (ids["plain"], "Mic B")] if flow else [("{0.0.0}.x", "Spk")]
    s.default_endpoint = lambda flow: s.endpoints(flow)[0]
    s.write_wav16(wav, x, 48000)
    app, run = make_app(s, clips=[{"path": wav, "title": "Tone", "hotkey": "ctrl+alt+1"}])
    run(0.8)
    t.ok("Soundpad is still the default", app.sp is app.soundpad and "Soundpad" in app.sp_status.get(), app.sp_status.get())

    def walk(x):
        for c_ in x.winfo_children():
            yield c_
            yield from walk(c_)

    def text(x):
        try:
            return str(x.cget("text"))
        except Exception:
            return ""

    def settings(via=None, mic=None, vol=None):
        app.change_keys()
        win = [x for x in app.root.winfo_children() if x.winfo_class() == "Toplevel"][-1]
        nb = next(x for x in walk(win) if x.winfo_class() == "TNotebook")
        nb.select(2)
        run(0.1)
        if via:
            next(x for x in walk(win) if x.winfo_class() == "TRadiobutton" and text(x).startswith(via)).invoke()
        if mic:
            box = next(x for x in walk(win) if x.winfo_class() == "TCombobox" and "Mic A" in x.cget("values"))
            box.set(mic)
            box.event_generate("<<ComboboxSelected>>")
        if vol:
            next(x for x in walk(win) if isinstance(x, s.Slider)).set(vol)
        run(0.1)
        return win, lambda label: next(x for x in walk(win) if x.winfo_class() == "TButton" and text(x) == label).invoke()
    before = len(fake["cmds"])
    win, press = settings("Straight")
    fake["answer"] = False
    press("Save")
    run(0.3)
    t.ok("saying No changes nothing", not fake["setup"] and app.st["play_via"] == "soundpad")
    fake["answer"], fake["setup_says"] = True, {"ok": False, "error": "nope"}
    settings("Straight")[1]("Save")
    run(1, lambda: any("nope" in m[1] for m in fake["msgs"]))
    t.ok("if it fails, Soundpad keeps working", app.st["play_via"] == "soundpad" and app.sp is app.soundpad and
         any("nope" in m[1] for m in fake["msgs"]))
    fake["setup_says"] = {"ok": True}
    settings("Straight", "Mic B", vol=40)[1]("Save")
    run(2, lambda: "Playing into" in app.sp_status.get())
    t.ok("switching puts it on the picked mic and says so", app.st["play_via"] == "mic" and app.st["fx_mic"] == ids["plain"] and
         fake["setup"][-1] == ("install", ids["plain"]) and "✓" in app.sp_status.get() and app.st["hear_vol"] == 40 and
         "It works" in fake["msgs"][-1][1], (app.sp_status.get(), fake["msgs"][-1]))
    played = []
    app.mic_player.play = lambda p, a=True, b=True: played.append((p, a, b))
    fake["cmds"].clear()
    app.tree.selection_set("0")
    app.play_selected()
    fake["keys"]["ctrl+alt+1"]() if "ctrl+alt+1" in fake["keys"] else [f() for k, f in fake["keys"].items() if "1" in str(k)][:1]
    run(1, lambda: len(played) > 1)
    t.ok("Play and hotkeys use the mic, not Soundpad", len(played) == 2 and played[0] == (wav, True, True) and
         not any("DoPlay" in c_ for c_ in fake["cmds"]), (played, fake["cmds"]))
    n = len(fake["setup"])
    settings()[1]("Save")
    run(0.3)
    t.ok("saving Settings again doesn't ask again", len(fake["setup"]) == n)
    app.quit()
    app, run = make_app_again(s)
    run(0.8)
    t.ok("it's remembered after a restart", app.direct and app.st["fx_mic_name"] == "Mic B")
    fake["heard"] = "the mic stayed quiet"
    fake["setup"].append(("removed", ""))                       # e.g. a Windows update took it off
    app.sp_now()
    run(1, lambda: "missing" in app.sp_status.get())
    t.ok("says so when the add-on has gone missing", "missing" in app.sp_status.get(), app.sp_status.get())
    settings("Soundpad")[1]("Save")
    run(2, lambda: not app.direct)
    t.ok("switching back removes it", app.st["play_via"] == "soundpad" and fake["setup"][-1][0] == "remove" and
         app.sp is app.soundpad and app.st["fx_mic"] == "")
    settings("Straight", "Mic A")[1]("Save")
    run(2, lambda: len(fake["setup"]) and fake["setup"][-1][0] == "remove" and not app.direct)
    t.ok("if Windows blocks it, it offers to switch back", not app.direct and any("didn't come through" in m[1] for m in fake["msgs"]))
    t.ok("no errors along the way", not [m for m in fake["msgs"] if m[0] == "showerror" and "nope" not in m[1]], fake["msgs"][-3:])
    app.quit()


def _key(w, root, path):
    try:
        w.CloseKey(w.OpenKey(root, path))
        return True
    except OSError:
        return False


def make_app_again(s):
    """Starts the app with the settings the last one left."""
    app = s.App()

    def run(secs, until=None):
        end = time.time() + secs
        while time.time() < end and not (until and until()):
            app.root.update()
            time.sleep(0.01)
        return until() if until else True
    return app, run


def group_oldexe(t):
    """Starts the real app from the new code inside each old exe."""
    src = open(SRC, encoding="utf-8").read()
    nl = chr(10)
    probe = ISOLATE + r'''
def main():
    import traceback
    res = {}
    try:
        fake = _isolate()
        save_state({"seen_help": True, "last_seen_version": VERSION, "auto_update_check": False})
        app = App()
        def run(secs):
            end = time.time() + secs
            while time.time() < end:
                app.root.update(); time.sleep(0.01)
        run(2.5)
        res["listen"] = app.listen.get()
        p = os.path.join(os.environ["APPDATA"], "n.wav")
        x = (np.random.default_rng(1).normal(0, 4000, (24000, 2))).astype(np.int16)
        write_wav16(p, x, 48000)
        app.import_files([p]); run(1.5)
        set_clip_volume(app.st["clips"][0], 50); app.tag_clips(app.st["clips"], ["T"])
        app.tree.selection_set("0"); app.volume_dialog(); run(0.4)
        write_backup({"clips": app.st["clips"]}, os.path.join(os.environ["APPDATA"], "p" + PACK_EXT), pack=True)
        app.change_keys(); run(0.4)
        out = os.path.join(os.environ["APPDATA"], "b" + BACKUP_EXT)
        write_backup(app.st, out)
        st2 = dict(app.st, clips=[], save_dir=os.path.join(os.environ["APPDATA"], "r"))
        res["restored"] = len(restore_backup(st2, out)["files"])
        res["effects"] = sum(len(apply_effects(x, 48000, {**EFFECT_DEFAULTS, **e})) > 0 for e in EFFECT_PRESETS.values())
        res["presets"] = len(EFFECT_PRESETS)
        res["errors"] = [m for m in fake["msgs"] if m[0] == "showerror"]
        app.quit()
    except BaseException:
        res["crash"] = traceback.format_exc()[-900:]
    with open(os.path.join(os.environ["APPDATA"], "probe.json"), "w") as f:
        json.dump(res, f)
'''
    code = src.replace(nl + "def main():", nl + "def _real_main():", 1)
    code = code.replace(nl + 'if __name__ == "__main__":', probe + nl + 'if __name__ == "__main__":')
    code = code[:code.index('VERSION = "')] + 'VERSION = "999.0"' + code[code.index('"', code.index('VERSION = "') + 11) + 1:]
    exes = sorted(glob.glob(os.path.join(HERE, "old_exes", "*.exe")))
    for name in NEED_EXES:
        if name not in [os.path.basename(e) for e in exes]:
            t.skip(f"starts inside {name}", f"put that version's exe in old_exes/{name}")
    for exe in exes:
        name = os.path.basename(exe)
        r = subprocess.run([sys.executable, os.path.join(HERE, "check_old_exe.py"), exe], capture_output=True, text=True)
        t.ok(f"{name} has every module we import", r.returncode == 0, r.stdout + r.stderr[-300:])
        data = os.path.join(os.environ["APPDATA"], name)
        app = os.path.join(data, "SoundpadRecorder", "app")
        os.makedirs(app)
        open(os.path.join(data, "SPR_TEST"), "w").close()
        with open(os.path.join(app, "soundpad_recorder.py"), "w", encoding="utf-8") as f:
            f.write(code)
        with open(os.path.join(app, "version.txt"), "w") as f:
            f.write("999.0")
        try:
            run_hidden(exe, dict(os.environ, APPDATA=data), 70)
            res = json.load(open(os.path.join(data, "probe.json")))
        except Exception as e:
            res = {"crash": repr(e)}
        try:                                             # the admin helper, asked to do nothing
            res["helper"] = os.path.join(data, "check.json")
            with open(os.path.join(app, "soundpad_recorder.py"), "w", encoding="utf-8") as f:
                f.write(src[:src.index('VERSION = "')] + 'VERSION = "999.0"' + src[src.index('"', src.index('VERSION = "') + 11) + 1:])
            run_hidden(exe, dict(os.environ, APPDATA=data), 40, f'--mic-setup check - "{res["helper"]}"')
            helper = json.load(open(res["helper"])) == {"ok": True}
        except Exception as e:
            helper = repr(e)
        t.ok(f"mic setup helper starts inside {name}", helper is True, helper)
        t.ok(f"app runs inside {name}", "crash" not in res and "Listening:" in res["listen"] and res["restored"] == 1
             and res["effects"] == res["presets"] and not res["errors"], res)


GROUPS = {k[6:]: v for k, v in list(globals().items()) if k.startswith("group_")}


def child(name):
    t = T()
    try:
        hide_windows()
        GROUPS[name](t)
    except BaseException:
        import traceback
        t.ok(f"{name} ran to the end", False, traceback.format_exc()[-1200:])
    with open(os.path.join(os.environ["APPDATA"], "result.json"), "w", encoding="utf-8") as f:
        json.dump(t.out, f)
        f.flush()
    os._exit(0)


def main():
    names = sys.argv[1:] or list(GROUPS)
    unknown = [n for n in names if n not in GROUPS]
    if unknown:
        raise SystemExit(f"Unknown group: {unknown}. Groups: {', '.join(GROUPS)}")
    begin, jobs = time.time(), []
    for n in names:                                    # side by side, each with its own folders
        d = tempfile.mkdtemp(prefix=f"sprtest_{n}_")
        open(os.path.join(d, "SPR_TEST"), "w").close()
        log = open(os.path.join(d, "log.txt"), "w", encoding="utf-8")
        env = dict(os.environ, APPDATA=d, PYTHONIOENCODING="utf-8", PYTHONFAULTHANDLER="1")
        jobs.append((n, d, log, subprocess.Popen([sys.executable, os.path.abspath(__file__), "--child", n],
                                                 env=env, stdout=log, stderr=log)))
    failed = skipped = passed = 0
    for n, d, log, p in jobs:
        try:
            code = p.wait(timeout=max(1, 170 - (time.time() - begin)))
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            code = "timed out"
        log.close()
        try:
            res = json.load(open(os.path.join(d, "result.json"), encoding="utf-8"))
        except Exception:
            tail = open(os.path.join(d, "log.txt"), encoding="utf-8", errors="replace").read()[-1200:]
            res = [["FAIL", f"{n} crashed or hung ({code})", tail]]
        print(f"\n{n}")
        for state, what, detail in res:
            print(f"  {state}  {what}" + (f"\n        {detail}" if detail else ""))
            failed, skipped, passed = failed + (state == "FAIL"), skipped + (state == "SKIP"), passed + (state == "PASS")
        shutil.rmtree(d, ignore_errors=True)
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped in {time.time() - begin:.0f} s")
    print("ALL PASSED" if not failed and not skipped else
          "FAILED - do not release" if failed else "Passed, but something was skipped (see above)")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(sys.argv[2])
    main()
