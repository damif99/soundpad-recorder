"""
Soundpad Recorder launcher (this is what gets built into the .exe).

The exe is the "engine": Python + audio/keyboard libraries + a bundled copy of
soundpad_recorder.py. Small updates (.sprupdate files) only replace
soundpad_recorder.py, which is installed to %APPDATA%\\SoundpadRecorder\\app.
The launcher runs whichever copy has the higher version.

Install an update by dragging the .sprupdate file onto the exe, or with the
app's "Update..." button.
"""
# --- Everything the app (and future updates) may import must be imported here,
# --- so PyInstaller bundles it into the exe.
import collections, ctypes, csv, glob, hashlib, json, math, os, queue, random   # noqa: E401,F401
import runpy, shutil, struct, subprocess, sys, threading, time, wave, webbrowser  # noqa: E401,F401
import urllib.request, zipfile  # noqa: E401,F401
import xml.etree.ElementTree  # noqa: F401
from datetime import datetime  # noqa: F401
import tkinter as tk  # noqa: F401
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk  # noqa: F401
import keyboard  # noqa: F401
import numpy  # noqa: F401
import pyaudiowpatch  # noqa: F401

import soundpad_recorder as bundled


def installed_update():
    """Path of an installed update that is newer than the bundled code, else None."""
    code = os.path.join(bundled.UPDATE_DIR, "soundpad_recorder.py")
    ver_file = os.path.join(bundled.UPDATE_DIR, "version.txt")
    if os.path.exists(code) and os.path.exists(ver_file):
        with open(ver_file) as f:
            ver = f.read().strip()
        if bundled.version_tuple(ver) > bundled.version_tuple(bundled.VERSION):
            return code
    return None


def main():
    args = sys.argv[1:]
    updates = [a for a in args if a.lower().endswith(".sprupdate")]
    if updates:
        try:
            ver = bundled.install_update_file(updates[-1])
            if bundled.version_tuple(ver) <= bundled.version_tuple(bundled.VERSION):
                r = tk.Tk(); r.withdraw()
                messagebox.showinfo(bundled.APP_NAME, f"That update (v{ver}) is not newer than "
                                    f"this app (v{bundled.VERSION}), so nothing changed.")
                r.destroy()
            else:
                os.environ["SPR_UPDATED"] = ver
        except Exception as e:
            r = tk.Tk(); r.withdraw()
            messagebox.showerror(bundled.APP_NAME, f"That update couldn't be installed:\n{e}")
            r.destroy()

    sys.argv = [sys.argv[0]] + [a for a in args if not a.lower().endswith(".sprupdate")]
    code = installed_update()
    if code:
        runpy.run_path(code, run_name="__main__")
    else:
        bundled.main()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        import traceback
        log = os.path.join(bundled.DATA_DIR, "crash.log")
        try:
            os.makedirs(bundled.DATA_DIR, exist_ok=True)
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"\n--- {datetime.now()}\n{traceback.format_exc()}")
        except Exception:
            pass
        try:
            r = tk.Tk(); r.withdraw()
            messagebox.showerror(bundled.APP_NAME, "Soundpad Recorder crashed:\n\n"
                                 f"{traceback.format_exc()[-800:]}\n\nDetails saved to:\n{log}")
        except Exception:
            pass
