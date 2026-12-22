# tripcut

Turn the footage of a long trip, shot on several cameras, into one film.

tripcut puts every video from every camera on one timeline, sorted by recording date. You watch and pick the good moments, then put them in order and add maps, dates, text, music, transitions, colours and stabilization. Last, you export the film. The tool does no automatic editing: you choose, and tripcut makes browsing and choosing fast.

It is a single Python file with no packages to install. It runs on your computer and opens in your web browser. Your footage stays on your disk and is never modified.

## Features

- **Clips:** every clip from every camera by date, with previews you can scrub with the mouse. Fix a camera clock that was wrong, for the whole trip or from a given clip on.
- **Selections:** mark in and out points (`I` / `O`), star a moment (`S`), rate them, name them.
- **Film:** your selections as a list or as pictures, with the timeline below. Reorder and trim them, cut a part out, put clips on top of another one (you talk, the picture shows something else), add title cards and transitions.
- **Map:** import a GPX track and add animated map cards that follow your way from one clip to the next.
- **Sound and music:** camera sound per selection, songs on a music row with automatic ducking, and loudness evened out at export.
- **Look:** a film look, cameras matched to each other, per-selection colour sliders, and stabilization.
- **Export:** MP4 (H.264 or H.265), cut from the original files. Intel Quick Sync is used when available. A new export reuses the parts that did not change.
- **Versions:** automatic backups of your work, and copies you can export and import.

## Requirements

- **Python 3.12** or newer: <https://www.python.org/downloads/>
- **FFmpeg** with `ffmpeg` and `ffprobe` on your PATH. It needs a "full" build that includes `libvidstab` (stabilization) and `zimg` (colour conversion).
- A recent **Chrome or Edge** browser.
- An internet connection only for the map backgrounds (OpenStreetMap tiles); everything else works offline.

tripcut is developed and tested on **Windows 11**. The code also has the pieces for macOS and Linux, but they have not been tested.

## Installation

### Windows

1. Install Python and FFmpeg with winget (in PowerShell or a Command Prompt):

   ```
   winget install Python.Python.3.12
   winget install Gyan.FFmpeg
   ```

2. **Close the terminal and open a new one**, so that it finds the new programs. Check:

   ```
   python --version
   ffmpeg -version
   ```

3. Get tripcut:

   ```
   git clone https://github.com/<your-user-name>/tripcut.git
   cd tripcut
   ```

   Or download the ZIP from the GitHub page (green **Code** button, then **Download ZIP**) and unzip it.

### macOS and Linux (not tested)

Install Python 3.12+ and FFmpeg with your package manager, for example `brew install python ffmpeg` or `sudo apt install python3 ffmpeg`. Then check that your FFmpeg has stabilization:

```
ffmpeg -hide_banner -filters | grep vidstab
```

Then get tripcut with `git clone` as above, and use `python3` instead of `python`.

## Starting

```
python tripcut.py
```

Your browser opens at <http://127.0.0.1:8765> on a start page, where you create a project or open a recent one. Leave the terminal open while you work; press `Ctrl+C` in it to stop tripcut.

Other ways to start it:

```
python tripcut.py --project D:\trip_project                            # open (or create) a project
python tripcut.py --project D:\trip_project D:\footage\fuji D:\footage\gopro   # ...and add footage folders
python tripcut.py --port 8800 --no-browser                             # another port, no browser opened
```

### Where to put the project

A project is a folder holding the library, your selections and settings, plus the previews, proxies and exports tripcut makes. Proxies can take **several GB**, so put the project on a disk with room, and **not inside OneDrive or Dropbox**. The footage folders are only read; they can be on an external drive. If the drive comes back under another letter, point the folder to its new place in **⚙ Menu → Project & folders**.

## First steps

1. **⚙ Menu → Project & folders:** add your footage folders (and your GPX track, if you have one). tripcut reads the clips, then makes previews and proxies in the background; you can work meanwhile.
2. **Clips:** move the mouse over a clip to scrub it, click to open it. Press `S` to star a moment, or `I` then `O` for a range.
3. **Film** (`T` switches): put your selections in order, trim them (`Enter`), add map cards (`M`), title cards (`H`) and music.
4. **🎬 Export film** (`E`).

Press `?` at any time for all keyboard shortcuts.

## Notes

- Do not open the same project in two tripcut windows at once: the second one is refused.
- `NOTES.md` holds the development notes: what was decided and why, and how the code is organised.
