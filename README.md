<p align="center"><img src="logo.png" width="128" alt="Soundpad Recorder logo"></p>

# Soundpad Recorder

**Instant replay + soundboard in one.** Clip the last few seconds of whatever your PC is playing and it gets its own hotkey — ready to play through your mic in Discord or games. The app plays sounds itself through a free virtual mic (VB-Cable), so you don't need Soundpad; it can still use [Soundpad](https://store.steampowered.com/app/629520/Soundpad/) if you have no virtual mic.

## Download

👉 **[Download the latest version](../../releases/latest)** — grab `Soundpad-Recorder-vX.Y.zip`, unzip, and run `Soundpad Recorder.exe`.

> ⚠️ **Don't use the green "Code → Download ZIP" button** — that's the source code, not the app, and it can't update itself. Use the **Releases** link above.

No Python or anything else to install. Windows 10 or 11, plus **one** of:
- **VB-Cable** (free — the app installs it for you: *More ▾ → Playback & virtual mic → Set up a virtual mic*), or
- **Soundpad (Steam)**, the old way.

### Playing sounds without Soundpad

The app plays each clip into your headphones **and** into the virtual mic. The first time, it offers to make the virtual mic your **Windows mic**, so every app on *"Default"* hears your sounds. It passes your real mic through too, and gives Windows your normal mic back when you close the app. Apps where you picked a mic by hand (Discord usually does: *Settings → Voice & Video → Input Device*) need it set to *Default* once; **Which apps miss my sounds?** lists any app still reading your real mic directly.

*Settings → Playback & virtual mic* (or click the status at the top right) has **Listen on** (Windows' default speaker, or pick one), volumes for what others hear / what you hear, **Test what others hear**, and the choice between this app and Soundpad. *More ▾ → Import my Soundpad sounds* copies your whole Soundpad list over, hotkeys included.

> Windows may say *"Windows protected your PC"* because the app isn't code-signed. Click **More info → Run anyway**.

## How it works

The app keeps listening to your PC audio in the background. Press a key and the last few seconds are saved:

| Key | Does |
| --- | --- |
| **F9** | Save the **last 5 seconds** |
| **F10** | Save the **last 10 seconds** |
| **F6** / **F7** | Manual record **start** / **stop** (up to 5 min) |
| **F8** | Stop the sound that's playing |
| **Ctrl+Alt+1, 2, 3 …** | Play your saved clips (each new clip gets the next free one) |

Every saved clip is:
1. saved as a `.wav` (default: `Documents\Soundpad Recordings`),
2. given its own play hotkey, which plays it into your headphones + mic (through the virtual mic, or Soundpad).

All keys can be rebound in **Settings** — click a key's button and press the combo you want. You can also set clip lengths, turn keys off, use one key to start *and* stop recording, and change the save folder.

Right-click a clip in the list to **Play**, **Set hotkey**, **Clear hotkey**, **Show in folder** or **Delete** (removes it from Soundpad and deletes the file). **Shift+click / Ctrl+click** (or **Ctrl+A**) to select several clips and delete them all at once.

**Sort** by clicking a column header (★, *Recorded clip*, *Hotkey*); click again to flip ▲/▼.
**Favorites:** click a clip's ☆ to make it ★. Favorites can't be deleted until you unfavorite them.

**Edit a clip:** right-click it → **✂ Edit clip…**
- Drag the red handles to trim, click or drag the waveform to scrub, Space to play/stop.
- **Volume** slider, **Normalize** (makes it as loud as it can go without distorting), **Fade in / Fade out**. You hear changes live; orange in the waveform means it would distort.
- **Effects:** Echo (delay + amount), Reverb (size + mix), Pitch (−12…+12 semitones, same length), Speed (0.5×–2×), Bass boost, Muffled, Phone / radio (with grit), Robot (tone), Stutter (repeats + length), **Auto-tune** (pick a note C–B and the voice is held on it, or tick *Key's scale* to snap to that key's notes), **Crowd** (sounds like lots of people saying it: People + Spread), Reverse clip / Reverse result (tick both for a ghostly reverse-reverb swell). Tick an effect or drag its slider, press Play to hear it. **40 presets** set the sliders in one click: rooms (Bathroom, Cathedral, Cave, Canyon echo, Stadium announcer, Outer space), voices (Chipmunk, Helium, Demon, Giant, Movie trailer, Robot, Dalek, Ghost), speed (Sped up, Nightcore, Slowed + reverb, Vaporwave, Slow-mo), radio (Phone call, Walkie-talkie, Megaphone, Drive-thru speaker), muffled (Next room, Underwater, Neighbour's party), loud (Bass boosted, Deep fried), auto-tune (One note, Robot, Singer, Chipmunk), crowds (Crowd, Small group, Stadium crowd, Angry mob, Choir, Chipmunk army) and Reversed / Stutter. Results are auto-limited so they never distort.
- *Save changes* overwrites the clip (its hotkey keeps working; the original is backed up and **↺ Restore original** puts it back). *Save as new clip* keeps the original.
- Editor playback goes to your speakers only, not your mic.

**List columns:** ★, name, **Length**, **Added** (when the clip was recorded / imported) and **Hotkey**. Click a header to sort, click again to flip (e.g. *Added ▼* = newest first). Clips shorter than 1 second show ⚠ so accidental ones are easy to spot.

**Hotkey clashes:** when you set a hotkey, the app asks before taking it from another clip, and warns if Soundpad already uses that key (a sound's hotkey in Soundpad, or Soundpad's own Stop / Play / Random... hotkeys). Clip hotkeys that clash show *⚠ Soundpad* in the list, and new clips skip keys Soundpad uses.

**Rename:** right-click → *Rename…* (or **F2**). Renames the file too and updates Soundpad.
**Search:** type in the box above the list (**Ctrl+F**, Esc clears).
**Import sound files:** drag mp3 / wav / m4a / flac / wma files (or a folder) onto the window, or click **Import audio…**. They get a hotkey like any clip. (.ogg needs Microsoft's free *Web Media Extensions*.)

**What to record** (Settings): *Everything you hear* (default), *Only this app* (e.g. just a game or `chrome.exe`), or *Everything except this app* (e.g. leave `Discord.exe` voices out of your clips). Needs Windows 10 (2004) or newer.

**Tray:** closing the window keeps the app running in the tray (by the clock) so hotkeys keep working. Click the icon to open it; right-click → *Quit* to close it fully. Opening the app again also brings the window back. Can be turned off in Settings.

**Saved-clip pop-up + sound:** every time a clip is saved you hear a short chime and a small box in the bottom-right corner shows its name and hotkey (it never steals focus from your game). If nothing was recorded you get a lower sound and "Nothing saved". Each can be turned off in Settings. The chime is automatically kept out of your next clips.

**Start with Windows** (Settings, off by default): the app starts hidden in the tray when you log in, so hotkeys are always ready.

**Delete** moves the .wav to the Recycle Bin. To get one back: restore it from the Recycle Bin, then drag it onto the app.

**Auto-level new clips** (Settings, off by default) makes every new recording/import about the same loudness.

## Desktop shortcut

First move `Soundpad Recorder.exe` somewhere permanent (e.g. `Documents\Soundpad Recorder\`) — not inside the zip or Downloads. Then either:
- in the app: **More ▾ → Create desktop shortcut**, or
- right-click `Soundpad Recorder.exe` → **Show more options** → **Send to** → **Desktop (create shortcut)**.

Tip: right-click the running app's taskbar icon → **Pin to taskbar** for one-click access.

## Updating

**Automatic (v1.4 and later):** when the app starts it checks this page for a newer release. If there is one, a yellow bar appears — click **Install now** and the app downloads the update (≈10 KB) and restarts. You can also use **Update ▾ → Check for updates online**, or turn the startup check off in **Settings**.

**By hand:** updates are tiny `.sprupdate` files attached to each [release](../../releases). Either:
- drag the `.sprupdate` file onto `Soundpad Recorder.exe`, or
- click **Update ▾ → Install from file…** and pick it.

> Coming from v1.2 or v1.3? Install the v1.4 update by hand once — after that, updates are automatic.

The current version is shown in the window title. You only need the full zip again if a release says so.

## Troubleshooting

- **Hotkeys don't work while a game is focused** → right-click the exe → *Run as administrator*.
- **"Nothing to save"** → nothing was playing on your PC in the last few seconds.
- **"Soundpad: NOT running"** → open Soundpad from Steam (the app tries to start it for you).
- It records whatever is your **Windows default output device**, and follows it if you switch.
- Crash details are saved to `%APPDATA%\SoundpadRecorder\crash.log`.

---

## For developers

**Files**

| File | What it is |
| --- | --- |
| `soundpad_recorder.py` | The whole app (UI, replay buffer, Soundpad pipe client, hotkeys). |
| `launcher.py` | What gets built into the exe. Installs `.sprupdate` files and runs the newest app code. |
| `make_update.py` | Packs `soundpad_recorder.py` into a `.sprupdate` file. |
| `icon.ico` / `logo.png` | App icon (exe) and logo. The window icon is embedded in `soundpad_recorder.py` so updates can change it. |

**Run from source**

```powershell
pip install pyaudiowpatch keyboard numpy
python soundpad_recorder.py
```

**Build the exe**

```powershell
pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name "Soundpad Recorder" --icon icon.ico --add-data "icon.ico;." launcher.py
```

**Ship an update**

1. Edit `soundpad_recorder.py` and bump `VERSION`.
2. `python make_update.py` → `updates\Soundpad Recorder Update vX.Y.sprupdate`
3. Attach it to a new GitHub release.

Only changes to `soundpad_recorder.py` can ship as an update. Adding a new third-party library needs a rebuilt exe.

**How it talks to Soundpad:** through Soundpad's remote-control named pipe `\\.\pipe\sp_remote_control` (`GetSoundlist()`, `DoAddSound("…")`, `DoPlaySound(i, speakers, mic)`, `DoStopSound()`, …). Audio is captured with WASAPI loopback via [PyAudioWPatch](https://github.com/s0d3s/PyAudioWPatch).

*Not affiliated with Soundpad or Leppsoft.*
