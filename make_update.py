"""
Make a small update file for your friends.

1. Edit soundpad_recorder.py and bump VERSION (e.g. "1.2" -> "1.3").
2. Run:  python make_update.py
3. Send them  updates\\Soundpad Recorder Update v1.3.sprupdate  (a few KB).
   They drag it onto "Soundpad Recorder.exe" (or use the app's Update... button).

Only changes to soundpad_recorder.py can go out this way. If you add a NEW
third-party library (pip install ...), you must rebuild and send the full exe.
"""
import ast
import json
import os
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "soundpad_recorder.py")

with open(SRC, "rb") as f:
    code = f.read()
compile(code, SRC, "exec")  # refuse to ship code with syntax errors

version = None
for node in ast.parse(code).body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "VERSION" for t in node.targets):
        version = ast.literal_eval(node.value)
if not version:
    raise SystemExit("VERSION not found in soundpad_recorder.py")

out_dir = os.path.join(HERE, "updates")
os.makedirs(out_dir, exist_ok=True)
out = os.path.join(out_dir, f"Soundpad Recorder Update v{version}.sprupdate")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("manifest.json", json.dumps({"app": "SoundpadRecorder", "version": version}))
    z.writestr("soundpad_recorder.py", code)

print(f"Made {out}  ({os.path.getsize(out) / 1024:.0f} KB)")
