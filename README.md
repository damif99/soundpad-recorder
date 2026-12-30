<p align="center"><img src="logo.png" width="128" alt="Soundpad Recorder logo"></p>

# Soundpad Recorder

**Instant replay for your soundboard.** Clip the last few seconds of whatever your PC is playing and it lands straight in [Soundpad](https://store.steampowered.com/app/629520/Soundpad/) with its own hotkey — ready to play through your mic in Discord or games.

## Download

👉 **[Download the latest version](../../releases/latest)** — grab `Soundpad-Recorder-vX.Y.zip`, unzip, and run `Soundpad Recorder.exe`.

> ⚠️ **Don't use the green "Code → Download ZIP" button** — that's the source code, not the app, and it can't update itself. Use the **Releases** link above.

No Python or anything else to install. You need Windows 10 or 11 and **Soundpad (Steam)** set up as your mic as usual, or the new [play without Soundpad](#play-without-soundpad-beta) option.

> Windows may say *"Windows protected your PC"* because the app isn't code-signed. Click **More info → Run anyway**.

## How it works

The app keeps listening to your PC audio in the background. Press a key and the last few seconds are saved:

| Key | Does |
| --- | --- |
| **F9** | Save the **last 5 seconds** |
| **F10** | Save the **last 10 seconds** |
| **F6** / **F7** | Manual record **start** / **stop** (up to 5 min) |
| **F8** | Stop whatever Soundpad is playing |
| **Ctrl+Alt+1, 2, 3 …** | Play your saved clips (each new clip gets the next free one) |

Every saved clip is:
1. saved as a `.wav` (default: `Documents\Soundpad Recordings`),
2. added to your Soundpad list automatically,
3. given its own play hotkey, which plays it through Soundpad (speakers + mic).

**Your own keys for new clips:** *Settings → Hotkeys → Keys for new clips*. Make a rule (click the two boxes to set which keys to hold, then pick numbers, letters, F-keys or the number pad), or click **Record my keys** and press a block of keys in the order you want. For a macro pad or extra keys, set them to send F13–F24 or combos like Ctrl+Alt+Shift+1 in the pad's own software first: a key that just sends "1" looks the same as the 1 on your keyboard.

All keys can be rebound in **Settings** — click a key's button and press the combo you want. You can also set clip lengths, turn keys off, use one key to start *and* stop recording, and change the save folder.

Right-click a clip in the list to **Play**, **Set hotkey**, **Clear hotkey**, **Show in folder** or **Delete** (removes it from Soundpad and deletes the file). **Shift+click / Ctrl+click** (or **Ctrl+A**) to select several clips and delete them all at once.

**Sort** by clicking a column header (★, *Recorded clip*, *Hotkey*); click again to flip ▲/▼.
**Favorites:** click a clip's ☆ to make it ★. Favorites can't be deleted until you unfavorite them.

**Edit a clip:** right-click it → **✂ Edit clip…**
- Drag the red handles to trim, click or drag the waveform to scrub, Space to play/stop.
- **Volume** slider, **Normalize** (makes it as loud as it can go without distorting), **Fade in / Fade out**. You hear changes live; orange in the waveform means it would distort.
- **Effects** (sorted into Audio, Voice and Creative): Echo (delay + amount), Reverb (size + mix), Pitch (−12…+12 semitones, same length), Speed (0.5×–2×), Bass boost, Muffled, Phone / radio (with grit), Robot (tone), Stutter (repeats + length), **Auto-tune** (pick a note C–B and the voice is held on it, or tick *Key's scale* to snap to that key's notes), **Crowd** (sounds like lots of people saying it: People + Spread), Reverse clip / Reverse result (tick both for a ghostly reverse-reverb swell). Tick an effect or drag its slider, press Play to hear it. **40 presets** set the sliders in one click: rooms (Bathroom, Cathedral, Cave, Canyon echo, Stadium announcer, Outer space), voices (Chipmunk, Helium, Demon, Giant, Movie trailer, Robot, Dalek, Ghost), speed (Sped up, Nightcore, Slowed + reverb, Vaporwave, Slow-mo), radio (Phone call, Walkie-talkie, Megaphone, Drive-thru speaker), muffled (Next room, Underwater, Neighbour's party), loud (Bass boosted, Deep fried), auto-tune (One note, Robot, Singer, Chipmunk), crowds (Crowd, Small group, Stadium crowd, Angry mob, Choir, Chipmunk army) and Reversed / Stutter. Results are auto-limited so they never distort.
- *Save changes* overwrites the clip (its hotkey keeps working; the original is backed up and **↺ Restore original** puts it back). *Save as new clip* keeps the original.
- Editor playback goes to your speakers only, not your mic.

**List columns:** ★, name, **Length**, **Added** (when the clip was recorded / imported) and **Hotkey**. Click a header to sort, click again to flip (e.g. *Added ▼* = newest first). Clips shorter than 1 second show ⚠ so accidental ones are easy to spot.

**Hotkey clashes:** when you set a hotkey, the app asks before taking it from another clip, and warns if Soundpad already uses that key (a sound's hotkey in Soundpad, or Soundpad's own Stop / Play / Random... hotkeys). Clip hotkeys that clash show *⚠ Soundpad* in the list, and new clips skip keys Soundpad uses.

**Rename:** right-click → *Rename…* (or **F2**). Renames the file too and updates Soundpad.
**Search:** type in the box above the list (**Ctrl+F**, Esc clears).
**Drag & drop:** drag mp3 / wav / m4a / flac / wma files (or a folder) onto the window, or click **Import audio…**. They get a hotkey like any clip. (.ogg needs Microsoft's free *Web Media Extensions*.)

### Play without Soundpad (beta)

*Settings → Playback → Straight into my mic, without Soundpad*. Pick your mic and press *Save*: Windows asks for permission once and all sound cuts out for a few seconds, so don't do it in a call or a game. The app then plays a short beep into the mic to check that it works.

- Keep your normal mic selected in Discord and games. There's no virtual cable.
- Choose where you hear clips, and how loud they are for you and for others, on the same tab.
- Sounds you play from Soundpad itself don't reach that mic while this is on.
- It works by adding a small audio effect to your mic. The effect isn't code-signed, so Windows may block it on some PCs. If the beep doesn't come through, the app offers to switch back.
- **Before deleting the app, switch back to *Soundpad (default)***. That removes the effect and puts your mic back as it was.

### More

**What to record** (*Settings → Recording*): *Everything you hear* (default), *Only this app* (e.g. just a game or `chrome.exe`), or *Everything except this app* (e.g. leave `Discord.exe` voices out of your clips). Needs Windows 10 (2004) or newer.

**Tray:** closing the window keeps the app running in the tray (by the clock) so hotkeys keep working. Click the icon to open it; right-click → *Quit* to close it fully. Opening the app again also brings the window back. Can be turned off in Settings.

**Saved-clip pop-up + sound:** every time a clip is saved you hear a short chime and a small box in the bottom-right corner shows its name and hotkey (it never steals focus from your game). If nothing was recorded you get a lower sound and "Nothing saved". Each can be turned off in Settings. The chime is automatically kept out of your next clips.

**Start with Windows** (Settings, off by default): the app starts hidden in the tray when you log in, so hotkeys are always ready.

**Delete** moves the .wav to the Recycle Bin. To get one back: restore it from the Recycle Bin, then drag it onto the app.

**Sound meter:** the bar next to *Listening* moves when the app can hear your PC. If it stays at *nothing playing* while you hear sound, check *Settings → Recording → Speaker to record*.

**Volume per clip:** double-click a clip's *Volume* (or right-click → *Volume…*, also for several clips at once). The clip can't be turned up so far that it distorts, and *Back to 100%* always gives the exact original.

**Tags:** right-click → *Tags* → *New tag…*. Once a clip has a tag, a filter appears next to the search box (All, ★ Favorites, each tag, No tag). Search finds tags too.

**Share with friends:** select clips → right-click → *Share with friends…* makes one `.sprclips` file. Your friend drags it onto their app (v1.20 or newer) and the clips get free hotkeys. It only holds the sounds, names and tags. For friends without the app, send the `.wav` (*Show in folder*).

**Backup:** *More ▾ → Back up everything…* saves all your clips, hotkeys and settings in one `.sprbackup` file. Keep it on another drive or in the cloud. *More ▾ → Restore from backup…* (or drag the file onto the window) brings them back on this PC or a new one. It never deletes or overwrites clips you already have. Sounds you added to Soundpad yourself aren't included.

**Auto-level new clips** (Settings, off by default) makes every new recording/import about the same loudness.

## Desktop shortcut

First move `Soundpad Recorder.exe` somewhere permanent (e.g. `Documents\Soundpad Recorder\`) — not inside the zip or Downloads. Then either:
- in the app: **More ▾ → Create desktop shortcut**, or
- right-click `Soundpad Recorder.exe` → **Show more options** → **Send to** → **Desktop (create shortcut)**.

Tip: right-click the running app's taskbar icon → **Pin to taskbar** for one-click access.

## Updating

**Automatic (v1.4 and later):** when the app starts it checks this page for a newer release. If there is one, an update bar appears — click **Install now** and the app downloads the update (≈10 KB) and restarts. You can also use **Update ▾ → Check for updates online**, or turn the startup check off in **Settings**.

**By hand:** updates are tiny `.sprupdate` files attached to each [release](../../releases). Either:
- drag the `.sprupdate` file onto `Soundpad Recorder.exe`, or
- click **Update ▾ → Install from file…** and pick it.

> Coming from v1.2 or v1.3? Install the v1.4 update by hand once — after that, updates are automatic.

The current version is shown in the window title. You only need the full zip again if a release says so.

## Troubleshooting

- **Hotkeys don't work while a game is focused** → right-click the exe → *Run as administrator*.
- **"Nothing to save"** → nothing was playing on your PC in the last few seconds.
- **"Mic add-on is missing"** → open *Settings → Playback* and press *Save* to put it back (a Windows update or another sound app can take it off).
- **"Soundpad: NOT running"** → open Soundpad from Steam (the app tries to start it for you).
- It records your **Windows default speaker** and follows it when you switch. To always record one speaker, pick it in *Settings → Recording → Speaker to record*.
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
