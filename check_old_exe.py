"""
Before shipping an update: check that soundpad_recorder.py only imports modules that an
OLD Soundpad Recorder.exe already contains. Updates (.sprupdate / the yellow bar) replace only
soundpad_recorder.py and run it inside whatever exe the user has, so a module the old exe
doesn't bundle crashes the app on start (that is what broke v1.12: tkinter.font).

    python check_old_exe.py "path\\to\\old\\Soundpad Recorder.exe"

Exit code 0 = OK, 1 = something is missing.
"""
import ast
import io
import os
import sys
import zipfile

from PyInstaller.archive.readers import CArchiveReader

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "soundpad_recorder.py")


def bundled_modules(exe):
    car = CArchiveReader(exe)
    mods = set()
    for name, entry in car.toc.items():
        low, kind = name.lower(), entry[-1]
        if low.startswith("pyz") and low.endswith(".pyz"):
            mods |= set(car.open_embedded_archive(name).toc.keys())      # the main module library
        elif kind in ("m", "M", "s"):
            mods.add(name)                                               # start-up modules, e.g. struct
        elif low.endswith(".pyd"):          # extension modules, e.g. numpy\fft\_pocketfft_internal...
            mods.add(name.replace("\\", "/").split(".")[0].replace("/", "."))
        elif low == "base_library.zip":
            with zipfile.ZipFile(io.BytesIO(car.extract(name))) as z:
                for f in z.namelist():
                    if f.endswith(".pyc"):
                        m = f[:-4].replace("/", ".")
                        mods.add(m[:-9] if m.endswith(".__init__") else m)
    return mods


def imported_modules(path):
    """{module: line} for every import in the file, including ones inside functions."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                found.setdefault(a.name, node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.setdefault(node.module, node.lineno)
            for a in node.names:   # "from tkinter import font" loads the SUBMODULE tkinter.font
                if _is_module(f"{node.module}.{a.name}"):
                    found.setdefault(f"{node.module}.{a.name}", node.lineno)
    return found


def _is_module(name):
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    have = bundled_modules(sys.argv[1]) | set(sys.builtin_module_names)
    missing = [(m, line) for m, line in sorted(imported_modules(SRC).items()) if m not in have]
    if missing:
        print("NOT in the old exe (updates would crash there):")
        for mod, line in missing:
            print(f"  line {line}: {mod}")
        sys.exit(1)
    print(f"OK - every import is available in {os.path.basename(sys.argv[1])}")


if __name__ == "__main__":
    main()
