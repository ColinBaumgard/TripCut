#!/usr/bin/env python3
"""
tripcut: browse trip footage from all cameras as one timeline sorted by
recording time, fix wrong camera clocks, and skim clips with previews and
proxies generated in the background.

    python tripcut.py                               # start page: open or create a project
    python tripcut.py --project E:\\trip_project    # open (or create) this project
    python tripcut.py --project E:\\trip_project E:\\media\\fuji E:\\media\\gopro
                                                    # ...and add these footage folders

Needs ffmpeg + ffprobe on PATH. No other dependencies.
Your footage is only read, never modified. Everything the tool creates
(library cache, settings, thumbnails, previews, proxies) lives in the project
folder. Each footage folder has a short name inside the project and clips are
stored as "<name>/<path inside the folder>", so a folder can be re-pointed
when the drive comes back under another letter.
"""
import argparse, array, bisect, hashlib, json, math, os, re, shutil, string, subprocess, sys, threading, time, webbrowser
import urllib.error, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".mxf", ".3gp"}
SKIP_DIRS = {"proxy", "proxies", "__macosx"}
DAY_STARTS_AT = 4  # hour; a shot at 01:30 still belongs to the previous evening
APP_DIR = os.path.join(os.path.expanduser("~"), ".tripcut")  # remembers recent projects

STRIP_W, STRIP_H, STRIP_COLS = 192, 108, 10  # one preview frame per second, 10 per row
STRIP_MAX = 6000                             # frames; very long clips get a lower rate
STRIP_VERSION = 2                            # bump to regenerate every strip (2: last frame fixed)
PROXY_HEIGHTS = (540, 720, 1080)             # short side of the proxy
PROXY_KBPS = {540: 2500, 720: 4000, 1080: 8000}
LOW_PRIORITY = 0x00004000 if os.name == "nt" else 0  # BELOW_NORMAL: keep the PC usable
EXPORT_JOBS = 2  # segments rendered at a time: 2 is ~1.5x faster than 1 here, 3 hardly more
HW_DECODE = ["-hwaccel", "d3d11va"] if os.name == "nt" else []  # the graphics chip decodes 4K H.264 (see hw_decode)

# Map images for map cards: downloaded once when a card needs them, then kept in the project.
TILE_LAYERS = {"osm": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",         # the map
               "sea": "https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png"}  # buoys, lights, harbours
TILE_AGENT = "tripcut/1.0 (personal trip video editor)"
TILE_SEM = threading.Semaphore(2)  # the tile servers ask for at most 2 downloads at a time
GPS_KEEP_S, GPS_KEEP_M = 60, 150   # imported track: one point per minute or per 150 m
MAP_ANIMS, MAP_ZOOMS = ("clips", "last", "travel", "static"), ("zoomin", "region", "view", "frame", "trip", "area")

# Versions: copies of your work (selections, order, cards, music list, seen / junk, date corrections, style)
# in the project's versions folder, one file each: named ones you save, and automatic ones.
AUTO_VERSION_S = 15 * 60       # at most one automatic version per this time, and only after a change
AUTO_KEEP_S = 2 * 86400        # automatic versions older than this: only the last one of each day is kept
VERSION_PROJ = ("trip_start", "trip_end", "tz", "offsets", "overrides", "steps")
VERSION_NOT = ("proxy_height", "encoder")  # settings of this computer, not of the film
SEL_DEFAULTS = dict(marks=list, seen=dict, junk=dict, order=list, cards=list, music=list)

# Export: the film is rendered in segments (the body of each selection or card, and each
# overlapping transition), cached by a key of everything that shapes them, then joined.
# Bump EXPORT_VERSION to re-render every segment.
EXPORT_VERSION = 2
OVERLAY_VERSION = 2  # bump when the look of text over the picture (drawBox in the page) changes
GRADE_VERSION = 1    # bump when the colour maths of the page (gradeFn) changes
EXPORT_RES = {1080: (1920, 1080), 2160: (3840, 2160)}
EXPORT_FPS = (24, 25, 30)
EXPORT_Q = {"high": (18, 20, 21), "medium": (21, 23, 24), "small": (24, 26, 27)}  # x264 crf, x265 crf, Quick Sync quality
TOP_GAP = 0.2  # s: a shorter gap between two clips on top is closed (page: topPlan)
EXPORT_DEFAULTS = dict(exp_res=1080, exp_fps=24, exp_codec="h264", exp_quality="high", exp_encoder="cpu", exp_vertical="blur")

# Transitions: into each piece of the film from the one before ('' on a piece = the film's default).
# fade, wipe and slide overlap the two pieces (the film gets shorter); black fades out, then in.
TR_TYPES = ("cut", "fade", "black", "wipe", "slide")
TR_XFADE = {"fade": "fade", "wipe": "wipeleft", "slide": "slideleft"}  # ffmpeg xfade names
TEXT_POS = ("bottom", "center", "top")
FONTS = ("system", "Segoe UI", "Bahnschrift", "Calibri", "Trebuchet MS", "Georgia", "Palatino Linotype", "Cambria")
# One style for every text in the film (date captions, text over clips, title cards, map card labels),
# and the film's transitions and fades.
FILM_DEFAULTS = dict(st_font="system", st_size=1.0, st_color="#ffffff", st_sub="#dfe6f0", st_box="#0a1423", st_boxa=0.72,
                     tr_type="cut", tr_dur=0.5, fade_in=1.0, fade_out=1.5, snd_fade=0.25,
                     # sound: each selection's camera sound is Feature (full, the music ducks under it),
                     # Background (snd_bg) or Mute; snd_def for selections you did not set. Music: volume,
                     # ducked to mus_duck under Feature selections over mus_ramp s; mus_fade: fades where a
                     # song starts or stops partway, and the crossfade between songs. mus_norm: the film's
                     # sound is normalised to LOUDNESS at export.
                     snd_def="bg", snd_bg=0.35, mus_vol=0.8, mus_duck=0.25, mus_ramp=0.6, mus_fade=1.5, mus_norm=True)
FILM_DEFAULTS.update(gr_look="none", gr_str=70, gr_on=False, gr_cams={})  # grading: film look and its strength (%),
# camera match on / off, and per camera {v: [brightness, warmth, contrast, saturation], k: strength %, n, days, ref}
GR_LOOKS = ("none", "natural", "warm", "sea", "pastel")
LUT_N = 33  # points per side of the colour tables that the page makes for the export
# HDR clips (recent iPhones) are converted to normal colour (Rec.709) for previews, proxies and the export:
# about as bright as the recorded signal (what HLG shows on a normal screen), the highlights rolled off.
REC709 = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
HDR_TRC = ("arib-std-b67", "smpte2084")
HDR_VF = ("zscale=t=linear:npl=300,format=gbrpf32le,zscale=p=bt709,tonemap=mobius:param=0.3:desat=0,"
          "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
SND_LEVELS = ("feature", "bg", "mute")
MUSIC_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
MUSIC_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
               ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg"}
LOUDNESS = "I=-14:TP=-1.5:LRA=11"  # integrated loudness of streaming sites (YouTube, Vimeo), true peak, range


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def patiently(fn, wait=5.0):
    """Windows refuses to write or replace a file while another program (antivirus, OneDrive, indexing)
    has it open, mostly for some milliseconds: try again for a few seconds before giving up."""
    end, nap = time.monotonic() + wait, 0.01
    while True:
        try:
            return fn()
        except PermissionError:
            if time.monotonic() > end:
                raise
        time.sleep(nap)
        nap = min(0.25, nap * 2)


def save_json(path, obj, sync=False):
    def write():
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1)
            if sync:  # really on the disk before it replaces the old one (power cuts)
                f.flush()
                os.fsync(f.fileno())
    patiently(write)
    patiently(lambda: os.replace(path + ".tmp", path))


def clip_id(key):
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def is_project(path):
    d = load_json(os.path.join(path, "project.json"), None)
    return isinstance(d, dict) and ("folders" in d or "trip_start" in d)


def recent_projects():
    return load_json(os.path.join(APP_DIR, "recent.json"), [])


def remember_project(path):
    os.makedirs(APP_DIR, exist_ok=True)
    rest = [p for p in recent_projects() if os.path.normcase(p) != os.path.normcase(path)]
    save_json(os.path.join(APP_DIR, "recent.json"), ([path] + rest)[:10])


# --------------------------------------------------------------------------- #
# Reading metadata
# --------------------------------------------------------------------------- #
def parse_iso(s):
    s = s.strip().replace("Z", "+00:00")
    s = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def sequence_info(name):
    """(chain id, chapter, file number). GoPro splits long takes into chapters."""
    stem = os.path.splitext(name)[0]
    m = re.match(r"^(?:GOPR(\d{4})|GP(\d\d)(\d{4})|G[HXL](\d\d)(\d{4}))", stem, re.I)
    if m:
        if m.group(1):
            return "GoPro:" + m.group(1), 0, int(m.group(1))
        if m.group(2):
            return "GoPro:" + m.group(3), int(m.group(2)), int(m.group(3))
        return "GoPro:" + m.group(5), int(m.group(4)), int(m.group(5))
    m = re.search(r"(\d{3,6})", stem)
    return None, 0, int(m.group(1)) if m else None


def device_name(tags, streams, name):
    if "com.apple.quicktime.make" in tags or "com.apple.quicktime.model" in tags:
        return tags.get("com.apple.quicktime.model") or "iPhone"
    m = re.search(r"FUJIFILM DIGITAL CAMERA\s*(.*)", tags.get("comment", ""), re.I)
    if m:
        return ("Fujifilm " + m.group(1).strip()).strip()
    for s in streams:
        t = s.get("tags", {})
        if "gopro" in (t.get("handler_name", "") + t.get("encoder", "")).lower():
            return "GoPro"
    up = name.upper()
    for prefix, dev in (("DSCF", "Fujifilm"), ("IMG_", "iPhone"), ("GOPR", "GoPro"),
                        ("GP", "GoPro"), ("GX", "GoPro"), ("GH", "GoPro")):
        if up.startswith(prefix):
            return dev
    return "Unknown camera"


def read_info(path, size, mtime):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", path], capture_output=True)
    if r.returncode:
        raise RuntimeError("ffprobe failed")
    d = json.loads(r.stdout)
    streams = d.get("streams", [])
    v = next((s for s in streams if s["codec_type"] == "video" and s.get("width")), None)
    if not v:
        raise RuntimeError("no video stream")
    fmt = d["format"]
    tags = {k.lower(): val for k, val in fmt.get("tags", {}).items()}
    w, h = int(v["width"]), int(v["height"])
    rot = int(v.get("tags", {}).get("rotate", 0) or 0)
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if abs(rot) % 180 == 90:
        w, h = h, w
    try:
        a, b = v.get("r_frame_rate", "0/1").split("/")
        fps = round(float(a) / float(b), 3) if float(b) else 0
    except ValueError:
        fps = 0
    dur = float(fmt.get("duration") or v.get("duration") or 0)

    raw, src = None, "file date"
    for key, label in (("com.apple.quicktime.creationdate", "phone capture date"),
                       ("creation_time", "recording date")):
        if tags.get(key):
            try:
                ts = parse_iso(tags[key])
                if ts > 946684800:  # ignore 1904/1970 placeholders
                    raw, src = ts, label
                    break
            except ValueError:
                pass
    if raw is None:
        raw = mtime

    gps = None
    loc = tags.get("com.apple.quicktime.location.iso6709") or tags.get("location")
    if loc:
        m = re.match(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", loc)
        if m:
            gps = [float(m.group(1)), float(m.group(2))]

    name = os.path.basename(path)
    chain, chapter, num = sequence_info(name)
    return dict(size=size, mtime=mtime, dur=dur, w=w, h=h, fps=fps, rot=rot,
                raw=raw, src=src, gps=gps, device=device_name(tags, streams, name),
                chain=chain, chapter=chapter, num=num,
                codec=v.get("codec_name"), trc=v.get("color_transfer") or "", prim=v.get("color_primaries") or "",
                has_audio=any(s["codec_type"] == "audio" for s in streams))


def is_hdr(c):
    return c.get("trc") in HDR_TRC


def normal_colour(c):
    """ffmpeg filters that bring a clip to the film's colours (Rec.709, SDR); "" when it is already there
    (another matrix or range, like the Fuji's, is converted by ffmpeg itself)."""
    if is_hdr(c):
        return HDR_VF
    if c.get("prim") == "smpte432":  # P3 (phones): the browser converts it in the preview
        return "zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p"
    return ""


# --------------------------------------------------------------------------- #
# Project: footage folders, library cache, your settings, generated files
# --------------------------------------------------------------------------- #
def lock_project(pdir):
    """Two tripcuts on one project would overwrite each other's saves, so the project is
    locked while open. The OS drops the lock when the process ends, even after a crash."""
    f = open(os.path.join(pdir, "tripcut.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise ValueError("This project is already open in another tripcut (another terminal or port). "
                         "Use that one, or close it first.")
    return f


class Project:
    def __init__(self, pdir):
        self.pdir = os.path.abspath(pdir)
        os.makedirs(self.pdir, exist_ok=True)
        self.lockfile = lock_project(self.pdir)
        for d in ("thumbs", "strips", "waves", "proxies", "stab", "tmp", "tiles", "exports", "music", "versions",
                  os.path.join("export_cache", "frames"), os.path.join("export_cache", "captions"),
                  os.path.join("export_cache", "luts")):
            os.makedirs(self.path(d), exist_ok=True)
        self.lock = threading.RLock()
        self.lib = load_json(self.path("library.json"), {})
        if self.lib.get("version") != 2:
            self.lib = {"version": 2, "clips": {}}
        proj = load_json(self.path("project.json"), {})
        if proj.get("version") != 2:  # milestone-1 project: keep only the trip settings
            proj = {k: proj[k] for k in ("trip_start", "trip_end", "tz") if k in proj}
        self.proj = proj
        for k, v in dict(version=2, folders=[], settings={}, trip_start="", trip_end="", tz=0,
                         offsets={}, overrides={}, steps={}).items():
            self.proj.setdefault(k, v)
        self.proj["settings"].setdefault("proxy_height", 720)
        self.proj["settings"].setdefault("encoder", "auto")
        self.proj["settings"].setdefault("star_before", 3.0)  # a star keeps this much before...
        self.proj["settings"].setdefault("star_after", 5.0)   # ...and after the starred moment
        # map_from / map_to: the trip's days of the GPS track ('' = automatic); map_off: days left out
        for k, v in dict(map_anim="travel", map_zoom="zoomin", map_view=None, map_dur=4.0, map_from="", map_to="", map_off=[]).items():
            self.proj["settings"].setdefault(k, v)            # map cards: defaults for new and "default" cards
        # map_new: how new map cards move (written on the card); map_anim: for older cards without their own
        self.proj["settings"].setdefault("map_new", "static" if self.proj["settings"]["map_anim"] == "static" else "clips")
        for k, v in {**EXPORT_DEFAULTS, **FILM_DEFAULTS}.items():
            self.proj["settings"].setdefault(k, v)
        # Your selections: marks (stars and ranges, in seconds of the original clip) and the
        # seen / junk state of clips. Clips are referred to by their key (folder name/path).
        self.notice = None  # something to tell the user when the page opens
        self.ver_cache = {}
        try:
            self.sel = self.read_selections()
        except ValueError:
            self.lockfile.close()
            raise
        # order: mark and map card ids in film order (pass 2); items not listed slot in by date
        # cards: map cards (a map of where you were, between selections)
        # music: songs from the project's music folder, each starting at a piece of the film (see tidy_music)
        for k, v in dict(version=1, marks=[], seen={}, junk={}, order=[], cards=[], music=[]).items():
            self.sel.setdefault(k, v)
        self.music_info = {}  # music file name -> (size, mtime, duration)
        gps = load_json(self.path("gps.json"), None)  # the imported GPS track (points served as is)
        self.gps_meta = {k: v for k, v in gps.items() if k != "points"} if isinstance(gps, dict) else None
        self.gps_job = dict(running=False, progress=0.0, error=None)
        self.export_job = dict(running=False)  # see Exporter
        self.export_allowed = set()            # asset names the page may upload for the planned export
        self.assets = load_json(self.path("assets.json"), {})  # id -> {strip: meta, proxy: meta}
        self.version = 0  # bumped whenever the page should reload the library
        self.scan = dict(running=False, done=0, total=0, errors=0, pending=False)
        self.thumb_locks = {}
        self.stab_mem, self.stab_bad = {}, {}  # camera movement: clip id -> measured parts; (id, in, out) -> error
        self.reindex()
        self.save("project.json", self.proj)
        self.ver_error, self.last_auto = None, 0.0
        self.auto_version()  # how it was when you opened it

    def read_selections(self):
        """Your selections. A damaged file is never replaced by an empty list: the newest version is used."""
        fn = self.path("selections.json")
        if not os.path.exists(fn):
            return {}
        try:
            with open(fn, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except OSError as e:
            raise ValueError(f"Can't read your selections ({fn}): {e.strerror or e}. Nothing was changed. Try again.")
        except ValueError:
            pass
        for v in list_versions(self):
            try:
                sel = read_version(self.path("versions", v["file"]))["sel"]
            except (OSError, ValueError):
                continue
            keep = fn + time.strftime(".damaged-%Y-%m-%d_%H-%M-%S")
            shutil.copy2(fn, keep)
            self.notice = f"selections.json was damaged. tripcut went back to the version of {v['saved']}. " \
                          f"The damaged file is kept as {os.path.basename(keep)}."
            return sel
        raise ValueError(f"Your selections file is damaged and there is no version to go back to: {fn}. Nothing was changed.")

    def auto_version(self):
        """Called after each change: an automatic version now and then. Never stops your work."""
        if time.time() - self.last_auto < AUTO_VERSION_S:
            return
        try:
            if self.sel["marks"] or self.sel["cards"] or self.sel["junk"] or self.sel["seen"]:
                save_version(self, auto=True)
                thin_versions(self)
            self.last_auto, self.ver_error = time.time(), None
        except (OSError, ValueError) as e:
            self.ver_error = str(e)

    def path(self, *a):
        return os.path.join(self.pdir, *a)

    def save(self, name, obj):
        save_json(self.path(name), obj, sync=name in ("selections.json", "project.json"))

    def folder(self, name):
        return next((f for f in self.proj["folders"] if f["name"] == name), None)

    def abs(self, key):
        name, rel = key.split("/", 1)
        f = self.folder(name)
        return os.path.join(f["path"], *rel.split("/")) if f else None

    def reindex(self):
        """Group files into logical clips (GoPro chapters become one clip)."""
        groups = {}
        for key, c in self.lib["clips"].items():
            g = (c["device"], c["chain"]) if c.get("chain") else key
            groups.setdefault(g, []).append((key, c))
        self.groups = []
        for parts in groups.values():
            parts.sort(key=lambda kc: (kc[1].get("chapter", 0), kc[0]))
            key, c = parts[0]
            sig = hashlib.sha1("|".join(f"{k}:{x['size']}:{x['mtime']}" for k, x in parts)
                               .encode()).hexdigest()[:12]
            self.groups.append(dict(id=clip_id(key), key=key, name=key.rsplit("/", 1)[-1], c=c,
                                    parts=[k for k, _ in parts], sig=sig,
                                    dur=sum(x["dur"] for _, x in parts),
                                    has_audio=c.get("has_audio", True)))
        self.groups.sort(key=lambda g: g["c"]["raw"])
        self.by_id = {g["id"]: g for g in self.groups}
        self.by_key = {g["key"]: g for g in self.groups}

    def asset(self, g, kind):
        """'ok', 'failed' or 'todo' for one generated file (strip or proxy) of a clip.
        A file is only valid for the exact source files it was made from (sig)."""
        m = self.assets.get(g["id"], {}).get(kind)
        if not m or m.get("sig") != g["sig"]:
            return "todo"
        if m.get("error"):
            return "failed"
        if kind == "proxy" and m.get("h") != self.proj["settings"]["proxy_height"]:
            return "todo"
        if kind == "strip" and m.get("v", 1) != STRIP_VERSION:
            return "todo"
        return "ok"

    def stale(self, g, kind):
        """An HDR clip's preview or proxy from before tripcut converted HDR: usable, but made again when there is time."""
        return is_hdr(g["c"]) and self.asset(g, kind) == "ok" and not self.assets[g["id"]][kind].get("sdr")


def scan(p, jobs=8):
    """Read metadata of new/changed files. Runs in a background thread."""
    with p.lock:
        if p.scan["running"]:
            p.scan["pending"] = True
            return
        p.scan.update(running=True, done=0, total=0, errors=0, pending=False)
    try:
        while True:
            _scan_once(p, jobs)
            with p.lock:  # in one step, or a scan asked for right now would be lost
                if not p.scan["pending"]:
                    p.scan["running"] = False
                    p.version += 1
                    return
                p.scan["pending"] = False
    except BaseException:
        with p.lock:
            p.scan["running"] = False
            p.version += 1
        raise


def _scan_once(p, jobs):
    with p.lock:
        folders = [dict(f) for f in p.proj["folders"]]
        old = dict(p.lib["clips"])
    files, offline = {}, set()
    for f in folders:
        if not os.path.isdir(f["path"]):
            offline.add(f["name"])  # drive unplugged: keep what we know about it
            continue
        for r, dirs, fs in os.walk(f["path"]):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_DIRS
                       and os.path.abspath(os.path.join(r, d)) != p.pdir]
            for fn in fs:
                if fn.startswith(".") or os.path.splitext(fn)[1].lower() not in VIDEO_EXT:
                    continue
                full = os.path.join(r, fn)
                try:
                    s = os.stat(full)
                except OSError:
                    continue
                key = f["name"] + "/" + os.path.relpath(full, f["path"]).replace(os.sep, "/")
                files[key] = (full, s.st_size, s.st_mtime)
    todo = [k for k, (_, sz, mt) in files.items()
            if k not in old or old[k]["size"] != sz or old[k]["mtime"] != mt or "trc" not in old[k]]
    tset = set(todo)
    clips = {k: old[k] for k in files if k not in tset}
    clips.update({k: c for k, c in old.items() if k.split("/", 1)[0] in offline})
    with p.lock:
        p.scan.update(total=len(todo), done=0)
    print(f"Found {len(files)} video files, reading {len(todo)} new/changed"
          + (f", folder(s) not found: {', '.join(sorted(offline))}" if offline else ""), flush=True)

    def work(k):
        try:
            return k, read_info(*files[k])
        except Exception as e:  # unreadable file: report and move on
            return k, str(e)

    with ThreadPoolExecutor(jobs) as ex:
        for k, info in ex.map(work, todo):
            with p.lock:
                p.scan["done"] += 1
                if isinstance(info, dict):
                    clips[k] = info
                else:
                    p.scan["errors"] += 1
                    print(f"  skipped {k}: {info}", flush=True)
    with p.lock:
        p.lib["clips"] = clips
        p.save("library.json", p.lib)
        p.reindex()


# --------------------------------------------------------------------------- #
# Building the timeline view (sorting, date checks)
# --------------------------------------------------------------------------- #
def lis_outliers(ts):
    """Indices that break a non-decreasing order by more than 1 hour."""
    tails, tail_idx, prev = [], [], [-1] * len(ts)
    for i, t in enumerate(ts):
        k = bisect.bisect_right(tails, t)
        if k == len(tails):
            tails.append(t); tail_idx.append(i)
        else:
            tails[k] = t; tail_idx[k] = i
        prev[i] = tail_idx[k - 1] if k else -1
    keep, i = set(), (tail_idx[-1] if tail_idx else -1)
    while i >= 0:
        keep.add(i); i = prev[i]
    kept = sorted(keep)
    out = []
    for i in range(len(ts)):
        if i in keep:
            continue
        p = bisect.bisect_left(kept, i) - 1
        n = bisect.bisect_left(kept, i)
        if (p >= 0 and ts[i] < ts[kept[p]] - 3600) or (n < len(kept) and ts[i] > ts[kept[n]] + 3600):
            out.append(i)
    return out


# --------------------------------------------------------------------------- #
# Versions: copies of your work, to go back to or to keep somewhere else
# --------------------------------------------------------------------------- #
def version_content(p):
    P = p.proj
    return dict(sel=p.sel, proj={**{k: P[k] for k in VERSION_PROJ},
                                 "settings": {k: v for k, v in P["settings"].items() if k not in VERSION_NOT}})


def version_sig(c):
    return hashlib.sha1(json.dumps([c["sel"], c["proj"]], sort_keys=True).encode()).hexdigest()[:16]


def read_version(fn):
    """A version file, checked: it may come from anywhere."""
    with open(fn, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or d.get("tripcut") != "version" or not isinstance(d.get("sel"), dict) \
            or not isinstance(d.get("proj"), dict):
        raise ValueError("That file is not a tripcut version.")
    sel = d["sel"]
    for k, t in SEL_DEFAULTS.items():
        if not isinstance(sel.setdefault(k, t()), t):
            raise ValueError("That version file is damaged.")
    ok = lambda x: isinstance(x, dict) and re.fullmatch(r"[\w\-]{1,64}", str(x.get("id", "")))
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    if not all(ok(m) and isinstance(m.get("clip"), str) and num(m.get("in")) and num(m.get("out")) for m in sel["marks"]) \
            or not all(ok(c) and num(c.get("t")) for c in sel["cards"]) or not all(ok(m) for m in sel["music"]) \
            or not all(isinstance(i, str) for i in sel["order"]):
        raise ValueError("That version file is damaged.")
    for k, t in dict(trip_start=str, trip_end=str, tz=(int, float), offsets=dict, overrides=dict, steps=dict, settings=dict).items():
        if k in d["proj"] and not isinstance(d["proj"][k], t):
            raise ValueError("That version file is damaged.")
    return d


def list_versions(p):
    """Newest first. Files that cannot be read are listed as damaged."""
    out, seen = [], set()
    for e in os.scandir(p.path("versions")):
        if not e.name.endswith(".json"):
            continue
        st = e.stat()
        key = (e.name, st.st_size, st.st_mtime)
        seen.add(key)
        if key not in p.ver_cache:
            try:
                d = read_version(e.path)
                s = d["sel"]
                p.ver_cache[key] = dict(file=e.name, saved=str(d.get("saved", "")), t=float(d.get("t") or st.st_mtime),
                                        name=str(d.get("name", "")), auto=bool(d.get("auto")), sig=version_sig(d), size=st.st_size,
                                        marks=len(s["marks"]), cards=len(s["cards"]), music=len(s["music"]))
            except (OSError, ValueError, TypeError):
                p.ver_cache[key] = dict(file=e.name, saved="", t=st.st_mtime, name="", auto=False, sig="", size=st.st_size, bad=True)
        out.append(p.ver_cache[key])
    p.ver_cache = {k: v for k, v in p.ver_cache.items() if k in seen}
    return sorted(out, key=lambda v: (v["t"], v["file"]), reverse=True)


def save_version(p, name="", auto=False):
    """Returns the version's file name. An automatic one is skipped if a version with this content exists."""
    c = version_content(p)
    sig = version_sig(c)
    if auto:
        old = next((v for v in list_versions(p) if v["sig"] == sig), None)
        if old:
            return old["file"]
    name, now = str(name).strip()[:80], time.time()
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now))
    label = re.sub(r"[^\w\- ]+", "_", name).strip()[:60] or ("auto" if auto else "")
    base = fn = (stamp + " " + label).strip()
    i = 2
    while os.path.exists(p.path("versions", fn + ".json")):
        fn, i = f"{base} {i}", i + 1
    save_json(p.path("versions", fn + ".json"), dict(
        tripcut="version", version=1, saved=time.strftime("%Y-%m-%d %H:%M", time.localtime(now)), t=now, name=name, auto=auto,
        project=os.path.basename(p.pdir), **c), sync=True)
    return fn + ".json"


def thin_versions(p):
    days = set()
    for v in list_versions(p):  # newest first: the first one of a day is its last one
        if not v["auto"] or v.get("bad") or time.time() - v["t"] < AUTO_KEEP_S:
            continue
        day = time.strftime("%Y-%m-%d", time.localtime(v["t"]))
        if day in days:
            os.remove(p.path("versions", v["file"]))
        days.add(day)


def version_path(p, name):
    fn = p.path("versions", str(name))
    if os.path.basename(str(name)) != name or not str(name).endswith(".json") or not os.path.isfile(fn):
        raise ValueError("That version no longer exists.")
    return fn


def handle_versions(p, b):
    """Caller holds the lock."""
    act = b["action"]
    if act == "save":
        return {"ok": True, "file": save_version(p, b.get("name", ""))}
    if act == "delete":
        os.remove(version_path(p, b["file"]))
        return {"ok": True}
    if act not in ("restore", "import"):
        raise ValueError("unknown action")
    try:  # a version of this project, or a file from anywhere
        d = read_version(version_path(p, b["file"]) if act == "restore" else os.path.abspath(str(b["path"])))
    except OSError as e:
        raise ValueError(f"Can't read that file: {e.strerror or e}")
    except json.JSONDecodeError:
        raise ValueError("That file is damaged or not a tripcut version.")
    back = save_version(p, "before going back", auto=True)  # first: what you have now
    sel, P = d["sel"], p.proj
    sel.setdefault("version", 1)
    for k in VERSION_PROJ:
        if k in d["proj"]:
            P[k] = d["proj"][k]
    for k, v in d["proj"].get("settings", {}).items():
        o = P["settings"].get(k)
        if k not in VERSION_NOT and o is not None and (type(v) is type(o) or type(v) in (int, float) and type(o) in (int, float)):
            P["settings"][k] = v
    p.sel = sel
    p.save("selections.json", p.sel)
    p.save("project.json", P)
    p.version += 1
    return {"ok": True, "back": back, "marks": len(sel["marks"]), "cards": len(sel["cards"]),
            "lost": sum(m["clip"] not in p.by_key for m in sel["marks"])}


def mark_view(m):
    # caption: the date and time over the picture in the film. None = automatic (on for the first
    # selection of each day in the film), True / False = set by you. ctext: an optional line under it.
    return {"id": m["id"], "kind": m["kind"], "t": m["t"], "in": m["in"], "out": m["out"],
            "name": m.get("name", ""), "rating": m.get("rating", 0),
            "caption": m.get("caption"), "ctext": m.get("ctext", ""), "tx": m.get("tx"), "tr": m.get("tr"),
            "snd": m.get("snd"), "vol": m.get("vol", 1.0), "spd": m.get("spd", 1.0), "over": m.get("over"), "gr": m.get("gr"), "stab": m.get("stab")}


def tidy_over(v):
    """A selection shown on top of another one (its picture over the other's, whose sound goes on):
    host = that selection's id, at = the moment it starts (s of the host's clip, so it stays on the same
    words when the host is trimmed), fade = crossfade in and out (s, 0 = cuts), after = id of another
    clip on top of the same host: it starts right when that one ends (at: where it goes if that one is gone)."""
    if not v:
        return None
    at, fade = float(v.get("at") or 0), float(v.get("fade") or 0)
    if not (math.isfinite(at) and at >= 0 and 0 <= fade <= 5):
        raise ValueError("bad position or crossfade of a clip on top")
    after = str(v["after"])[:40] if v.get("after") else None
    return {"host": str(v["host"])[:40], "at": round(at, 3), "fade": round(fade, 3), "after": after}


def grade_nums(v):
    v = [int(round(float(x))) for x in v]
    if len(v) != 4 or not all(-100 <= x <= 100 for x in v):
        raise ValueError("Brightness, warmth, contrast and saturation go from -100 to 100.")
    return v


def tidy_gr(v):
    """A selection's own colours: [brightness, warmth, contrast, saturation], each -100 to 100; None = untouched."""
    v = grade_nums(v) if v else None
    return v if v and any(v) else None


def tidy_grade(v):
    """Everything that shapes a piece's colours in the film, as the page works it out (gradeOf): m = camera match,
    a = the selection's own adjustments, l = film look, k = its strength in %. None = as recorded."""
    if not v:
        return None
    look, k = v.get("l") or "none", int(v.get("k") or 0)
    if look not in GR_LOOKS or not 0 <= k <= 100:
        raise ValueError("unknown film look")
    if not k or look == "none":
        look, k = "none", 0
    g = dict(m=tidy_gr(v.get("m")), a=tidy_gr(v.get("a")), l=look, k=k)
    return g if g["m"] or g["a"] or k else None


def tidy_stab(v):
    """Stabilization of a selection, 1-100; None = off."""
    v = int(v or 0)
    if not 0 <= v <= 100:
        raise ValueError("Stabilization goes from 0 to 100.")
    return v or None


def tidy_spd(v):
    """A selection's speed in the film: 1 = as recorded, 0.5 = half speed (twice as long), 2 = twice as fast."""
    v = float(v if v is not None else 1.0)
    if not 0.1 <= v <= 8:
        raise ValueError("The speed goes from 0.1 to 8 times.")
    return round(v, 3)


def atempo(spd):
    """ffmpeg filters that change the speed of a sound but not its pitch (one atempo does 0.5 to 2 well)."""
    out = []
    while spd < 0.5 or spd > 2:
        k = 0.5 if spd < 1 else 2.0
        out.append(f"atempo={k},")
        spd /= k
    return "".join(out) + (f"atempo={spd:.6f}," if abs(spd - 1) > 1e-6 else "")


def tidy_snd(f):
    """A selection's camera sound: level (None = the film's default, or one of SND_LEVELS) and fine volume 0-2."""
    s = f.get("snd") or None
    if s is not None and s not in SND_LEVELS:
        raise ValueError("unknown sound level")
    v = float(f.get("vol", 1.0) if f.get("vol") is not None else 1.0)
    if not 0 <= v <= 2:
        raise ValueError("The volume goes from 0 to 200%.")
    return s, round(v, 3)


def tidy_tr(v):
    """A piece's transition in from the piece before: None = the film's default, else {type, dur}."""
    if not v:
        return None
    t, d = v.get("type"), float(v.get("dur") or 0)
    if t not in TR_TYPES:
        raise ValueError("unknown transition")
    if not 0 <= d <= 5:
        raise ValueError("A transition lasts up to 5 seconds.")
    return {"type": t, "dur": round(d, 3)}


def tidy_tx(v):
    """Text over a selection: two lines, where, and when (s from the selection's start; to = 0: to its end)."""
    if not v or not str(v.get("text", "")).strip():
        return None
    pos = v.get("pos") or "bottom"
    if pos not in TEXT_POS:
        raise ValueError("unknown text position")
    a, b = max(0.0, float(v.get("from") or 0)), max(0.0, float(v.get("to") or 0))
    if b and b <= a:
        raise ValueError("The text must end after it starts.")
    return {"text": str(v["text"])[:200].strip(), "sub": str(v.get("sub", "") or "")[:200].strip(),
            "pos": pos, "from": round(a, 3), "to": round(b, 3)}


def is_after(c, s):
    """Was clip c recorded at or after clip s (same camera)? File numbers decide, as the clock may have jumped
    (9999 is followed by 0001); without them, or when they are equal, the camera's own dates do. Page: isAfter."""
    a, b = c.get("num"), s.get("num")
    if a is not None and b is not None and a != b:
        return a > b if abs(a - b) < 5000 or max(a, b) > 9999 else a < b
    return c["raw"] >= s["raw"]


def clock_offset(P, dev, c):
    """What to add to a clip's own date: the camera's offset, plus every clock change up to this clip."""
    return P["offsets"].get(dev, 0) + sum(s["add"] for s in P["steps"].get(dev, []) if is_after(c, s))


def build_view(p):
    P, tz = p.proj, float(p.proj["tz"])
    marks = {}
    for m in p.sel["marks"]:
        marks.setdefault(m["clip"], []).append(mark_view(m))
    items = []
    for g in p.groups:
        key, c = g["key"], g["c"]
        dev = c["device"]
        cam = c["raw"] + clock_offset(P, dev, c)
        if key in P["overrides"]:
            t, src, weak = P["overrides"][key], "set by you", False
        else:
            t, src = cam, c["src"]
            weak = c["src"] == "file date"
        lt = t + tz * 3600
        local = datetime.fromtimestamp(lt, timezone.utc)
        s = p.assets[g["id"]]["strip"] if p.asset(g, "strip") == "ok" else None
        items.append(dict(
            id=g["id"], name=g["name"], rel=key, dev=dev, t=t, cam=cam, raw=c["raw"],
            dur=g["dur"], w=c["w"], h=c["h"], fps=c["fps"], src=src,
            parts=len(g["parts"]), gps=c.get("gps"), num=c.get("num"), flags=[],
            day=datetime.fromtimestamp(lt - DAY_STARTS_AT * 3600, timezone.utc).strftime("%Y-%m-%d"),
            time=local.strftime("%H:%M"), local=local.strftime("%Y-%m-%d %H:%M"), weak=weak,
            strip=dict(n=s["n"], cols=s["cols"], rows=s["rows"], interval=s["interval"],
                       v=g["sig"][:8] + str(s.get("v", 1)) + ("s" if s.get("sdr") else "")) if s else None,
            wave=bool(s and s.get("wave")), proxy=p.asset(g, "proxy") == "ok", hdr=p.stale(g, "proxy"), hdrs=p.stale(g, "strip"), hlg=is_hdr(c), p3=c.get("prim") == "smpte432",
            marks=sorted(marks.get(key, []), key=lambda m: m["in"]),
            seen=key in p.sel["seen"], junk=key in p.sel["junk"]))

    for it in items:
        if P["trip_start"] and it["day"] < P["trip_start"]:
            it["flags"].append("before the trip window")
        if P["trip_end"] and it["day"] > P["trip_end"]:
            it["flags"].append("after the trip window")
        if it["weak"]:
            it["flags"].append("no embedded date, using file date")
    bydev = {}
    for it in items:
        if it["num"] is not None:
            bydev.setdefault(it["dev"], []).append(it)
    for lst in bydev.values():
        lst.sort(key=lambda x: x["num"])
        if len(lst) >= 3:
            for i in lis_outliers([x["t"] for x in lst]):
                lst[i]["flags"].append("date doesn't fit its file number order")

    items.sort(key=lambda x: x["t"])
    devices = []
    for name in sorted({i["dev"] for i in items}):
        mine = [i for i in items if i["dev"] == name]
        devices.append(dict(name=name, count=len(mine), dur=sum(i["dur"] for i in mine),
                            offset=P["offsets"].get(name, 0),
                            steps=sorted((dict(clip=s["clip"], name=s["clip"].rsplit("/", 1)[-1], add=s["add"],
                                               count=sum(1 for i in mine if is_after(i, s)))
                                          for s in P["steps"].get(name, [])), key=lambda s: -s["count"]),
                            overrides=sum(1 for i in mine if i["rel"] in P["overrides"])))
    summary = dict(count=len(items), total_dur=sum(i["dur"] for i in items),
                   first=items[0]["day"] if items else "", last=items[-1]["day"] if items else "")
    proj = {k: P[k] for k in ("trip_start", "trip_end", "tz")}
    proj.update({k: P["settings"][k] for k in ("star_before", "star_after", "map_anim", "map_new", "map_zoom", "map_view",
                                                 "map_dur", "map_from", "map_to", "map_off", *FILM_DEFAULTS)})
    return dict(version=p.version, project=proj, order=p.sel["order"], cards=p.sel["cards"], music=p.sel["music"], gps=p.gps_meta,
                summary=summary, devices=devices, clips=items)


def make_thumb(p, id_):
    g = p.by_id.get(id_)
    if not g:
        return None
    out = p.path("thumbs", id_ + ".jpg")
    with p.lock:
        lk = p.thumb_locks.setdefault(id_, threading.Lock())
    with lk:
        if not os.path.exists(out):
            src = p.abs(g["key"])
            if not src or not os.path.exists(src):
                return None
            tmp = out + ".tmp.jpg"
            for ss in (min(g["c"]["dur"] * 0.3, 5.0), 0):
                r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{ss:.2f}", "-i", src,
                                    "-frames:v", "1", "-vf", "scale=360:-2" + ("," + HDR_VF if is_hdr(g["c"]) else ""), "-q:v", "4", tmp],
                                   capture_output=True, creationflags=LOW_PRIORITY)
                if r.returncode == 0 and os.path.exists(tmp):
                    break
            else:
                return None
            os.replace(tmp, out)
    with open(out, "rb") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# Background generation: preview strips + waveforms first, then proxies
# --------------------------------------------------------------------------- #
class Cancelled(Exception):
    pass


def hw_decode(c):
    """ffmpeg options to decode a clip on the graphics chip, for the export. Only for big H.264 (4K Fuji, GoPro):
    exactly the same picture there and quicker; small clips are quicker on the CPU, and HDR ones come out slightly different."""
    return HW_DECODE if c.get("codec") == "h264" and (c["w"] or 0) * (c["h"] or 0) > 4_000_000 else []


CONCAT_LOCK = threading.Lock()


def input_args(p, g):
    paths = [p.abs(k) for k in g["parts"]]
    if any(x is None or not os.path.exists(x) for x in paths):
        raise RuntimeError("footage file not found")
    if len(paths) == 1:
        return ["-i", paths[0]]
    lst = p.path("tmp", g["id"] + ".txt")  # GoPro chapters: play them back to back
    text = "".join("file '" + x.replace("\\", "/").replace("'", "'\\''") + "'\n" for x in paths)
    with CONCAT_LOCK:  # two segments of one clip may render together: never rewrite a list ffmpeg may be reading
        try:
            with open(lst, encoding="utf-8") as f:
                same = f.read() == text
        except OSError:
            same = False
        if not same:
            with open(lst, "w", encoding="utf-8") as f:
                f.write(text)
    return ["-f", "concat", "-safe", "0", "-i", lst]


# --------------------------------------------------------------------------- #
# Stabilization. The camera's movement is measured once per selection (vidstabdetect on the proxy gives a few
# hundred local movements per frame; stab_motion finds the one most of them agree on). stab_fix smooths the
# camera's path and gives, for each frame, the shift and turn that puts it on the smooth path, and one zoom that
# hides the edges. The page applies them while it plays, the export with vidstabtransform: the same numbers.
# --------------------------------------------------------------------------- #
STAB_VERSION = 1  # bump when the measuring or the smoothing changes
STAB_PAD = 2.0    # s measured before and after the selection, so its ends are smooth too


def stab_range(g, a, b):
    return max(0.0, a - STAB_PAD), min(g["dur"], b + STAB_PAD)


def stab_data(p, g, a, b):
    """The measured part of clip g that covers a selection from a to b, or None."""
    with p.lock:
        d = p.stab_mem.get(g["id"])
        if d is None:
            d = p.stab_mem[g["id"]] = load_json(p.path("stab", g["id"] + ".json"), {})
        if d.get("sig") != g["sig"] or d.get("v") != STAB_VERSION:
            return None
        lo, hi = stab_range(g, a, b)
        return next((x for x in d["parts"] if x["a"] <= lo + 0.01 and x["b"] >= hi - 0.01), None)


def stab_motion(fields, w, h):
    """The camera's movement between two frames from local ones (vx, vy, x, y): shift (in picture heights) and turn
    (radians), and whether enough of them agree. Robust: what moves by itself (people, waves, the deck against the
    sea) is outvoted, not averaged in."""
    if len(fields) < 8:
        return 0.0, 0.0, 0.0, 0
    f = fields[::max(1, len(fields) // 160)]
    med = lambda l: sorted(l)[len(l) // 2]
    tx, ty, a, s = med([q[0] for q in f]), med([q[1] for q in f]), 0.0, 0.0
    f = [(vx, vy, x - w / 2, y - h / 2) for vx, vy, x, y in f]
    for c in (12.0, 8.0, 5.0, 3.0, 2.5, 2.5):  # px: further than this from the common movement does not count
        n = sx = sy = su = sv = sr = sa = ss = 0.0
        for vx, vy, x, y in f:
            e = ((vx - tx + a * y - s * x) ** 2 + (vy - ty - a * x - s * y) ** 2) / (c * c)
            if e < 1:
                k = (1 - e) ** 2
                n += k; sx += k * x; sy += k * y; su += k * vx; sv += k * vy
                sr += k * (x * x + y * y); sa += k * (x * vy - y * vx); ss += k * (x * vx + y * vy)
        if n < 3:
            break
        mx, my, mu, mv = sx / n, sy / n, su / n, sv / n
        r = sr - n * (mx * mx + my * my)
        if r > n * 100:
            a, s = (sa - n * (mx * mv - my * mu)) / r, (ss - n * (mx * mu + my * mv)) / r
        tx, ty = mu + a * my - s * mx, mv - a * mx - s * my
    near = sum((vx - tx + a * y - s * x) ** 2 + (vy - ty - a * x - s * y) ** 2 < 6.25 for vx, vy, x, y in f)
    if near < 6:
        return 0.0, 0.0, 0.0, 0
    return tx / h, ty / h, a, int(near >= 0.3 * len(f))


def stab_measure(p, g, a, b, run, folder):
    """Measures the camera's movement for a selection from a to b, unless known. run(args) runs ffmpeg in `folder`."""
    if stab_data(p, g, a, b):
        return
    lo, hi = stab_range(g, a, b)
    c, px = g["c"], p.path("proxies", g["id"] + ".mp4")
    w, h = (max(2, round(c["w"] * 720 / c["h"] / 2) * 2), 720) if c["w"] >= c["h"] else (720, max(2, round(c["h"] * 720 / c["w"] / 2) * 2))
    src = ["-i", px] if p.asset(g, "proxy") == "ok" and os.path.exists(px) else input_args(p, g)
    name = f"stab_{g['id']}_{threading.get_ident()}"
    try:
        run(["-ss", f"{lo:.4f}", "-t", f"{hi - lo + 0.05:.4f}"] + src + ["-an", "-vf",
             f"scale={w}:{h},format=yuv420p,vidstabdetect=shakiness=8:accuracy=15:stepsize=6:fileformat=ascii:result={name}.trf,scale=32:32",
             "-fps_mode", "passthrough", "-enc_time_base", "1:90000", "-f", "framecrc", name + ".txt"])  # (exact times: its default rounds them to whole frames)
        times, tb = [], None
        with open(os.path.join(folder, name + ".txt"), encoding="utf-8") as f:
            for l in f:
                if l.startswith("#tb 0:"):
                    x, y = l[6:].split("/")
                    tb = int(x) / int(y)
                elif not l.startswith("#"):
                    times.append(round(lo + int(l.split(",")[2]) * tb, 6))
        moves = []
        with open(os.path.join(folder, name + ".trf"), encoding="utf-8") as f:
            for l in f:
                if l.startswith("Frame"):
                    q = [tuple(map(float, x.split(" ", 4)[:4])) for x in re.findall(r"\(LM ([^)]*)\)", l)]
                    moves.append([round(x, 7) for x in stab_motion(q, w, h)])
    finally:
        for e in (".trf", ".txt"):
            try:
                os.remove(os.path.join(folder, name + e))
            except OSError:
                pass
    n = min(len(times), len(moves))
    if n < 2:
        raise RuntimeError("the camera movement could not be measured")
    moves[0] = [0.0, 0.0, 0.0, 1]
    with p.lock:
        d = p.stab_mem.get(g["id"]) or {}
        if d.get("sig") != g["sig"] or d.get("v") != STAB_VERSION:
            d = dict(sig=g["sig"], v=STAB_VERSION, parts=[])
        d["parts"] = [x for x in d["parts"] if not (x["a"] >= lo and x["b"] <= hi)] + [dict(a=lo, b=hi, t=times[:n], m=moves[:n])]
        p.stab_mem[g["id"]] = d
        p.save(os.path.join("stab", g["id"] + ".json"), d)


def smooth_path(v, sig):
    """Each list of v (equal lengths) smoothed over sig frames: a straight line fitted around each frame, near ones
    counting more, so a steady pan stays as it is, also at the ends. Worked out at some frames, a curve in between."""
    n, r = len(v[0]), max(1, math.ceil(3 * sig))
    step = max(1, int(sig / 6))
    at = list(range(0, n - 1, step)) + [n - 1]
    ker = [math.exp(-0.5 * (i / sig) ** 2) for i in range(r + 1)]
    pts = []
    for c in at:
        lo, hi = max(0, c - r), min(n, c + r + 1)
        ks = [ker[abs(i - c)] for i in range(lo, hi)]
        s0, s1 = sum(ks), sum(k * (i - c) for k, i in zip(ks, range(lo, hi)))
        s2 = sum(k * (i - c) ** 2 for k, i in zip(ks, range(lo, hi)))
        det, row = s0 * s2 - s1 * s1, []
        for x in v:
            t0 = sum(map(float.__mul__, ks, x[lo:hi]))
            t1 = sum(k * (i - c) * y for k, i, y in zip(ks, range(lo, hi), x[lo:hi]))
            row.append(((s2 * t0 - s1 * t1) / det, (s0 * t1 - s1 * t0) / det) if det > 1e-9 else (t0 / s0, 0.0))
        pts.append(row)
    out = [[0.0] * n for _ in v]
    for j in range(len(at) - 1):
        a, L = at[j], at[j + 1] - at[j]
        for q in range(len(v)):
            (y0, d0), (y1, d1) = pts[j][q], pts[j + 1][q]
            for i in range(L + 1):
                u = i / L
                out[q][a + i] = ((1 + 2 * u) * (1 - u) ** 2 * y0 + u * (1 - u) ** 2 * L * d0
                                 + u * u * (3 - 2 * u) * y1 + u * u * (u - 1) * L * d1)
    return out


def stab_fix(p, g, a, b, k):
    """The correction of every frame of a selection from a to b at strength k: dict(t: the frames' times in the clip,
    d: [shift x, shift y (picture heights), turn], z: the zoom). A point o of the shown picture (from its middle)
    comes from turn(o) / z + shift in the clip's picture. None when the movement is not measured yet."""
    part = stab_data(p, g, a, b)
    if not part:
        return None
    lo, hi = stab_range(g, a, b)
    ix = [i for i, t in enumerate(part["t"]) if lo - 0.002 <= t <= hi + 0.002]
    if len(ix) < 2:
        return None
    t, X, Y, A = [part["t"][i] for i in ix], [0.0], [0.0], [0.0]
    for i in ix[1:]:  # the camera's path
        dx, dy, da, _ = part["m"][i]
        c, s = math.cos(A[-1]), math.sin(A[-1])
        X.append(X[-1] + c * dx - s * dy)
        Y.append(Y[-1] + s * dx + c * dy)
        A.append(A[-1] + da)
    fps, n = (len(t) - 1) / max(0.01, t[-1] - t[0]), len(t)
    SX, SY, SA = smooth_path([X, Y, A], max(1.0, (0.12 + 1.9 * (k / 100) ** 1.5) * fps))
    d = []
    for i in range(n):
        ex, ey, c, s = SX[i] - X[i], SY[i] - Y[i], math.cos(A[i]), math.sin(A[i])
        d.append([c * ex + s * ey, -s * ex + c * ey, SA[i] - A[i]])
    W, H = 0.5 * g["c"]["w"] / g["c"]["h"], 0.5

    def need(q):  # the zoom that hides the edges for correction q
        c, s = abs(math.cos(q[2])), abs(math.sin(q[2]))
        x, y = max(0.05, W - abs(q[0])), max(0.05, H - abs(q[1]))
        return max((W * c + H * s) / x, (W * s + H * c) / y)
    top = 1.02 + 0.2 * k / 100  # the most it may zoom; where it needs more, it corrects less, gradually
    lam = [min(1.0, (top - 1) / max(1e-9, need(q) - 1)) for q in d]
    if min(lam) < 1:
        r = max(1, round(0.4 * fps))
        low = [min(lam[max(0, i - r):i + r + 1]) for i in range(n)]
        lam = [sum(low[max(0, i - r):i + r + 1]) / len(low[max(0, i - r):i + r + 1]) for i in range(n)]
        d = [[x * f for x in q] for q, f in zip(d, lam)]
    inside = [q for x, q in zip(t, d) if a - 0.06 <= x <= b + 0.06] or d
    sure = [part["m"][i][3] for i in ix if a <= part["t"][i] <= b] or [1]
    return dict(t=t, d=d, z=max(need(q) for q in inside) * 1.002, weak=sum(sure) < 0.75 * len(sure))


def stab_trf(fix, start, h, fn):
    """Writes the corrections from second `start` of the clip on for vidstabtransform (one line per frame, for a
    picture h high). Returns where ffmpeg must start: a hair before that frame, so that rounding cannot skip it."""
    t = fix["t"]
    i = min(len(t) - 1, bisect.bisect_left(t, start - 0.001))
    zoom = (1 - 1 / fix["z"]) * 100
    with open(fn, "w", encoding="utf-8") as f:
        for j, (x, y, a) in enumerate(fix["d"][i:]):
            f.write(f"{j} {-x * h:.4f} {-y * h:.4f} {a:.7f} {zoom:.5f} 0\n")
    return max(0.0, min(start, t[i] - 0.002))


class Worker(threading.Thread):
    """One job at a time (the footage drive is the bottleneck). Order: clips the
    page asked for first, then every clip's preview strip, then every proxy."""

    def __init__(self, p):
        super().__init__(daemon=True)
        self.p = p
        self.paused = self.stopping = self.cancel = False
        self.wake = threading.Event()
        self.priority, self.proc, self.current = [], None, None
        self.rate = {"strip": None, "proxy": None}  # seconds of footage per second of work
        self.qsv_failures = 0

    def poke(self):
        self.wake.set()

    def kill(self):
        self.cancel = True
        pr = self.proc
        if pr and pr.poll() is None:
            try:
                pr.kill()
            except OSError:
                pass

    def set_paused(self, v):
        self.paused = v
        if v:
            self.kill()  # the interrupted file is redone from the start on resume
        self.poke()

    def stop(self):
        self.stopping = True
        self.kill()
        self.poke()

    def prioritize(self, id_):
        with self.p.lock:
            if id_ in self.priority:
                self.priority.remove(id_)
            self.priority.insert(0, id_)
        self.poke()

    def next_job(self):
        p = self.p
        with p.lock:
            if p.scan["running"]:
                return None
            online = {f["name"] for f in p.proj["folders"] if os.path.isdir(f["path"])}
            here = lambda g: g["key"].split("/", 1)[0] in online
            for id_ in list(self.priority):
                g = p.by_id.get(id_)
                if g and here(g):
                    for kind in ("strip", "proxy"):
                        if p.asset(g, kind) == "todo" or p.stale(g, kind):
                            return kind, g
                self.priority.remove(id_)
            for m in p.sel["marks"]:  # camera movement of the selections to stabilize: about 2 s each
                g = p.by_key.get(m["clip"]) if m.get("stab") else None
                if g and (p.asset(g, "proxy") == "ok" or p.asset(g, "proxy") == "failed" and here(g)) \
                        and (g["id"], m["in"], m["out"]) not in p.stab_bad and not stab_data(p, g, m["in"], m["out"]):
                    return "stab", dict(g, span=(m["in"], m["out"]))
            for kind in ("strip", "proxy"):
                for g in p.groups:
                    if here(g) and p.asset(g, kind) == "todo":
                        return kind, g
            for kind in ("strip", "proxy"):
                for g in p.groups:
                    if p.stale(g, kind) and here(g):
                        return kind, g
        return None

    def run(self):
        while not self.stopping:
            job = None if self.paused else self.next_job()
            if not job:
                self.wake.wait(3)
                self.wake.clear()
                continue
            self.do(*job)

    def do(self, kind, g):
        p = self.p
        with p.lock:
            H, enc = p.proj["settings"]["proxy_height"], p.proj["settings"]["encoder"]
        self.cancel = False
        self.current = dict(kind=kind, id=g["id"], name=g["name"],
                            progress=0.0 if kind == "proxy" else None)
        t0 = time.time()
        if kind == "stab":
            try:
                stab_measure(p, g, *g["span"], lambda args: self.ffmpeg(args, cwd=p.path("tmp")), p.path("tmp"))
            except Cancelled:
                pass
            except Exception as e:
                print(f"  camera movement failed for {g['key']}: {e}", flush=True)
                with p.lock:
                    p.stab_bad[(g["id"], *g["span"])] = str(e).strip()[-300:] or "failed"
            self.current = None
            return
        try:
            meta = self.make_strip(g) if kind == "strip" else self.make_proxy(g, H, enc)
            spent = time.time() - t0
            if g["dur"] > 0 and spent > 0:
                r, old = g["dur"] / spent, self.rate[kind]
                self.rate[kind] = r if old is None else old * 0.7 + r * 0.3
        except Cancelled:
            self.current = None
            return
        except Exception as e:
            meta = {"error": str(e).strip()[-400:] or "failed"}
            print(f"  {kind} failed for {g['key']}: {meta['error']}", flush=True)
            with p.lock:
                if p.stale(g, kind):  # keep using the one made before
                    meta = dict(p.assets[g["id"]][kind], sdr="failed")
        meta["sig"] = g["sig"]
        with p.lock:
            p.assets.setdefault(g["id"], {})[kind] = meta
            p.save("assets.json", p.assets)
            p.version += 1
        self.current = None

    def ffmpeg(self, args, dur=None, cwd=None):
        log = self.p.path("tmp", "ffmpeg.log")
        cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y"]
        if dur:
            cmd += ["-progress", "pipe:1", "-nostats"]
        with open(log, "w", encoding="utf-8", errors="replace") as err:
            self.proc = subprocess.Popen(cmd + args, stdout=subprocess.PIPE if dur else subprocess.DEVNULL,
                                         stderr=err, text=True, creationflags=LOW_PRIORITY, cwd=cwd)
            if self.cancel:
                self.proc.kill()
            if dur:
                for line in self.proc.stdout:
                    if line.startswith("out_time_us=") and self.current:
                        try:
                            self.current["progress"] = max(0.0, min(1.0, int(line[12:]) / 1e6 / dur))
                        except ValueError:
                            pass
            rc = self.proc.wait()
        self.proc = None
        if self.cancel:
            raise Cancelled()
        if rc:
            with open(log, encoding="utf-8", errors="replace") as f:
                msg = [l for l in f.read().splitlines() if l.strip()]
            raise RuntimeError(" | ".join(msg[-3:]) or f"ffmpeg exit code {rc}")

    def make_strip(self, g):
        """Keyframes only (fast): ~1 frame per second tiled into one jpg, plus a waveform."""
        p, dur = self.p, g["dur"]
        n = max(1, min(STRIP_MAX, math.ceil(dur))) if dur > 0 else 1
        cols = min(STRIP_COLS, n)
        rows = math.ceil(n / cols)
        strip_tmp = p.path("strips", g["id"] + ".tmp.jpg")
        wave_tmp = p.path("waves", g["id"] + ".tmp.png")
        # tpad holds the last frame a moment: without it the fps filter drops the final
        # 1-per-second frame at the end of the clip and the last tile stays black
        fc = (f"[0:v:0]tpad=stop_mode=clone:stop_duration=2,fps={n / dur if dur > 0 else 1:.6f},"
              f"scale={STRIP_W}:{STRIP_H}:force_original_aspect_ratio=decrease,"
              + (f"scale=trunc(iw/2)*2:trunc(ih/2)*2,{HDR_VF}," if is_hdr(g["c"]) else "") +
              f"pad={STRIP_W}:{STRIP_H}:(ow-iw)/2:(oh-ih)/2,tile={cols}x{rows}[s]")
        outs = ["-map", "[s]", "-frames:v", "1", "-update", "1", "-q:v", "5", strip_tmp]
        wave = g["has_audio"]
        if wave:
            try:
                self.ffmpeg(["-skip_frame", "nokey"] + input_args(p, g) + ["-filter_complex",
                            fc + ";[0:a:0]aformat=channel_layouts=mono,"
                                 "showwavespic=s=1600x80:scale=sqrt:colors=0x8aa4c8[w]"]
                            + outs + ["-map", "[w]", "-frames:v", "1", "-update", "1", wave_tmp])
            except RuntimeError:
                wave = False  # odd audio track: retry without the waveform
        if not wave:
            self.ffmpeg(["-skip_frame", "nokey"] + input_args(p, g) + ["-filter_complex", fc] + outs)
        os.replace(strip_tmp, p.path("strips", g["id"] + ".jpg"))
        if wave:
            os.replace(wave_tmp, p.path("waves", g["id"] + ".png"))
        return dict(n=n, cols=cols, rows=rows, interval=dur / n if dur > 0 else 1, wave=wave, v=STRIP_VERSION, sdr=is_hdr(g["c"]))

    def make_proxy(self, g, H, enc):
        """Same frame rate and timing as the original, so a mark on the proxy is the
        same frame in the original. Short side = H, H.264 + AAC, keyframe every ~0.5 s."""
        p, c = self.p, g["c"]
        w, h = c["w"], c["h"]
        if w >= h:
            oh, ow = H, max(2, round(w * H / h / 2) * 2)
        else:
            ow, oh = H, max(2, round(h * H / w / 2) * 2)
        kbps = PROXY_KBPS[H]
        gop = max(1, round((c.get("fps") or 24) / 2))
        tmp = p.path("proxies", g["id"] + ".tmp.mp4")
        rate = ["-b:v", f"{kbps}k", "-maxrate", f"{kbps * 3 // 2}k", "-bufsize", f"{kbps * 2}k"]
        tail = ["-map", "0:v:0", "-map", "0:a:0?", "-fps_mode", "passthrough", "-g", str(gop),
                "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", "-f", "mp4", tmp]
        src = input_args(p, g)
        used = None
        # Intel Quick Sync: ~2x faster here. Rotated clips (vertical phone video) go to x264,
        # which applies the rotation; after 3 failures in a row we stop trying it.
        if enc == "auto" and not c.get("rot") and not is_hdr(c) and self.qsv_failures < 3:
            try:
                self.ffmpeg(["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"] + src
                            + ["-vf", f"scale_qsv=w={ow}:h={oh}:format=nv12", "-c:v", "h264_qsv"]
                            + rate + tail, g["dur"])
                used, self.qsv_failures = "qsv", 0
            except RuntimeError:
                self.qsv_failures += 1
        if not used:
            self.ffmpeg(src + ["-vf", f"scale={ow}:{oh}," + (HDR_VF if is_hdr(c) else "format=yuv420p"), "-c:v", "libx264",
                               "-preset", "veryfast", "-crf", "23"] + (REC709 if is_hdr(c) else []) + rate[2:] + tail, g["dur"])
            used = "x264"
        patiently(lambda: os.replace(tmp, p.path("proxies", g["id"] + ".mp4")))  # (the page may be reading the old one)
        return dict(h=H, w=ow, hh=oh, enc=used, sdr=is_hdr(c))

    def status(self):
        p = self.p
        with p.lock:
            out = {"strips": dict(done=0, total=0, failed=0), "proxies": dict(done=0, total=0, failed=0)}
            rem = {"strip": 0.0, "proxy": 0.0}
            for g in p.groups:
                for kind, name in (("strip", "strips"), ("proxy", "proxies")):
                    s, o = "todo" if p.stale(g, kind) else p.asset(g, kind), out[name]
                    o["total"] += 1
                    if s == "ok":
                        o["done"] += 1
                    elif s == "failed":
                        o["failed"] += 1
                    else:
                        rem[kind] += g["dur"]
            cur = dict(self.current) if self.current else None
            if cur and cur["kind"] == "proxy" and cur["progress"] and cur["id"] in p.by_id:
                rem["proxy"] -= p.by_id[cur["id"]]["dur"] * cur["progress"]
            eta = None
            if all(self.rate[k] or rem[k] < 1 for k in rem) and any(rem[k] >= 1 for k in rem):
                eta = sum(rem[k] / self.rate[k] for k in rem if rem[k] >= 1)
            out.update(paused=self.paused, scan=dict(p.scan), current=cur, speed=self.rate["proxy"],
                       eta=eta, version=p.version, settings=dict(p.proj["settings"]))
            return out


# --------------------------------------------------------------------------- #
# GPS track and map images (for map cards)
# --------------------------------------------------------------------------- #
def gpx_time(s):
    s = s.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return parse_iso(s)


def thin(pts):
    """Keep one point per GPS_KEEP_S seconds or GPS_KEEP_M metres, and the points around gaps."""
    out = []
    for i, q in enumerate(pts):
        if out:
            a = out[-1]
            if q[0] <= a[0]:
                continue
            dy = (q[1] - a[1]) * 111320
            dx = (q[2] - a[2]) * 111320 * math.cos(math.radians(q[1]))
            last = i == len(pts) - 1 or pts[i + 1][0] - q[0] > 300
            if q[0] - a[0] < GPS_KEEP_S and dx * dx + dy * dy < GPS_KEEP_M ** 2 and not last:
                continue
        out.append(q)
    return out


def import_gpx(p, fn):
    """Read a GPX file (it can be 1 GB and more) into a small track: gps.json in the project.
    A trip recorded twice (overlapping tracks) is kept once. Runs in a background thread."""
    job = p.gps_job
    try:
        size, n = max(1, os.path.getsize(fn)), 0
        tracks, cur = [], []
        with open(fn, "rb") as f:
            for _, el in ET.iterparse(f, events=("end",)):
                tag = el.tag.rsplit("}", 1)[-1]
                if tag == "trkpt":
                    tm = next((ch.text for ch in el if ch.tag.endswith("time")), None)
                    if tm:
                        try:
                            cur.append((gpx_time(tm), float(el.get("lat")), float(el.get("lon"))))
                        except (TypeError, ValueError):
                            pass
                    el.clear()
                    n += 1
                    if n % 50000 == 0:
                        job["progress"] = 0.95 * f.tell() / size
                elif tag == "trkseg":
                    if cur:
                        tracks.append(thin(sorted(cur)))
                    cur = []
                    el.clear()
                elif tag == "trk":
                    el.clear()
        if not tracks:
            raise ValueError("No track points with times in that file.")
        tracks.sort(key=len, reverse=True)  # of two overlapping tracks, keep the fuller one
        covered, pts = [], []
        for t in tracks:
            a, b = t[0][0], t[-1][0]
            over = [(x, y) for x, y in covered if x <= b and y >= a]
            if over:
                t = [q for q in t if not any(x <= q[0] <= y for x, y in over)]
            if t:
                pts.extend(t)
                covered.append((a, b))
        pts = thin(sorted(pts))
        day = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")
        meta = dict(version=1, source=fn, name=os.path.basename(fn), imported=time.time(), points_read=n,
                    n=len(pts), tracks=len(tracks), first=day(pts[0][0]), last=day(pts[-1][0]))
        with open(p.path("gps.json.tmp"), "w", encoding="utf-8") as f:
            json.dump(dict(meta, points=[[round(t), round(la, 5), round(lo, 5)] for t, la, lo in pts]),
                      f, separators=(",", ":"))
        os.replace(p.path("gps.json.tmp"), p.path("gps.json"))
        with p.lock:
            p.gps_meta = meta
            p.version += 1
        job.update(running=False, progress=1.0, error=None)
        print(f"GPS track imported: {n} points read, {len(pts)} kept, {meta['first']} to {meta['last']}", flush=True)
    except Exception as e:
        job.update(running=False, error=f"Could not read that GPX file: {e}")
        print("GPX import failed:", e, flush=True)


def get_tile(p, layer, z, x, y):
    """(status, png bytes): a map image from the project's cache, else downloaded once."""
    if layer not in TILE_LAYERS or not 0 <= z <= 18 or not (0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return 404, None
    base = p.path("tiles", layer, str(z), str(x), str(y))

    def cached():
        if os.path.isfile(base + ".png"):
            with open(base + ".png", "rb") as f:
                return 200, f.read()
        if os.path.isfile(base + ".none"):  # the server has nothing there (common for sea marks)
            return 404, None
        return None
    hit = cached()
    if hit:
        return hit
    with TILE_SEM:
        hit = cached()  # another request may have fetched it meanwhile
        if hit:
            return hit
        req = urllib.request.Request(TILE_LAYERS[layer].format(z=z, x=x, y=y), headers={"User-Agent": TILE_AGENT})
        os.makedirs(os.path.dirname(base), exist_ok=True)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                open(base + ".none", "w").close()
                return 404, None
            return 502, None
        except (OSError, ValueError):
            return 502, None
    with open(base + ".tmp", "wb") as f:
        f.write(data)
    os.replace(base + ".tmp", base + ".png")
    return 200, data


# --------------------------------------------------------------------------- #
# Export: the finished film
# --------------------------------------------------------------------------- #
def sha16(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def export_settings(p):
    return {k: p.proj["settings"][k] for k in EXPORT_DEFAULTS}


def film_style(p):
    s = p.proj["settings"]
    return {k: s[k] for k in FILM_DEFAULTS if k.startswith("st_")}


def overlay_name(o, style, W, H):
    return sha16([OVERLAY_VERSION, o["l1"], o["l2"], o["pos"], o["lift"], style, W, H])


def overlay_file(p, name):
    return p.path("export_cache", "captions", name + ".png")


OVERLAY_FADE = 0.3  # s: text over the picture fades in and out (as in the preview)


def tr_frames(tr, na, nb, fps):
    """A transition (type, s) between pieces of na and nb frames, in frames: shortened so both
    pieces keep a part of their own (the page uses the same rule)."""
    t, d = tr
    if t == "cut":
        return "cut", 0
    n = min(round(d * fps), int(na / 2.2), int(nb / 2.2))
    return (t, n) if n >= 2 else ("cut", 0)


def plan_segments(p, plan, tops=()):
    """The film (as the page lists it) as segments: the body of each piece, and between two pieces
    that overlap (crossfade, wipe, slide) a transition segment made from the end of one and the
    start of the next. Each key covers everything that shapes the segment, so an unchanged one is
    reused from export_cache/ instead of re-rendered.
    tops: clips shown on top, each at i (index of the piece it starts over) + off (s of the film); they cover
    that piece, at most until it ends. When one is longer, the page lists its rest as a piece of its own
    right after ("tail": no fade-out here, the same picture goes on). Returns the
    segments, the settings, (W, H, fps), the pieces and the clips on top that show."""
    s = p.proj["settings"]
    st = export_settings(p)
    W, H = EXPORT_RES[st["exp_res"]]
    fps = st["exp_fps"]
    style = film_style(p)
    common = [EXPORT_VERSION, st]

    def clip_piece(it):
        g = p.by_id.get(it.get("clip"))
        if not g:
            raise ValueError("A clip of the film is no longer in the library. Reload the page.")
        t_in, t_out = float(it["in"]), float(it["out"])
        if not 0 <= t_in < t_out <= g["dur"] + 0.05:
            raise ValueError(f"A selection of {g['name']} is outside the clip.")
        spd = tidy_spd(it.get("spd"))
        n = max(1, round((t_out - t_in) / spd * fps))
        ovl = []
        for o in (it.get("ovl") or [])[:4]:
            o = dict(l1=str(o.get("l1", ""))[:200], l2=str(o.get("l2") or "")[:200],
                     pos=o.get("pos") if o.get("pos") in TEXT_POS else "bottom", lift=round(float(o.get("lift") or 0), 1),
                     a=round(max(0.0, float(o.get("from") or 0)), 3), b=round(float(o.get("to") or 0), 3))
            if not o["l1"]:
                continue
            if o["b"] <= o["a"]:
                o["b"] = round(n / fps, 3)
            o["name"] = overlay_name(o, style, W, H)
            ovl.append(o)
        snd, vol = tidy_snd(it)
        gr, stab = tidy_grade(it.get("gr")), it.get("stab")
        if stab:  # a, b: the whole selection (a piece can be the rest of one): one path, one zoom
            a, b = float(stab["a"]), float(stab["b"])
            if not 0 <= a <= t_in + 0.01 or not t_out - 0.01 <= b <= g["dur"] + 0.05:
                raise ValueError("bad stabilization")
            stab = [tidy_stab(stab["k"]), a, b] if tidy_stab(stab["k"]) else None
        return dict(kind="clip", g=g, gr=gr, stab=stab or None, lut=sha16([GRADE_VERSION, LUT_N, gr]) if gr else None, t_in=t_in, spd=spd, n=n, ovl=ovl, name=f"{g['name']} {t_in:.1f}–{t_out:.1f} s",
                    snd=snd or s["snd_def"], vol=vol)

    def card_piece(it, kind="card"):
        dur = float(it["dur"])
        if not 0.1 <= dur <= 60:
            raise ValueError("bad card length")
        n = max(1, round(dur * fps))
        return dict(kind="card", ck=sha16(common + [kind, str(it["key"]), n]), n=n, name=str(it.get("label") or "card")[:40])

    items = []
    for it in plan:
        tr = tidy_tr(it.get("tr"))
        tr = (tr["type"], tr["dur"]) if tr else (s["tr_type"], s["tr_dur"])
        if it.get("kind") == "clip":
            items.append(dict(clip_piece(it), tr=tr))
        elif it.get("kind") == "card":
            items.append(dict(card_piece(it), tr=tr))
        else:
            raise ValueError("unknown item in the film")
    if not items:
        raise ValueError("The film is empty: add selections first.")
    joins = [None] + [tr_frames(items[i]["tr"], items[i - 1]["n"], items[i]["n"], fps) for i in range(1, len(items))] + [None]
    f0 = 0
    for i, it in enumerate(items):  # where each piece starts in the film (frames), and its overlap with the one before
        it["ov"] = joins[i][1] if joins[i] and joins[i][0] in TR_XFADE else 0
        f0 -= it["ov"]
        it["f0"] = f0
        f0 += it["n"]
    over = []
    for k, t in enumerate(tops):
        x, i = card_piece(t, "card on top 2") if t.get("kind") == "card" else clip_piece(t), int(t["i"])
        if not 0 <= i < len(items):
            raise ValueError("A clip on top starts over a piece that is not in the film.")
        x.update(ti=k, F=items[i]["f0"] + round(max(0.0, float(t.get("off") or 0)) * fps), fade=round(min(5.0, max(0.0, float(t.get("fade") or 0))) * fps),
                 end=items[i]["f0"] + items[i]["n"], tail=bool(t.get("tail")), cut=bool(t.get("nofade")))
        over.append(x)
    over.sort(key=lambda x: x["F"])
    for k, x in enumerate(over):  # one at a time: the next one takes over; the end of the piece below cuts it (page: topPlan)
        x["L"] = min(x["end"] if x["tail"] else x["F"] + x["n"], x["end"], over[k + 1]["F"] if k + 1 < len(over) else f0) - x["F"]
    over = [x for x in over if x["L"] >= (1 if x["tail"] else 0.1 * fps)]
    for k, x in enumerate(over):
        x["fi"] = x["fo"] = min(x["fade"], x["L"] // 2)
        if x["tail"] or x["cut"]:
            x["fo"] = 0
        if k and x["F"] - over[k - 1]["F"] - over[k - 1]["L"] <= max(1, round(TOP_GAP * fps)):  # one right after the other: a cut between them
            x["fi"] = over[k - 1]["fo"] = 0
            over[k - 1]["L"] = x["F"] - over[k - 1]["F"]  # (it runs on until then: no flash of the clip below)
    fin, fout, snd = round(s["fade_in"] * fps), round(s["fade_out"] * fps), max(0.02, s["snd_fade"])

    def span(it, f0, nf):  # frames f0 .. f0+nf of a piece
        if it["kind"] == "card":
            return dict(kind="card", ck=it["ck"], f0=min(f0, it["n"] - 1), n=nf)
        off, D = f0 / fps, nf / fps
        ov = [dict(name=o["name"], a=round(o["a"] - off, 3), b=round(o["b"] - off, 3)) for o in it["ovl"]
              if o["b"] - off > 0 and o["a"] - off < D]
        return dict(kind="clip", g=it["g"], lut=it["lut"], stab=it["stab"], start=round(it["t_in"] + off * it["spd"], 4), spd=it["spd"], n=nf, ovl=ov)

    def desc(sp):
        if sp["kind"] == "card":
            return ["card", sp["ck"], sp["f0"], sp["n"]]
        return ["clip", sp["g"]["sig"], sp["start"], sp["n"], [[o["name"], o["a"], o["b"]] for o in sp["ovl"]]
                ] + ([sp["spd"]] if sp["spd"] != 1 else []) + ([["lut", sp["lut"]]] if sp["lut"] else []) \
            + ([["col", normal_colour(sp["g"]["c"])]] if normal_colour(sp["g"]["c"]) else []) \
            + ([["stab", STAB_VERSION] + sp["stab"]] if sp["stab"] else [])

    def fades(j, film_edge):  # (video frames to / from black, audio fade s) at one end of a body
        if j is None:
            return film_edge, film_edge / fps if film_edge else 0.02
        t, d = j
        if t == "black":
            return d // 2, max(0.02, (d // 2) / fps)
        if t in TR_XFADE:
            return 0, 0.0  # the transition segment crossfades the sound
        return 0, snd

    def put_tops(seg, sf):  # the parts of the clips on top that fall in this segment (sf: its first frame in the film)
        seg["tops"] = ts = []
        for x in over:
            a, e = max(sf, x["F"]), min(sf + seg["n"], x["F"] + x["L"])
            if e > a:
                ts.append(dict(sp=span(x, a - x["F"], e - a), at=a - sf, lo=a - x["F"], L=x["L"], fi=x["fi"], fo=x["fo"]))
        early = lambda k: int(float(f"{k / fps:.6f}") * fps) != k  # placed one frame early before 2026-12-21: made again
        return [["top", desc(t["sp"]), t["at"], t["lo"], t["L"], t["fi"], t["fo"]] +
                (["whole frames"] if any(map(early, (t["lo"], t["at"] - t["lo"]) if t["fi"] or t["fo"] else (t["at"],))) else []) for t in ts]

    segs = []
    for i, it in enumerate(items):
        jin, jout = joins[i], joins[i + 1]
        head = jin[1] if jin and jin[0] in TR_XFADE else 0
        tail = jout[1] if jout and jout[0] in TR_XFADE else 0
        nb = it["n"] - head - tail
        (vi, ai), (vo, ao) = fades(jin, fin), fades(jout, fout)
        vi, vo = min(vi, nb), min(vo, max(0, nb - vi))
        ai, ao = round(min(ai, nb / fps / 2), 3), round(min(ao, nb / fps / 2), 3)
        body = dict(kind="body", src=span(it, head, nb), vi=vi, vo=vo, ai=ai, ao=ao, n=nb, dur=nb / fps, name=it["name"],
                    edge=(jin is None, jout is None))
        body["key"] = sha16(common + ["body", desc(body["src"]), vi, vo, ai, ao] + put_tops(body, it["f0"] + head))
        segs.append(body)
        if tail:
            x = dict(kind="xf", a=span(it, it["n"] - tail, tail), b=span(items[i + 1], 0, tail), tr=TR_XFADE[jout[0]],
                     n=tail, dur=tail / fps, name="transition")
            x["key"] = sha16(common + ["xf", desc(x["a"]), desc(x["b"]), x["tr"]] + put_tops(x, items[i + 1]["f0"]))
            segs.append(x)
    return segs, st, (W, H, fps), items, over


def seg_spans(s):
    """Every span (part of a piece or of a clip on top) that a segment shows."""
    return ([s["src"]] if s["kind"] == "body" else [s["a"], s["b"]]) + [t["sp"] for t in s["tops"]]


def music_plan(p, music, starts, total):
    """Where each song plays in the film (s), with its fades: the page's musicPlan uses the same rules.
    starts: each piece's start (s); a song starts at its piece + shift and plays until it ends, until its own
    length (len) or until the next song has taken over (a crossfade of mus_fade s). A song starting partway
    in fades in; a song at the film's start fades in with the film; the film's end fades the music out."""
    s = p.proj["settings"]
    xf = s["mus_fade"]
    out = []
    for m in music:
        i = int(m["i"])
        if not 0 <= i < len(starts):
            raise ValueError("A song starts at a piece that is not in the film.")
        fn, dur = music_file(p, m["file"]), music_dur(p, m["file"])
        t, skip = starts[i] + float(m.get("shift") or 0), max(0.0, float(m.get("skip") or 0))
        if t < 0:
            skip, t = skip - t, 0.0
        avail, ln = dur - skip, float(m.get("len") or 0)
        if avail <= 0.1 or t >= total - 0.05:
            continue
        out.append(dict(fn=fn, name=m["file"], T=t, L=min(avail, ln) if ln > 0 else avail, trim=0 < ln < avail,
                        skip=skip, vol=max(0.0, min(2.0, float(m.get("vol", 1)))), id=str(m.get("id", ""))))
    out.sort(key=lambda x: x["T"])
    for k, x in enumerate(out):
        nxt = out[k + 1] if k + 1 < len(out) else None
        end = x["T"] + x["L"]
        x["fo"] = min(xf, x["L"] / 2) if x["trim"] else 0.05
        if nxt and nxt["T"] < end:
            end = min(end, nxt["T"] + xf)
            x["fo"] = max(0.05, end - nxt["T"])
        if end > total:
            end = total
            x["fo"] = max(0.05, min(s["fade_out"] or 0.05, end - x["T"]))
        x["L"] = end - x["T"]
        pr = out[k - 1] if k else None
        x["fi"] = (max(0.05, pr["T"] + pr["L"] - x["T"]) if pr and pr["T"] + pr["L"] > x["T"]
                   else min(xf, x["L"] / 2) if x["skip"] > 0 else 0.05)
        if x["T"] < 0.05:
            x["fi"] = max(x["fi"], s["fade_in"])
    return [x for x in out if x["L"] >= 0.1]


def trap(a, e, ra, re_):
    """ffmpeg expression: 0 before a, rising to 1 over ra s, 1 until e - re_, falling to 0 at e."""
    return f"clip(min((t-{a:.4f})/{ra:.4f},({e:.4f}-t)/{re_:.4f}),0,1)"


def balanced(parts, join):
    """Joins expressions in pairs, then the pairs in pairs...: ffmpeg refuses an expression nested about 100 deep,
    and a plain a+b+c+... of a few hundred pieces is."""
    while len(parts) > 1:
        parts = [join(*parts[i:i + 2]) if i + 1 < len(parts) else parts[i] for i in range(0, len(parts), 2)]
    return parts[0]


def cam_curve(items, gains, fps):
    """The camera sound's volume along the film, as an ffmpeg expression of t: each piece at its gain, a straight
    line from one to the next where they overlap. None when it is 1 throughout."""
    parts = []  # [start, end, volume at start, volume at end], one right after the other
    for i, (it, g) in enumerate(zip(items, gains)):
        a, e = it["f0"] / fps, (it["f0"] + it["n"]) / fps
        nxt = items[i + 1]["ov"] / fps if i + 1 < len(items) else 0
        a += it["ov"] / fps
        if e - nxt > a:
            if parts and abs(parts[-1][2] - g) < 1e-4 and abs(parts[-1][3] - g) < 1e-4:
                parts[-1][1] = e - nxt
            else:
                parts.append([a, e - nxt, g, g])
        if nxt:
            parts.append([e - nxt, e, g, gains[i + 1]])
    if all(abs(x[2] - 1) < 1e-4 and abs(x[3] - 1) < 1e-4 for x in parts):
        return None
    ex = [(x[0], f"{x[2]:.4f}" if abs(x[2] - x[3]) < 1e-4 else
           f"({x[2]:.4f}+{x[3] - x[2]:.4f}*clip((t-{x[0]:.4f})/{x[1] - x[0]:.4f},0,1))") for x in parts]
    return balanced(ex, lambda l, r: (l[0], f"if(lt(t,{r[0]:.4f}),{l[1]},{r[1]})"))[1]


def sound_mix(p, music, items, fps, tops=()):
    """The film's sound, mixed when the segments are joined (so sound settings never re-render the picture):
    each selection's camera sound at its level (ramped across overlapping transitions), the songs, ducked
    under Feature selections, and the loudness normalisation. None when there is nothing to do."""
    s = p.proj["settings"]
    lv = {"feature": 1.0, "bg": s["snd_bg"], "mute": 0.0}
    total = sum(it["n"] for it in items) - sum(it["ov"] for it in items)
    total_s = total / fps
    gains = [it["vol"] * lv[it["snd"]] if it["kind"] == "clip" else 1.0 for it in items]
    cam = cam_curve(items, gains, fps)
    duck = [(it["f0"] / fps, (it["f0"] + it["n"]) / fps) for it, g in zip(items, gains)
            if it["kind"] == "clip" and it["snd"] == "feature" and g > 0]
    over = []  # the own sound of clips on top (muted unless you chose a level), added to the sound below
    for x in tops:
        if x["kind"] == "card":  # a map on top has no sound
            continue
        g, a, L = x["vol"] * lv[x["snd"]], x["F"] / fps, x["L"] / fps
        if g <= 0 or not x["g"]["has_audio"]:
            continue
        over.append(dict(T=a, L=L, vol=g, spd=x["spd"], fi=min(L / 2, max(0.05, s["snd_fade"], x["fi"] / fps)),
                         fo=min(L / 2, max(0.05, s["snd_fade"], x["fo"] / fps)),
                         inp=["-ss", f"{x['t_in']:.4f}", "-t", f"{L * x['spd'] + 0.5:.4f}"] + input_args(p, x["g"])))
        if x["snd"] == "feature":
            duck.append((a, a + L))
    songs = music_plan(p, music, [it["f0"] / fps for it in items], total_s)
    R = s["mus_ramp"]
    mexpr = f"{s['mus_vol']:.4f}"
    if duck and songs:
        runs = []  # Feature pieces that touch: one stretch
        for a, e in sorted(duck):
            if runs and a <= runs[-1][1] + 1e-6:
                runs[-1][1] = max(runs[-1][1], e)
            else:
                runs.append([a, e])
        mexpr += f"*(1-{1 - s['mus_duck']:.4f}*min(1," + balanced([trap(a - R, e + R, R, R) for a, e in runs], lambda x, y: f"({x}+{y})") + "))"
    if not cam and not songs and not over and not s["mus_norm"]:
        return None
    return dict(total=total_s, cam=cam, songs=songs, over=over, mexpr=mexpr, norm=s["mus_norm"])


def mix_graph(mix, measured=None):
    """Inputs (after the joined film, input 0) and filter graph of the sound mix. measured: the loudness
    of the first pass (then the second pass normalises linearly, without pumping)."""
    aform = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    args, fc = [], f"[0:a]{aform},asetnsamples=n=480:p=0"
    fc += (f",volume='{mix['cam']}':eval=frame" if mix["cam"] else "") + ("[cam0]" if mix["over"] else "[cam]")
    for k, x in enumerate(mix["songs"]):
        args += ["-ss", f"{x['skip']:.4f}", "-t", f"{x['L'] + 0.5:.4f}", "-i", x["fn"]]
        fc += (f";[{k + 1}:a]{aform},apad,atrim=end={x['L']:.4f},asetpts=PTS-STARTPTS,"
               f"afade=t=in:d={x['fi']:.4f},afade=t=out:st={max(0.0, x['L'] - x['fo']):.4f}:d={x['fo']:.4f},"
               f"volume={x['vol']:.4f},adelay=delays={round(x['T'] * 1000)}:all=1,asetpts=N/SR/TB,"
               f"apad=whole_dur={mix['total']:.4f},atrim=end={mix['total']:.4f}[m{k}]")
    no = len(mix["over"])
    for k, x in enumerate(mix["over"]):
        args += x["inp"]
        fc += (f";[{len(mix['songs']) + k + 1}:a:0]{aform},{atempo(x['spd'])}apad,atrim=end={x['L']:.4f},asetpts=PTS-STARTPTS,"
               f"afade=t=in:d={x['fi']:.4f},afade=t=out:st={x['L'] - x['fo']:.4f}:d={x['fo']:.4f},"
               f"volume={x['vol']:.4f},adelay=delays={round(x['T'] * 1000)}:all=1,asetpts=N/SR/TB,"
               f"apad=whole_dur={mix['total']:.4f},atrim=end={mix['total']:.4f}[o{k}]")
    if no:
        fc += ";[cam0]" + "".join(f"[o{k}]" for k in range(no)) + f"amix=inputs={no + 1}:normalize=0:duration=first[cam]"
    # asetpts after adelay: without it ffmpeg 9.1 loses the delay when the sound comes from a file with video
    # every song is padded to the film's length: when amix's inputs end at different times, ffmpeg
    # sometimes drops the ones still playing (a race seen in testing, about 1 run in 8)
    n = len(mix["songs"])
    if n:
        fc += ";" + "".join(f"[m{k}]" for k in range(n)) + (f"amix=inputs={n}:normalize=0:duration=first" if n > 1 else "anull")
        fc += f",asetnsamples=n=480:p=0,volume='{mix['mexpr']}':eval=frame[mus];[cam][mus]amix=inputs=2:normalize=0:duration=first[mix]"
    else:
        fc += ";[cam]anull[mix]"
    if not mix["norm"]:
        fc += ";[mix]alimiter=limit=0.97:level=false[a]"
    elif measured is None:
        fc += f";[mix]loudnorm={LOUDNESS}:print_format=json[a]"
    else:
        m = measured
        fc += (f";[mix]loudnorm={LOUDNESS}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
               f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,aresample=48000[a]")
    return args, fc


def seg_file(p, s):
    return p.path("export_cache", s["key"] + ".mp4")


def frames_dir(p, key):
    return p.path("export_cache", "frames", key)


def frames_complete(p, key, n):
    d = frames_dir(p, key)
    return os.path.isdir(d) and sum(1 for f in os.listdir(d) if f.endswith(".jpg")) >= n


def lut_file(p, name):
    return p.path("export_cache", "luts", name + ".cube")


def fit_graph(w, h, W, H, mode, i, o, grade=""):
    """grade: filters for the picture itself, not for black bars next to it. Scale a picture of w x h to the film's W x H; other shapes (vertical phone clips) are
    shown on a blurred, zoomed copy of themselves, with black bars, or cropped."""
    if w and h and abs(w / h - W / H) < 0.02:
        return f"[{i}]scale={W}:{H}:flags=lanczos{grade}[{o}]"
    if mode == "crop":
        return f"[{i}]scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H}{grade}[{o}]"
    fg = f"scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
    if mode == "bars":
        return f"[{i}]{fg}{grade},pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black[{o}]"
    bw, bh = W // 8, H // 8
    return (f"[{i}]split=2[fb][ff];[fb]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"boxblur=6:2,eq=brightness=-0.06,scale={W}:{H}[fbg];[ff]{fg}[ffg];[fbg][ffg]overlay=(W-w)/2:(H-h)/2{grade}[{o}]")


def encode_args(st, fps):
    q = EXPORT_Q[st["exp_quality"]]
    hevc = st["exp_codec"] == "h265"
    if st["exp_encoder"] == "qsv":
        v = ["-c:v", "hevc_qsv" if hevc else "h264_qsv", "-preset", "medium", "-global_quality", str(q[2])]
    elif hevc:
        v = ["-c:v", "libx265", "-preset", "medium", "-crf", str(q[1]), "-x265-params", "log-level=error"]
    else:
        v = ["-c:v", "libx264", "-preset", "medium", "-crf", str(q[0]), "-profile:v", "high"]
    if hevc:
        v += ["-tag:v", "hvc1"]  # so Apple devices play it
    return v + ["-g", str(fps * 2), "-r", str(fps), "-fps_mode", "cfr", "-video_track_timescale", str(fps * 1000),
                *REC709, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart"]


class Exporter(threading.Thread):
    """Renders the missing segments, EXPORT_JOBS at a time (the proxy work pauses meanwhile), then joins
    them into exports/<name>.mp4. Progress lives in p.export_job."""

    def __init__(self, app, segs, st, dims, out, mix=None):
        super().__init__(daemon=True)
        self.app, self.p, self.segs, self.st, self.dims, self.out, self.mix = app, app.p, segs, st, dims, out, mix
        self.procs, self.cancel, self.error = set(), False, None  # error: (segment name, exception) of the first that failed
        self.lock, self.hw_failures, self.stab_lock = threading.Lock(), 0, threading.Lock()
        self.job = dict(running=True, phase="render", i=0, n=len(segs), cur="", progress=0.0, eta=None,
                        error=None, out=None, started=time.time(), cached=sum(os.path.exists(seg_file(app.p, s)) for s in segs))
        self.p.export_job = self.job

    def stop(self):
        self.cancel = True
        self.kill()

    def kill(self):
        with self.lock:
            for pr in self.procs:
                try:
                    pr.kill()
                except OSError:
                    pass

    def ffmpeg(self, args, tick=None, level="error", log="export.log"):
        """Runs ffmpeg, calling tick(seconds made) as it goes; returns what it complained about."""
        log = self.p.path("tmp", log)
        cmd = ["ffmpeg", "-hide_banner", "-v", level, "-y", "-progress", "pipe:1", "-nostats"] + args
        with open(log, "w", encoding="utf-8", errors="replace") as err:
            with self.lock:
                if self.cancel or self.error:
                    raise Cancelled()
                pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True, creationflags=LOW_PRIORITY,
                                      cwd=self.p.path("export_cache", "luts"))
                self.procs.add(pr)
            try:
                for line in pr.stdout:
                    if tick and line.startswith("out_time_us="):
                        try:
                            tick(max(0.0, int(line[12:]) / 1e6))
                        except ValueError:
                            continue
                rc = pr.wait()
            finally:
                with self.lock:
                    self.procs.discard(pr)
        if self.cancel or self.error:
            raise Cancelled()
        with open(log, encoding="utf-8", errors="replace") as f:
            msg = [l for l in f.read().splitlines() if l.strip()]
        if rc:
            raise RuntimeError(" | ".join(msg[-3:]) or f"ffmpeg exit code {rc}")
        return msg

    def steady(self, sp):
        """The filters that stabilize a span, and where to start reading the clip."""
        p, st, (W, H, _), g = self.p, self.st, self.dims, sp["g"]
        k, a, b = sp["stab"]
        with self.stab_lock:  # (the worker, which measures normally, waits during an export)
            stab_measure(p, g, a, b, lambda x: self.ffmpeg(x, log="export_stab.log"), p.path("export_cache", "luts"))
        fix = stab_fix(p, g, a, b, k)
        if not fix:
            raise RuntimeError("the camera movement could not be measured")
        w, h = g["c"]["w"], g["c"]["h"]
        f = min(1.0, 1.5 * (max if st["exp_vertical"] == "crop" else min)(W / w, H / h))  # 1.5 x the film's size: sharp after the zoom, and quicker than 4K
        w, h = round(w * f / 2) * 2, round(h * f / 2) * 2
        name = f"stab_{sha16([g['id'], sp['stab'], sp['start'], h])}_{threading.get_ident()}.trf"
        start = stab_trf(fix, sp["start"], h, p.path("export_cache", "luts", name))
        return (f"scale={w}:{h}:flags=lanczos,format=yuv420p,vidstabtransform=input={name}:relative=0:smoothing=0:optzoom=0:"
                f"zoom=0:interpol=bicubic,"), start

    def span_inputs(self, sp, args, tag):
        """Adds the inputs for one span (part of a piece) to args; returns the filter graph that
        gives its picture as [{tag}v] (film size, film fps, yuv420p) and its sound as [{tag}a]."""
        p, st, (W, H, fps) = self.p, self.st, self.dims
        n = sp["n"]
        D = n / fps
        nul = ["-f", "lavfi", "-t", f"{D:.4f}", "-i", "anullsrc=r=48000:cl=stereo"]
        aform = "aformat=sample_fmts=fltp:channel_layouts=stereo"
        if sp["kind"] == "card":
            k = args.count("-i")
            args += ["-framerate", str(fps), "-start_number", str(sp["f0"]), "-i", os.path.join(frames_dir(p, sp["ck"]), "f_%05d.jpg")] + nul
            return (f"[{k}:v]tpad=stop_mode=clone:stop_duration=1,trim=end_frame={n},setpts=PTS-STARTPTS,scale={W}:{H},setsar=1,fps={fps},format=yuv420p,settb=1/{fps}[{tag}v];"
                    f"[{k + 1}:a]{aform}[{tag}a]")
        g, spd = sp["g"], sp["spd"]
        k = args.count("-i")
        start, steady = sp["start"], ""
        if sp["stab"]:
            steady, start = self.steady(sp)
        args += (hw_decode(g["c"]) if self.hw_failures < 3 else []) + ["-ss", f"{start:.4f}", "-t", f"{D * spd + 1:.4f}"] + input_args(p, g)  # before -i: fast, and exact as we re-encode
        w, h, norm, grade = g["c"]["w"], g["c"]["h"], normal_colour(g["c"]), ""
        if norm:  # to the film's colours, at the film's size if the clip is bigger (much faster)
            big = min(w / W, h / H) > 1 if w and h else False
            norm = (f"scale={W}:{H}:force_original_aspect_ratio=increase:force_divisible_by=2:flags=lanczos," if big else "") + norm + ","
        first = ""  # stabilized: on the clip's own frames, before any is dropped or repeated
        if steady:
            first, norm = norm + steady, ""
        if sp["lut"]:  # the same colour table as in the preview (ffmpeg runs in the luts folder: no path to escape)
            grade = (f",format=gbrp10le,lut3d=file={sp['lut']}.cube:interp=trilinear,"
                     "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p")
        fc = (f"[{k}:v:0]" + first + (f"setpts=PTS/{spd}," if spd != 1 else "") + f"fps={fps},tpad=stop_mode=clone:stop_duration=1,trim=end_frame={n},setpts=PTS-STARTPTS,{norm}null[{tag}r];"
              + fit_graph(w, h, W, H, st["exp_vertical"], f"{tag}r", f"{tag}f", grade)
              + f";[{tag}f]setsar=1,format=yuv420p[{tag}b0]")
        base = f"{tag}b0"
        for j, o in enumerate(sp["ovl"]):  # date captions and text, faded in and out
            ko = args.count("-i")
            args += ["-loop", "1", "-framerate", str(fps), "-t", f"{D:.4f}", "-i", overlay_file(p, o["name"])]
            fl = "format=rgba"
            if o["a"] > 0:
                fl += f",fade=t=in:st={o['a']:.3f}:d={OVERLAY_FADE}:alpha=1"
            if o["b"] < D - 0.01:
                fl += f",fade=t=out:st={max(0.0, o['b'] - OVERLAY_FADE):.3f}:d={OVERLAY_FADE}:alpha=1"
            fc += f";[{ko}:v]{fl}[{tag}o{j}];[{base}][{tag}o{j}]overlay=0:0:format=auto:shortest=1,format=yuv420p[{tag}b{j + 1}]"
            base = f"{tag}b{j + 1}"
        fc += f";[{base}]settb=1/{fps}[{tag}v]"
        if g["has_audio"]:
            fc += f";[{k}:a:0]aresample=48000,{aform},{atempo(spd)}atrim=end={D:.4f},asetpts=PTS-STARTPTS,apad=whole_dur={D:.4f}[{tag}a]"
        else:
            ka = args.count("-i")
            args += nul
            fc += f";[{ka}:a]{aform}[{tag}a]"
        return fc

    def tops_graph(self, s, args, base, out):
        """Puts the clips on top over the picture [base] of segment s, giving [out]. Their sound is mixed later."""
        fps, fc = self.dims[2], ""
        for j, t in enumerate(s["tops"]):
            tag = f"t{j}_"
            fc += ";" + self.span_inputs(t["sp"], args, tag) + f";[{tag}a]anullsink;[{tag}v]"
            if t["fi"] or t["fo"]:  # fades in the clip's own time: it may go on from the segment before
                fc += f"format=yuva420p,setpts=PTS+{t['lo']},"  # (whole frames: the time base is 1/fps)
                fc += f"fade=t=in:st=0:d={t['fi'] / fps:.6f}:alpha=1," if t["fi"] else ""
                fc += f"fade=t=out:st={(t['L'] - t['fo']) / fps:.6f}:d={t['fo'] / fps:.6f}:alpha=1," if t["fo"] else ""
                fc += f"setpts=PTS+{t['at'] - t['lo']}[{tag}p]"
            else:
                fc += f"setpts=PTS+{t['at']}[{tag}p]"
            nxt = out if j == len(s["tops"]) - 1 else f"{tag}w"
            fc += f";[{base}][{tag}p]overlay=0:0:eof_action=pass[{nxt}]"
            base = nxt
        return fc

    def render(self, s, tick, log):
        p, st, (W, H, fps) = self.p, self.st, self.dims
        pix = "nv12" if st["exp_encoder"] == "qsv" else "yuv420p"
        tmp = seg_file(p, s)[:-4] + ".tmp.mp4"
        n, D, args = s["n"], s["n"] / fps, []
        if s["kind"] == "body":
            fc = self.span_inputs(s["src"], args, "s")
            vf = ([f"fade=t=in:s=0:n={s['vi']}"] if s["vi"] else []) + ([f"fade=t=out:s={n - s['vo']}:n={s['vo']}"] if s["vo"] else [])
            af = ([f"afade=t=in:d={s['ai']:.3f}"] if s["ai"] else []) + ([f"afade=t=out:st={D - s['ao']:.4f}:d={s['ao']:.3f}"] if s["ao"] else [])
            if s["tops"]:  # the film's own fades go over the clips on top, a fade through black under them
                under = [x for x, e in ((f"fade=t=in:s=0:n={s['vi']}", s["vi"] and not s["edge"][0]),
                                        (f"fade=t=out:s={n - s['vo']}:n={s['vo']}", s["vo"] and not s["edge"][1])) if e]
                vf = [x for x in vf if x not in under]
                if under:
                    fc += f";[sv]{','.join(under)}[su]"
                fc += self.tops_graph(s, args, "su" if under else "sv", "sw")
            fc += f";[{'sw' if s['tops'] else 'sv'}]{','.join(vf + [f'format={pix}'])}[v];[sa]{','.join(af) or 'anull'}[a]"
        else:  # an overlapping transition: the end of one piece into the start of the next
            fc = self.span_inputs(s["a"], args, "x") + ";" + self.span_inputs(s["b"], args, "y")
            fc += (f";[xv][yv]xfade=transition={s['tr']}:duration={D:.4f}:offset=0{f',format={pix}[v]' if not s['tops'] else '[xw]'}"
                   f";[xa][ya]acrossfade=d={D:.4f}:c1=qsin:c2=qsin[a]")  # equal-power: no dip in the sound
            if s["tops"]:
                fc += self.tops_graph(s, args, "xw", "xz") + f";[xz]format={pix}[v]"
        args += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-frames:v", str(n)]
        args += encode_args(st, fps) + ["-f", "mp4", tmp]
        hw = bool(HW_DECODE) and HW_DECODE[0] in args
        try:
            bad = self.ffmpeg(args, tick, log=log)
        except RuntimeError as e:
            if not hw:
                raise
            bad = [str(e)]
        if hw and bad:  # any complaint while the graphics chip decodes: make this segment again without it
            self.hw_failures += 1  # (after 3 the rest of the export does not try it)
            print(f"Export: {s['name']} is made again without the graphics chip ({bad[-1][:200]})", flush=True)
            self.ffmpeg([x for i, x in enumerate(args) if x != HW_DECODE[0] and (i == 0 or args[i - 1] != HW_DECODE[0])], tick, log=log)
        patiently(lambda: os.replace(tmp, seg_file(p, s)))

    def render_all(self):
        """Renders the segments that are not in the cache yet, EXPORT_JOBS at a time, in the film's order."""
        job, total = self.job, sum(s["dur"] for s in self.segs)
        todo, times, ready, nready = {}, {}, 0.0, 0
        for s in self.segs:
            if os.path.exists(seg_file(self.p, s)):
                ready, nready = ready + s["dur"], nready + 1
            else:  # the same segment can be in the film twice: made once
                todo.setdefault(s["key"], s)
                times[s["key"]] = times.get(s["key"], 0) + 1
        queue, made, active, t0 = list(todo.values()), {}, [], time.time()
        job.update(i=nready, progress=ready / total if total else 0.0)

        def show():  # with self.lock held
            job.update(i=nready + sum(times[k] for k in made), cur=" + ".join(active))
            fresh = sum(v * times[k] for k, v in made.items())
            job["progress"] = (ready + fresh) / total
            spent = time.time() - t0
            if fresh > 1 and spent > 3:
                job["eta"] = max(0.0, total - ready - fresh) * spent / fresh

        def lane(log):
            while True:
                with self.lock:
                    if not queue or self.cancel or self.error:
                        return
                    s = queue.pop(0)
                    active.append(s["name"])
                    made[s["key"]] = 0.0
                    show()

                def tick(sec):
                    with self.lock:
                        made[s["key"]] = min(s["dur"], sec)
                        show()
                try:
                    self.render(s, tick, log)
                    tick(s["dur"])
                except Cancelled:
                    return
                except Exception as e:
                    with self.lock:
                        self.error = self.error or (s["name"], e)
                    self.kill()
                    return
                finally:
                    with self.lock:
                        active.remove(s["name"])

        lanes = [threading.Thread(target=lane, args=(f"export_{n}.log",), daemon=True) for n in range(EXPORT_JOBS)]
        for t in lanes:
            t.start()
        for t in lanes:
            t.join()
        if self.cancel:
            raise Cancelled()
        if self.error:
            job["cur"] = self.error[0]
            raise self.error[1]

    def run(self):
        p, job, worker = self.p, self.job, self.app.worker
        was_paused = worker.paused
        worker.set_paused(True)  # one heavy job at a time: proxies wait for the export
        try:
            total = sum(s["dur"] for s in self.segs)
            self.render_all()
            job.update(phase="join", cur="joining the segments", eta=None)
            lst = p.path("tmp", "export_list.txt")
            with open(lst, "w", encoding="utf-8") as f:
                for s in self.segs:
                    f.write("file '" + seg_file(p, s).replace("\\", "/").replace("'", "'\\''") + "'\n")
            tmp = self.out[:-4] + ".tmp.mp4"
            # video copied as is; sound re-encoded in one go, so there are no gaps at the joins
            src = ["-f", "concat", "-safe", "0", "-i", lst]
            aac = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", "-f", "mp4", tmp]
            mix = self.mix
            if not mix:
                self.ffmpeg(src + ["-map", "0:v", "-map", "0:a", "-c:v", "copy"] + aac)
            else:
                measured = None
                if mix["norm"]:  # pass 1: measure the loudness of the mixed sound
                    job["cur"] = "measuring the loudness of the sound"
                    ins, fc = mix_graph(mix)
                    script = p.path("tmp", "mix_graph.txt")
                    with open(script, "w", encoding="utf-8") as f:
                        f.write(fc)
                    self.ffmpeg(src + ins + ["-/filter_complex", script, "-map", "[a]", "-f", "null", "-"], level="info")
                    with open(p.path("tmp", "export.log"), encoding="utf-8", errors="replace") as f:
                        found = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", f.read())
                    measured = json.loads(found[-1]) if found else None
                    if not measured or not all(math.isfinite(float(measured[k])) for k in
                                               ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")):
                        mix = dict(mix, norm=False)  # silent film: nothing to normalise
                        measured = None
                job["cur"] = "mixing the sound"
                ins, fc = mix_graph(mix, measured)
                script = p.path("tmp", "mix_graph.txt")
                with open(script, "w", encoding="utf-8") as f:
                    f.write(fc)
                self.ffmpeg(src + ins + ["-/filter_complex", script, "-map", "0:v", "-map", "[a]", "-c:v", "copy"] + aac)
            os.replace(tmp, self.out)
            keep = {s["key"] + ".mp4" for s in self.segs}  # the cache keeps this film's segments only
            for fn in os.listdir(p.path("export_cache")):
                if fn.endswith(".mp4") and fn not in keep:
                    try:
                        os.remove(p.path("export_cache", fn))
                    except OSError:
                        pass
            for fn in os.listdir(p.path("export_cache", "luts")):  # colour tables: 1 MB each, quickly made again
                try:
                    os.remove(p.path("export_cache", "luts", fn))
                except OSError:
                    pass
            for fn in os.listdir(p.path("export_cache", "frames")):  # card frames: their segments are made
                shutil.rmtree(p.path("export_cache", "frames", fn), ignore_errors=True)
            job.update(running=False, phase="done", progress=1.0, out=self.out, name=os.path.basename(self.out),
                       size=os.path.getsize(self.out), took=time.time() - job["started"], length=total)
            print(f"Export done: {self.out}", flush=True)
        except Cancelled:
            job.update(running=False, phase="stopped", error="Export stopped. Segments already made are kept for next time.")
        except Exception as e:
            msg = str(e).strip()[-400:]
            if self.st["exp_encoder"] == "qsv" and job["phase"] == "render" and "not found" not in msg:
                msg += " (Intel Quick Sync failed: try the CPU encoder in the export settings.)"
            job.update(running=False, phase="failed", error=f"Export failed on {job.get('cur')}: {msg}")
            print("Export failed:", msg, flush=True)
        finally:
            for fn in os.listdir(p.path("export_cache")):  # half-made segments of a stopped or failed export
                if fn.endswith(".tmp.mp4"):
                    try:
                        os.remove(p.path("export_cache", fn))
                    except OSError:
                        pass
            if os.path.exists(self.out[:-4] + ".tmp.mp4"):
                try:
                    os.remove(self.out[:-4] + ".tmp.mp4")
                except OSError:
                    pass
            if not was_paused:
                worker.set_paused(False)


def export_plan(app, b):
    """Step 1 of an export: which text images and card frames the page must draw and upload."""
    p = app.p
    segs, st, (W, H, fps), items, tops = plan_segments(p, b["plan"], b.get("tops") or [])
    sound_mix(p, b.get("music") or [], items, fps, tops)  # a missing song stops the export here, before any drawing
    ovl = {o["name"]: o for it in items + tops if it["kind"] == "clip" for o in it["ovl"]}
    cardn = {it["ck"]: (i, it["n"], False) for i, it in enumerate(items) if it["kind"] == "card"}
    cardn.update({x["ck"]: (x["ti"], x["n"], True) for x in tops if x["kind"] == "card"})
    grades = {it["lut"]: it["gr"] for it in items + tops if it["kind"] == "clip" and it["lut"]}
    overlays, cards, luts, allowed = {}, {}, {}, set()
    for s in segs:
        if os.path.exists(seg_file(p, s)):
            continue
        for sp in seg_spans(s):
            if sp["kind"] == "clip":
                if sp["lut"] and not os.path.exists(lut_file(p, sp["lut"])):
                    luts[sp["lut"]] = dict(name=sp["lut"], gr=grades[sp["lut"]])
                for o in sp["ovl"]:
                    if not os.path.exists(overlay_file(p, o["name"])):
                        x = ovl[o["name"]]
                        overlays[o["name"]] = dict(name=o["name"], l1=x["l1"], l2=x["l2"], pos=x["pos"], lift=x["lift"])
            elif not frames_complete(p, sp["ck"], cardn[sp["ck"]][1]):
                i, nf, top = cardn[sp["ck"]]  # i: its place in the plan, or (top) in the list of clips on top
                cards[sp["ck"]] = dict(key=sp["ck"], i=i, frames=nf, top=top)
    allowed = set(overlays) | set(cards) | set(luts)
    with p.lock:
        p.export_allowed = allowed
    return dict(W=W, H=H, fps=fps, lut_n=LUT_N, luts=list(luts.values()), overlays=list(overlays.values()), cards=list(cards.values()), n=len(segs),
                cached=sum(os.path.exists(seg_file(p, s)) for s in segs), length=sum(s["dur"] for s in segs))


def export_asset(p, q, data):
    """A text image (caption, text over a clip), one card frame, or a colour table (LUT_N^3 x RGB, 16 bits,
    red changing fastest), made by the page."""
    kind, name = q.get("type", [""])[0], q.get("name", [""])[0]
    if not re.fullmatch(r"[0-9a-f]{16}", name) or name not in p.export_allowed:
        raise ValueError("unexpected export image")
    if kind == "lut":
        a = array.array("H")
        if len(data) != LUT_N ** 3 * 6 or a.itemsize != 2:
            raise ValueError("bad colour table")
        a.frombytes(data)
        if sys.byteorder == "big":
            a.byteswap()
        fn = lut_file(p, name)
        data = (f"LUT_3D_SIZE {LUT_N}\n" + "".join(
            f"{a[i] / 65535:.5f} {a[i + 1] / 65535:.5f} {a[i + 2] / 65535:.5f}\n" for i in range(0, len(a), 3))).encode()
    elif kind == "overlay":
        fn = overlay_file(p, name)
    elif kind == "frame":
        n = int(q.get("n", ["-1"])[0])
        if not 0 <= n < 100000:
            raise ValueError("bad frame number")
        os.makedirs(frames_dir(p, name), exist_ok=True)
        fn = os.path.join(frames_dir(p, name), f"f_{n:05d}.jpg")
    else:
        raise ValueError("unknown export image")
    with open(fn + ".tmp", "wb") as f:
        f.write(data)
    patiently(lambda: os.replace(fn + ".tmp", fn))


def export_start(app, b):
    p = app.p
    if p.export_job.get("running"):
        raise ValueError("An export is already running.")
    segs, st, dims, items, tops = plan_segments(p, b["plan"], b.get("tops") or [])
    cardn = {it["ck"]: it["n"] for it in items + tops if it["kind"] == "card"}
    for s in segs:  # everything drawn by the page must be there
        if os.path.exists(seg_file(p, s)):
            continue
        for sp in seg_spans(s):
            if sp["kind"] == "card" and not frames_complete(p, sp["ck"], cardn[sp["ck"]]):
                raise ValueError("A card's frames are missing: start the export again.")
            if sp["kind"] == "clip" and any(not os.path.exists(overlay_file(p, o["name"])) for o in sp["ovl"]):
                raise ValueError("A text image is missing: start the export again.")
            if sp["kind"] == "clip" and sp["lut"] and not os.path.exists(lut_file(p, sp["lut"])):
                raise ValueError("A colour table is missing: start the export again.")
    mix = sound_mix(p, b.get("music") or [], items, dims[2], tops)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(b.get("name") or "film")).strip(" .") or "film"
    out = p.path("exports", name + ".mp4")
    app.exporter = Exporter(app, segs, st, dims, out, mix)
    app.exporter.start()
    return {"ok": True, "out": out}


# --------------------------------------------------------------------------- #
# App: the open project and its worker
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, jobs):
        self.p, self.worker, self.jobs, self.exporter = None, None, jobs, None

    def open(self, path, create):
        path = os.path.abspath(path.strip())
        if create:
            if os.path.isdir(path) and os.listdir(path) and not is_project(path):
                raise ValueError("That folder already has files in it. Pick a new or empty folder for the project.")
            os.makedirs(path, exist_ok=True)
        elif not is_project(path):
            raise ValueError("There is no tripcut project in that folder.")
        if self.p and os.path.normcase(self.p.pdir) == os.path.normcase(path):
            self.close()  # reopening the same project: release our own lock first
        p = Project(path)  # raises if another tripcut has it open; the current one stays open
        self.close()
        self.p = p
        self.worker = Worker(self.p)
        self.worker.start()
        remember_project(path)
        self.rescan()

    def close(self):
        if self.exporter:
            self.exporter.stop()
            self.exporter = None
        if self.worker:
            self.worker.stop()
        if self.p:
            self.p.lockfile.close()  # releases the project lock
        self.p = self.worker = None

    def rescan(self):
        p, w = self.p, self.worker

        def go():
            scan(p, self.jobs)
            w.poke()
        threading.Thread(target=go, daemon=True).start()

    def state(self):
        rec = [dict(path=x, name=os.path.basename(x.rstrip("\\/")) or x, exists=is_project(x))
               for x in recent_projects()]
        p = self.p
        if not p:
            return dict(project=None, recent=rec)
        with p.lock:
            counts = {}
            for k in p.lib["clips"]:
                n = k.split("/", 1)[0]
                counts[n] = counts.get(n, 0) + 1
            folders = [dict(f, online=os.path.isdir(f["path"]), count=counts.get(f["name"], 0))
                       for f in p.proj["folders"]]
            return dict(recent=rec, project=dict(path=p.pdir, name=os.path.basename(p.pdir), gps=p.gps_meta, notice=p.notice,
                                                 folders=folders, settings=dict(p.proj["settings"])))


def browse(path, ext=""):
    """Folders inside `path` for the page's folder picker ('' = list of drives);
    with ext (e.g. '.gpx'), also the files with that extension."""
    path = (path or "").strip()
    if not path:
        if os.name == "nt":
            drives = os.listdrives() if hasattr(os, "listdrives") else \
                [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
            return dict(path="", parent=None, sep=os.sep, videos=0, files=[],
                        dirs=[dict(name=d, path=d, project=False) for d in drives])
        path = "/"
    path = os.path.abspath(path)
    dirs, videos, files = [], 0, []
    with os.scandir(path) as it:
        for e in it:
            try:
                if e.is_dir():
                    if e.name.startswith((".", "$")) or e.name == "System Volume Information":
                        continue
                    if getattr(e.stat(), "st_file_attributes", 0) & 2:  # hidden on Windows
                        continue
                    dirs.append(dict(name=e.name, path=e.path, project=is_project(e.path)))
                elif os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                    videos += 1
                elif ext and e.name.lower().endswith(ext.lower()):
                    files.append(dict(name=e.name, path=e.path, size=e.stat().st_size))
            except OSError:
                continue
    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda d: d["name"].lower())
    parent = os.path.dirname(path)
    if parent == path:
        parent = "" if os.name == "nt" else None
    return dict(path=path, parent=parent, sep=os.sep, dirs=dirs, videos=videos, files=files, project=is_project(path))


def tidy_view(v):
    """The view you framed for a map card (its zoom starts there, or it stays there): the middle of the picture and its zoom level (web map levels, for a
    picture 1280 wide). None = not chosen."""
    if not v:
        return None
    lat, lon, z = float(v["lat"]), float(v["lon"]), float(v["z"])
    if not (-85 <= lat <= 85 and -180 <= lon <= 180 and 0 <= z <= 20):
        raise ValueError("That view is off the map.")
    return {"lat": round(lat, 6), "lon": round(lon, 6), "z": round(z, 3)}


def tidy_card(c):
    """A map card as stored: its moment (t, UTC seconds; auto = follow the end of the
    selection before it in the film), optional text, length and look ('' = project default).
    A title card (type 'title'): a title and a subtitle on black; t only places it in date order."""
    dur = float(c.get("dur") or 0)
    if c.get("type") == "title":
        if not 1 <= (dur or 4) <= 30:
            raise ValueError("A title card lasts 1 to 30 seconds.")
        return dict(id=str(c["id"]), type="title", t=float(c["t"]), text=str(c.get("text", ""))[:200].strip(),
                    sub=str(c.get("sub", "") or "")[:200].strip(), dur=dur or 4.0, tr=tidy_tr(c.get("tr")),
                    created=c.get("created") or time.time())
    if dur and not 1 <= dur <= 30:
        raise ValueError("A map card lasts 1 to 30 seconds.")
    if c.get("anim", "") not in ("",) + MAP_ANIMS or c.get("zoom", "") not in ("",) + MAP_ZOOMS:
        raise ValueError("unknown map card animation or zoom")
    def point(a, b):  # a position you picked on the map (None = worked out by the page)
        lat, lon = c.get(a), c.get(b)
        if lat is None or lon is None:
            return None, None
        lat, lon = float(lat), float(lon)
        if not (-85 <= lat <= 85 and -180 <= lon <= 180):
            raise ValueError("That position is off the map.")
        return round(lat, 6), round(lon, 6)
    (lat, lon), (lat0, lon0) = point("lat", "lon"), point("lat0", "lon0")  # the end (or the only position), the start
    def moment(k):  # the same, picked on the track: when you were there (UTC s); the card follows the track
        v = None if c.get(k) is None else float(c[k])
        if v is not None and not 0 <= v < 1e11:  # (also refuses nan)
            raise ValueError("That is not a date.")
        return v
    return dict(id=str(c["id"]), t=float(c["t"]), auto=bool(c.get("auto")), text=str(c.get("text", ""))[:200].strip(),
                dur=dur, anim=c.get("anim", ""), zoom=c.get("zoom", ""), view=tidy_view(c.get("view")), lat=lat, lon=lon, lat0=lat0, lon0=lon0,
                t0=moment("t0"), t1=moment("t1"), tr=tidy_tr(c.get("tr")),
                over=tidy_over(c.get("over")),  # on top of a selection, like a clip
                created=c.get("created") or time.time())


def handle_cards(p, b):
    """Map cards: add / update / delete. Caller holds the lock."""
    act, cards = b["action"], p.sel["cards"]
    if act == "delete":
        p.sel["cards"] = [c for c in cards if c["id"] != b["id"]]
        p.sel["order"] = [i for i in p.sel["order"] if i != b["id"]]
        return {"ok": True}
    if act == "add":
        prefix = "ttl" if b["card"].get("type") == "title" else "map"
        card = tidy_card({**b["card"], "id": b["card"].get("id") or prefix + os.urandom(4).hex()})
        p.sel["cards"] = [c for c in cards if c["id"] != card["id"]] + [card]
    elif act == "update":
        old = next((c for c in cards if c["id"] == b["id"]), None)
        if not old:
            raise ValueError("That map card no longer exists.")
        card = tidy_card({**old, **b["fields"], "id": old["id"]})
        if card.get("over") and "over" in b["fields"]:
            host = next((m for m in p.sel["marks"] if m["id"] == card["over"]["host"]), None)
            if not host:
                raise ValueError("The selection to put it on no longer exists.")
            if host.get("over"):
                raise ValueError("A clip on top cannot have another one on top of it.")
        p.sel["cards"] = [card if c["id"] == old["id"] else c for c in cards]
    else:
        raise ValueError("unknown action")
    return {"ok": True, "card": card}


def music_file(p, name):
    """The path of a song in the project's music folder (only plain names of music files there)."""
    name = os.path.basename(str(name or ""))
    fn = p.path("music", name)
    if not name or os.path.splitext(name)[1].lower() not in MUSIC_EXT or not os.path.isfile(fn):
        raise ValueError(f'"{name}" is not in the music folder.')
    return fn


def music_dur(p, name):
    fn = music_file(p, name)
    st = os.stat(fn)
    got = p.music_info.get(name)
    if got and got[:2] == (st.st_size, st.st_mtime):
        return got[2]
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", fn],
                       capture_output=True, text=True, creationflags=LOW_PRIORITY)
    try:
        dur = float(r.stdout.strip())
    except ValueError:
        dur = 0.0
    p.music_info[name] = (st.st_size, st.st_mtime, dur)
    return dur


def music_files(p):
    """The songs in <project>/music, with their length (s); unreadable files get 0."""
    out = []
    for e in sorted(os.scandir(p.path("music")), key=lambda e: e.name.lower()):
        if e.is_file() and os.path.splitext(e.name)[1].lower() in MUSIC_EXT:
            out.append(dict(name=e.name, size=e.stat().st_size, dur=round(music_dur(p, e.name), 3)))
    return dict(dir=p.path("music"), files=out)


def music_peaks(p, name):
    """A song's loudness, 10 values per second (0..1), for its waveform in the Timeline. Cached in waves/."""
    fn = music_file(p, name)
    st = os.stat(fn)
    cache = p.path("waves", "m_" + sha16([name, st.st_size, st.st_mtime]) + ".json")
    got = load_json(cache, None)
    if got:
        return got
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", fn, "-ac", "1", "-ar", "1000", "-f", "s16le", "-"],
                       capture_output=True, creationflags=LOW_PRIORITY)
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    pk = [round(max(max(a[i:i + 100]), -min(a[i:i + 100])) / 32768, 3) for i in range(0, len(a), 100)]
    got = dict(rate=10, peaks=pk)
    save_json(cache, got)
    return got


def tidy_music(p, m):
    """A song in the film: file (in the music folder), at: the id of the piece it starts at, shift: s after that
    piece's start, skip: s into the song where it starts playing, len: how long it plays (0 = until the song
    ends or the next song takes over), vol: 0-2."""
    music_file(p, m.get("file"))
    f = lambda k, lo, hi, d=0.0: max(lo, min(hi, float(m.get(k) if m.get(k) is not None else d)))
    return dict(id=str(m.get("id") or "mus" + os.urandom(4).hex()), file=os.path.basename(m["file"]),
                at=str(m.get("at") or ""), shift=round(f("shift", -36000, 36000), 3), skip=round(f("skip", 0, 36000), 3),
                len=round(f("len", 0, 36000), 3), vol=round(f("vol", 0, 2, 1.0), 3), created=m.get("created") or time.time())


def handle_music(p, b):
    """Songs in the film: add / update / delete. Caller holds the lock."""
    act, mus = b["action"], p.sel["music"]
    if act == "delete":
        p.sel["music"] = [x for x in mus if x["id"] != b["id"]]
        return {"ok": True}
    if act == "add":
        x = tidy_music(p, b["music"])
        p.sel["music"] = [y for y in mus if y["id"] != x["id"]] + [x]
    elif act == "update":
        old = next((y for y in mus if y["id"] == b["id"]), None)
        if not old:
            raise ValueError("That song is no longer in the film.")
        x = tidy_music(p, {**old, **b["fields"], "id": old["id"], "created": old.get("created")})
        p.sel["music"] = [x if y["id"] == old["id"] else y for y in mus]
    else:
        raise ValueError("unknown action")
    return {"ok": True, "music": x}


def caption_fields(m):
    c = m.get("caption")
    if c not in (None, True, False):
        raise ValueError("caption must be on, off or automatic")
    return c, str(m.get("ctext", "") or "")[:200].strip()


def handle_selection(p, path, b):
    """Marks (stars and in/out ranges) and the seen / junk flags. Caller holds the lock."""
    if path == "/api/clipflag":
        g = p.by_id[b["id"]]
        if b["field"] not in ("seen", "junk"):
            raise ValueError("unknown flag")
        if b["value"]:
            p.sel[b["field"]][g["key"]] = True
        else:
            p.sel[b["field"]].pop(g["key"], None)
        return {"ok": True}
    def span(g, t_in, t_out):
        t_in, t_out = max(0.0, float(t_in)), float(t_out)
        if g["dur"] > 0:
            t_out = min(g["dur"], t_out)
        if t_out <= t_in:
            raise ValueError("The out point must be after the in point.")
        return t_in, t_out

    def tidy(m):
        name = str(m.get("name", ""))[:200].strip()
        rating = int(m.get("rating", 0) or 0)
        if not 0 <= rating <= 5:
            raise ValueError("A rating goes from 0 to 5.")
        return name, rating

    act = b["action"]
    if act == "updates":  # several at once: all of them or none
        before = json.loads(json.dumps(p.sel["marks"]))
        try:
            return {"ok": True, "marks": [handle_selection(p, path, {"action": "update", "id": u["id"], "fields": u["fields"]})["mark"]
                                          for u in b["updates"]]}
        except Exception:
            p.sel["marks"] = before
            raise
    if act == "delete":
        p.sel["marks"] = [m for m in p.sel["marks"] if m["id"] != b["id"]]
        p.sel["order"] = [i for i in p.sel["order"] if i != b["id"]]
        return {"ok": True}
    if act == "order":  # film order for pass 2 ([] = by date)
        known = {m["id"] for m in p.sel["marks"]} | {c["id"] for c in p.sel["cards"]}
        p.sel["order"] = [str(i) for i in b["ids"] if i in known]
        return {"ok": True}
    if act == "update":  # change in/out, name or rating of a mark
        mark = next((m for m in p.sel["marks"] if m["id"] == b["id"]), None)
        if not mark or mark["clip"] not in p.by_key:
            raise ValueError("That selection no longer exists.")
        f = b["fields"]
        mark["in"], mark["out"] = span(p.by_key[mark["clip"]], f.get("in", mark["in"]), f.get("out", mark["out"]))
        mark["name"], mark["rating"] = tidy({**mark, **{k: f[k] for k in ("name", "rating") if k in f}})
        mark["caption"], mark["ctext"] = caption_fields({**mark, **f})
        if "tx" in f:
            mark["tx"] = tidy_tx(f["tx"])
        if "tr" in f:
            mark["tr"] = tidy_tr(f["tr"])
        if "snd" in f or "vol" in f:
            mark["snd"], mark["vol"] = tidy_snd({"snd": mark.get("snd"), "vol": mark.get("vol"), **f})
        if "spd" in f:
            mark["spd"] = tidy_spd(f["spd"])
        if "gr" in f:
            mark["gr"] = tidy_gr(f["gr"])
        if "stab" in f:
            mark["stab"] = tidy_stab(f["stab"])
        if "over" in f:
            o = tidy_over(f["over"])
            if o:
                host = next((m for m in p.sel["marks"] if m["id"] == o["host"]), None)
                if not host or host is mark:
                    raise ValueError("The selection to put it on no longer exists.")
                if host.get("over") or any((m.get("over") or {}).get("host") == mark["id"] for m in p.sel["marks"] + p.sel["cards"]):
                    raise ValueError("A clip on top cannot have another one on top of it.")
            mark["over"] = o
        return {"ok": True, "mark": mark_view(mark)}
    if act != "add":
        raise ValueError("unknown action")
    m = b["mark"]
    g = p.by_id[m["clip"]]
    if m["kind"] not in ("star", "range"):
        raise ValueError("unknown mark kind")
    t_in, t_out = span(g, m["in"], m["out"])
    name, rating = tidy(m)
    caption, ctext = caption_fields(m)
    snd, vol = tidy_snd(m)
    mark = {"id": str(m.get("id") or os.urandom(5).hex()), "clip": g["key"], "kind": m["kind"],
            "t": float(m.get("t", t_in)), "in": t_in, "out": t_out, "name": name, "rating": rating,
            "caption": caption, "ctext": ctext, "tx": tidy_tx(m.get("tx")), "tr": tidy_tr(m.get("tr")),
            "snd": snd, "vol": vol, "spd": tidy_spd(m.get("spd")), "over": tidy_over(m.get("over")),
            "gr": tidy_gr(m.get("gr")), "stab": tidy_stab(m.get("stab")), "created": time.time()}
    p.sel["marks"] = [x for x in p.sel["marks"] if x["id"] != mark["id"]] + [mark]
    return {"ok": True, "mark": mark_view(mark)}


def clock_state(p, dev):
    """The date corrections of one camera (offset, clock changes, single clips), to undo a change."""
    return dict(offset=p.proj["offsets"].get(dev), steps=[dict(s) for s in p.proj["steps"].get(dev, [])], overrides={
        k: t for k, t in p.proj["overrides"].items() if p.lib["clips"].get(k, {}).get("device") == dev})


def handle_post(app, path, b):
    if path == "/api/open":
        app.open(b["path"], bool(b.get("create")))
        return {"ok": True}
    if path == "/api/close":
        app.close()
        return {"ok": True}
    p = app.p
    if not p:
        raise ValueError("no project open")
    if path == "/api/jobs":
        app.worker.set_paused(bool(b.get("paused")))
        return {"ok": True}
    if path == "/api/prioritize":
        app.worker.prioritize(b["id"])
        return {"ok": True}
    if path == "/api/together":  # several changes to selections, cards and songs as one: all of them or none
        with p.lock:
            before = json.loads(json.dumps(p.sel))
            try:
                out = []
                for s in b["steps"]:
                    out.append(handle_cards(p, s) if s["path"] == "/api/cards" else handle_music(p, s) if s["path"] == "/api/music"
                               else handle_selection(p, "/api/marks", s))
                p.save("selections.json", p.sel)
            except Exception:
                p.sel = before
                raise
            p.auto_version()
        app.worker.poke()
        return {"ok": True, "results": out}
    if path in ("/api/marks", "/api/clipflag", "/api/cards", "/api/music"):
        with p.lock:
            res = handle_cards(p, b) if path == "/api/cards" else handle_music(p, b) if path == "/api/music" \
                else handle_selection(p, path, b)
            p.save("selections.json", p.sel)
            p.auto_version()
        app.worker.poke()  # (a selection to stabilize)
        return res
    if path == "/api/versions":
        with p.lock:
            res = handle_versions(p, b)
        app.worker.poke()
        return res
    if path == "/api/versions/reveal":
        if os.name == "nt":
            subprocess.Popen(["explorer", p.path("versions")])
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", p.path("versions")])
        return {"ok": True}
    if path == "/api/music/reveal":  # open the music folder, to put songs in it
        os.makedirs(p.path("music"), exist_ok=True)
        if os.name == "nt":
            subprocess.Popen(["explorer", p.path("music")])
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", p.path("music")])
        return {"ok": True}
    if path == "/api/export/plan":
        return export_plan(app, b)
    if path == "/api/export/start":
        return export_start(app, b)
    if path == "/api/export/stop":
        if app.exporter:
            app.exporter.stop()
        return {"ok": True}
    if path == "/api/export/reveal":  # show the finished film in Explorer / Finder
        out = p.export_job.get("out")
        if not out or not os.path.exists(out):
            raise ValueError("No exported film to show.")
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", out])
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", os.path.dirname(out)])
        return {"ok": True}
    if path == "/api/gps":
        if b.get("action") == "import":
            fn = os.path.abspath(str(b.get("path", "")).strip())
            if not os.path.isfile(fn):
                raise ValueError("Not a file: " + fn)
            with p.lock:
                if p.gps_job["running"]:
                    raise ValueError("A GPX file is already being read.")
                p.gps_job.update(running=True, progress=0.0, error=None, name=os.path.basename(fn))
            threading.Thread(target=import_gpx, args=(p, fn), daemon=True).start()
        elif b.get("action") == "remove":
            with p.lock:
                p.gps_meta = None
                p.version += 1
                if os.path.isfile(p.path("gps.json")):
                    os.remove(p.path("gps.json"))
        else:
            raise ValueError("unknown action")
        return {"ok": True}
    rescan, undo = False, None
    with p.lock:
        P = p.proj
        if path == "/api/project":
            for k in ("trip_start", "trip_end"):
                v = b.get(k, "").strip()
                if v:
                    datetime.strptime(v, "%Y-%m-%d")
                P[k] = v
            P["tz"] = float(b.get("tz", 0))
        elif path == "/api/fix":
            g = p.by_id[b["id"]]
            true_t = float(b["t"])  # when the clip really starts (UTC seconds)
            if not 0 < true_t < time.time() + 2 * 86400:
                raise ValueError("That date is not possible: it is in the future or before 1970.")
            dev = g["c"]["device"]
            undo = clock_state(p, dev)
            if b["scope"] == "device":
                P["offsets"][dev] = P["offsets"].get(dev, 0) + true_t - g["c"]["raw"] - clock_offset(P, dev, g["c"])
                for r in [r for r in P["overrides"] if p.lib["clips"].get(r, {}).get("device") == dev]:
                    del P["overrides"][r]
            elif b["scope"] == "after":  # the clock changed at clip "from": it and all later clips move
                f = p.by_id[b.get("from") or b["id"]]
                if f["c"]["device"] != dev or not is_after(g["c"], f["c"]):
                    raise ValueError("The change must start at this clip or an earlier one of the same camera.")
                add = true_t - g["c"]["raw"] - clock_offset(P, dev, g["c"])
                steps = P["steps"].setdefault(dev, [])
                st = next((s for s in steps if s["clip"] == f["key"]), None)
                if st is None:
                    st = dict(clip=f["key"], num=f["c"].get("num"), raw=f["c"]["raw"], add=0)
                    steps.append(st)
                st["add"] += add
                P["steps"][dev] = [s for s in steps if abs(s["add"]) >= 1]
                P["overrides"].pop(g["key"], None)  # other clips dated one by one keep their date
            elif b["scope"] == "clip":
                P["overrides"][g["key"]] = true_t
            else:
                raise ValueError("unknown scope")
        elif path == "/api/reset":
            if "clip" in b:  # one clip back to its camera's date
                g = p.by_id[b["clip"]]
                undo = clock_state(p, g["c"]["device"])
                P["overrides"].pop(g["key"], None)
            elif "step" in b:  # forget one clock change
                dev = b["device"]
                undo = clock_state(p, dev)
                P["steps"][dev] = [s for s in P["steps"].get(dev, []) if s["clip"] != b["step"]]
            else:  # the whole camera; with "to": back to an earlier state (undo)
                dev, to = b["device"], b.get("to") or {}
                undo = clock_state(p, dev)
                P["offsets"].pop(dev, None)
                P["steps"].pop(dev, None)
                for r in undo["overrides"]:
                    del P["overrides"][r]
                if to.get("offset") is not None:
                    P["offsets"][dev] = float(to["offset"])
                if to.get("steps"):
                    P["steps"][dev] = [dict(clip=str(s["clip"]), num=s.get("num"), raw=float(s["raw"]), add=float(s["add"]))
                                       for s in to["steps"]]
                P["overrides"].update({k: float(v) for k, v in (to.get("overrides") or {}).items() if k in p.lib["clips"]})
        elif path == "/api/folders":
            F, act = P["folders"], b["action"]
            if act == "remove":
                P["folders"] = [f for f in F if f["name"] != b["name"]]
            elif act in ("add", "repoint"):
                fp = os.path.abspath(b["path"].strip())
                if not os.path.isdir(fp):
                    raise ValueError("Not a folder: " + fp)
                if act == "repoint" and not p.folder(b["name"]):
                    raise ValueError("unknown folder " + b["name"])
                a_ = os.path.normcase(fp).rstrip("\\/")
                for f in F:
                    if act == "repoint" and f["name"] == b["name"]:
                        continue
                    b_ = os.path.normcase(f["path"]).rstrip("\\/")
                    if a_ == b_ or a_.startswith(b_ + os.sep) or b_.startswith(a_ + os.sep):
                        raise ValueError(f'This overlaps with the footage folder "{f["name"]}" ({f["path"]}).')
                if act == "add":
                    name = re.sub(r"[^\w\- ]+", "_", b.get("name") or os.path.basename(a_)).strip() or "footage"
                    base, i = name, 2
                    while any(f["name"].lower() == name.lower() for f in F):
                        name, i = f"{base}_{i}", i + 1
                    F.append(dict(name=name, path=fp))
                else:
                    p.folder(b["name"])["path"] = fp
            else:
                raise ValueError("unknown action")
            rescan = True
        elif path == "/api/settings":
            s = P["settings"]
            if "proxy_height" in b:
                if int(b["proxy_height"]) not in PROXY_HEIGHTS:
                    raise ValueError("bad proxy resolution")
                s["proxy_height"] = int(b["proxy_height"])
            if "encoder" in b:
                if b["encoder"] not in ("auto", "cpu"):
                    raise ValueError("bad encoder")
                s["encoder"] = b["encoder"]
            for k in ("star_before", "star_after"):
                if k in b:
                    v = float(b[k])
                    if not 0 <= v <= 60:
                        raise ValueError("The star range must be between 0 and 60 seconds.")
                    s[k] = v
            for k in ("map_anim", "map_new"):
                if k in b:
                    if b[k] not in MAP_ANIMS:
                        raise ValueError("unknown map animation")
                    s[k] = b[k]
            if "map_zoom" in b:
                if b["map_zoom"] not in MAP_ZOOMS:
                    raise ValueError("unknown map zoom")
                s["map_zoom"] = b["map_zoom"]
            if "map_view" in b:
                s["map_view"] = tidy_view(b["map_view"])
            if "map_dur" in b:
                v = float(b["map_dur"])
                if not 1 <= v <= 30:
                    raise ValueError("A map card lasts 1 to 30 seconds.")
                s["map_dur"] = v
            for k in ("map_from", "map_to"):
                if k in b:
                    v = str(b[k]).strip()
                    if v:
                        datetime.strptime(v, "%Y-%m-%d")
                    s[k] = v
            allowed = dict(exp_res=tuple(EXPORT_RES), exp_fps=EXPORT_FPS, exp_codec=("h264", "h265"),
                           exp_quality=tuple(EXPORT_Q), exp_encoder=("cpu", "qsv"), exp_vertical=("blur", "bars", "crop"))
            for k, ok in allowed.items():
                if k in b:
                    v = int(b[k]) if k in ("exp_res", "exp_fps") else b[k]
                    if v not in ok:
                        raise ValueError(f"bad export setting {k}")
                    s[k] = v
            if "gr_look" in b:
                if b["gr_look"] not in GR_LOOKS:
                    raise ValueError("unknown film look")
                s["gr_look"] = b["gr_look"]
            if "gr_str" in b:
                s["gr_str"] = max(0, min(100, int(b["gr_str"])))
            if "gr_on" in b:
                s["gr_on"] = bool(b["gr_on"])
            if "gr_cams" in b:
                s["gr_cams"] = {str(d)[:80]: dict(v=grade_nums(c["v"]), k=max(0, min(100, int(c.get("k", 100)))), n=int(c.get("n") or 0),
                                                  days=int(c.get("days") or 0), ref=str(c.get("ref") or "")[:80])
                                for d, c in list(dict(b["gr_cams"]).items())[:30]}
            if "st_font" in b:
                if b["st_font"] not in FONTS:
                    raise ValueError("unknown font")
                s["st_font"] = b["st_font"]
            for k in ("st_color", "st_sub", "st_box"):
                if k in b:
                    if not re.fullmatch(r"#[0-9a-fA-F]{6}", str(b[k])):
                        raise ValueError("A colour looks like #rrggbb.")
                    s[k] = str(b[k]).lower()
            if "tr_type" in b:
                if b["tr_type"] not in TR_TYPES:
                    raise ValueError("unknown transition")
                s["tr_type"] = b["tr_type"]
            if "snd_def" in b:
                if b["snd_def"] not in ("feature", "bg"):
                    raise ValueError("The default sound is Feature or Background.")
                s["snd_def"] = b["snd_def"]
            if "mus_norm" in b:
                s["mus_norm"] = bool(b["mus_norm"])
            for k, lo, hi in (("st_size", 0.5, 2.0), ("st_boxa", 0.0, 1.0), ("tr_dur", 0.1, 5.0),
                              ("fade_in", 0.0, 10.0), ("fade_out", 0.0, 10.0), ("snd_fade", 0.0, 2.0),
                              ("snd_bg", 0.0, 1.0), ("mus_vol", 0.0, 2.0), ("mus_duck", 0.0, 1.0),
                              ("mus_ramp", 0.1, 3.0), ("mus_fade", 0.0, 10.0)):
                if k in b:
                    v = float(b[k])
                    if not lo <= v <= hi:
                        raise ValueError(f"{k} must be between {lo} and {hi}")
                    s[k] = round(v, 3)
            if "map_off" in b:
                days = sorted({str(d).strip() for d in b["map_off"]})[:5000]
                for d in days:
                    datetime.strptime(d, "%Y-%m-%d")
                s["map_off"] = days
        else:
            raise ValueError("unknown endpoint")
        p.save("project.json", P)
        p.auto_version()
    if rescan:
        app.rescan()
    app.worker.poke()
    return {"ok": True, "undo": undo}


# --------------------------------------------------------------------------- #
# Web server
# --------------------------------------------------------------------------- #
def make_handler(app, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}  # refuse DNS-rebinding tricks

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json", cache=False):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def send_file(self, fn, ctype, cache):
            """Serves byte ranges too, which the browser's video player needs."""
            size = os.path.getsize(fn)
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(fn, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                return self.send(403, b"forbidden", "text/plain")
            u = urlparse(self.path)
            path, q, p = u.path, parse_qs(u.query), app.p
            try:
                if path == "/":
                    self.send(200, PAGE.encode(), "text/html; charset=utf-8")
                elif path == "/api/state":
                    self.send(200, app.state())
                elif path == "/api/browse":
                    try:
                        self.send(200, browse(q.get("path", [""])[0], q.get("ext", [""])[0]))
                    except OSError as e:
                        self.send(200, {"error": f"Can't open that folder ({e.strerror or e})"})
                elif p is None:
                    self.send(409, {"error": "no project open"})
                elif path == "/api/library":
                    with p.lock:
                        view = build_view(p)
                    self.send(200, view)
                elif path == "/api/stab":  # the stabilization of a selection at strength k, for the preview
                    with p.lock:
                        m = next((m for m in p.sel["marks"] if m["id"] == q.get("id", [""])[0]), None)
                        g = p.by_key.get(m["clip"]) if m else None
                        a, b = (m["in"], m["out"]) if m else (0, 0)
                    k = tidy_stab(q.get("k", ["0"])[0])
                    fix = stab_fix(p, g, a, b, k) if g and k else None
                    if fix:
                        i, j = bisect.bisect_left(fix["t"], a - 0.3), bisect.bisect_right(fix["t"], b + 0.3)
                        self.send(200, dict(t=fix["t"][i:j], d=[round(x, 6) for y in fix["d"][i:j] for x in y], z=round(fix["z"], 5), weak=fix["weak"]))
                    else:
                        self.send(200, dict(wait=True, error=p.stab_bad.get((g["id"], a, b)) if g else "not found"))
                elif path == "/api/jobs":
                    st = app.worker.status()
                    w = q.get("watch", [""])[0]  # the player waits for this clip's proxy
                    if w:
                        with p.lock:
                            g = p.by_id.get(w)
                            st["watch"] = bool(g and p.asset(g, "proxy") == "ok")
                    st["gps"] = dict(p.gps_job)
                    st["export"] = dict(p.export_job)
                    self.send(200, st)
                elif path.startswith("/export/"):  # an exported film, to watch in the browser
                    fn = p.path("exports", os.path.basename(unquote(path[8:])))
                    if fn.endswith(".mp4") and os.path.isfile(fn):
                        self.send_file(fn, "video/mp4", cache=False)
                    else:
                        self.send(404, b"", "text/plain")
                elif path == "/api/versions":
                    with p.lock:
                        self.send(200, dict(list=list_versions(p), now=version_sig(version_content(p)), dir=p.path("versions"),
                                            error=p.ver_error))
                elif path == "/api/versions/file":  # a version as a download
                    try:
                        fn = version_path(p, q.get("file", [""])[0])
                    except ValueError:
                        return self.send(404, b"", "text/plain")
                    self.send_file(fn, "application/json", cache=False)
                elif path == "/api/music":
                    self.send(200, music_files(p))
                elif path == "/api/music/peaks":
                    try:
                        self.send(200, music_peaks(p, q.get("name", [""])[0]), cache=True)
                    except ValueError as e:
                        self.send(200, {"error": str(e)})
                elif path.startswith("/music/"):  # a song, for the film preview
                    try:
                        fn = music_file(p, unquote(path[7:]))
                    except ValueError:
                        return self.send(404, b"", "text/plain")
                    self.send_file(fn, MUSIC_TYPES[os.path.splitext(fn)[1].lower()], cache=False)
                elif path == "/api/gps":
                    if os.path.isfile(p.path("gps.json")):
                        self.send_file(p.path("gps.json"), "application/json", cache=False)
                    else:
                        self.send(404, {"error": "no GPS track imported"})
                elif path.startswith("/tile/"):
                    m = re.match(r"^/tile/(\w+)/(\d+)/(\d+)/(\d+)\.png$", path)
                    code, data = get_tile(p, m.group(1), *map(int, m.group(2, 3, 4))) if m else (404, None)
                    if data:
                        self.send(200, data, "image/png", cache=True)
                    else:
                        self.send(code, b"", "text/plain")
                elif path.startswith("/thumb/"):
                    data = make_thumb(p, path[7:].split(".")[0])
                    if data:
                        self.send(200, data, "image/jpeg", cache=True)
                    else:
                        self.send(404, b"", "text/plain")
                else:
                    m = re.match(r"^/(strip|wave|proxy)/([0-9a-f]{12})\.(jpg|png|mp4)$", path)
                    fn = m and p.path({"strip": "strips", "wave": "waves", "proxy": "proxies"}[m.group(1)],
                                      m.group(2) + "." + m.group(3))
                    if fn and os.path.isfile(fn):
                        ctype = {"jpg": "image/jpeg", "png": "image/png", "mp4": "video/mp4"}[m.group(3)]
                        self.send_file(fn, ctype, cache="v" in q)
                    else:
                        self.send(404, b"", "text/plain")
            except ConnectionError:
                pass  # the browser gave up on a request (e.g. video seek)

        def do_POST(self):
            u = urlparse(self.path)
            ctype = self.headers.get("Content-Type") or ""
            if self.headers.get("Host") in hosts and u.path == "/api/export/asset" and ctype in ("image/png", "image/jpeg", "application/octet-stream"):
                try:  # an image drawn by the page for the export (caption, map card frame)
                    n = int(self.headers.get("Content-Length", 0))
                    if not app.p or not 0 < n <= 40 << 20:
                        raise ValueError("bad export image")
                    export_asset(app.p, parse_qs(u.query), self.rfile.read(n))
                    return self.send(200, {"ok": True})
                except Exception as e:
                    return self.send(200, {"error": str(e)})
            if self.headers.get("Host") not in hosts or not ctype.startswith("application/json"):
                return self.send(403, b"forbidden", "text/plain")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
                res = handle_post(app, urlparse(self.path).path, body)
                self.send(200, res)
            except Exception as e:
                self.send(200, {"error": str(e)})
    return H


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>tripcut</title>
<style>
:root{color-scheme:dark;--bg:#14161a;--panel:#1d2026;--line:#2c313a;--fg:#e8eaee;--dim:#98a0ad;--warn:#ffb347;--star:#ffd04f;--range:#3fbf7f;--sel:#4f8cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,sans-serif}
[hidden]{display:none!important}
header{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line);padding:10px 20px;display:flex;gap:8px 18px;align-items:center;flex-wrap:wrap}
header h1{font-size:16px;margin:0}header .grow{flex:1}button.main{background:#2f62c4;border-color:#4f8cff}button.main:hover{background:#3a72de}
#gmenu{position:absolute;right:20px;top:calc(100% + 6px);z-index:40;width:min(430px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px;box-shadow:0 8px 30px #000a;font-size:13px}.gi{padding:8px 12px;border-radius:7px;cursor:pointer}.gi:hover{background:#2a3140}.gi b,.gi span{display:block}.gi span{color:var(--dim);font-size:12px}.gt{border-top:1px solid var(--line);margin-top:6px;padding:10px 12px 4px;line-height:2.2}.gt label{color:var(--dim);font-size:12px}
#jobs{font-size:12px;color:var(--dim);cursor:pointer}#jobsd{line-height:1.6;font-size:12px}#jobsd button{font-size:11px;padding:1px 8px;margin-left:6px}
input,select{background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 6px}
button{background:#2a3140;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer}button:hover{background:#344057}
button:disabled{opacity:.5;cursor:default}button.on{background:#2f5a3f;border-color:#3fbf7f}a{color:#8ab4ff}
kbd{display:inline-block;min-width:20px;padding:0 5px;border:1px solid #4a5160;border-bottom-width:2px;border-radius:4px;background:#262a33;font:12px ui-monospace,monospace;text-align:center;color:var(--fg)}
main{padding:16px 20px;max-width:1500px;margin:auto}
/* the Film screen fills the window: toolbar, selections (they scroll), the selected piece, timeline */
main.film{max-width:none;padding:10px 16px 8px}
#filmview{display:flex;flex-direction:column;gap:8px;height:calc(100vh - var(--hh,48px) - 18px);min-height:500px}#filmview .selbar{margin:0;gap:6px 10px}#filmbar select{width:92px}
#selview{flex:1;min-height:90px;overflow-y:auto;padding:3px}#selempty{padding:8px}#selempty:empty{display:none}
#filminfo{display:flex;gap:12px;align-items:flex-start;min-height:30px}#tlinfo{flex:1;min-width:0;line-height:28px}#filminfo .tlz{white-space:nowrap;margin-left:auto}
#filmview.notl #tlview,#filmview.notl .z{display:none}
.seg{display:inline-flex;margin-left:auto;border:1px solid var(--line);border-radius:6px;overflow:hidden}.seg button{border:0;border-radius:0}.seg button.on{background:#4f8cff;color:#fff}
#filmrows.pics{display:flex;flex-wrap:wrap;gap:8px}
.spic{position:relative;width:180px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:1px;cursor:pointer;overflow:hidden}.spic .pp,.spic canvas{display:block;width:176px;height:99px;border-radius:6px 6px 0 0;background:#0b0c0e no-repeat}
.spic.map{border-color:#4fb3ff}.spic.title{border-color:#c9a0ff}.spic.top{border-color:#ff7fbf}.spic.on{outline:2px solid var(--sel);outline-offset:1px}.spic.many{background:#24344f}
.spic .num,.spic .ic,.spic .st{position:absolute;background:#000b;border-radius:4px;padding:0 5px;font-size:11px;line-height:17px;pointer-events:none}.spic .num{left:5px;top:5px}.spic .ic{right:5px;top:5px}.spic .st{left:5px;top:81px;color:var(--star)}.spic .ic:empty,.spic .st:empty{display:none}
.spic .sname{width:100%;font-size:12px;padding:1px 5px}.spic .dim{font-size:11px;padding:0 6px 3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.spic.dropb{box-shadow:-4px 0 0 var(--sel)}.spic.dropa{box-shadow:4px 0 0 var(--sel)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:4px 16px 14px;margin-bottom:14px}
.panel table{border-collapse:collapse}.panel td{padding:4px 14px 4px 0}.panel label{margin-right:16px}
#hist{display:flex;align-items:flex-end;gap:1px;height:70px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px}
.bar{flex:1;background:#4f8cff;min-width:1px;cursor:pointer;border-radius:1px 1px 0 0}.bar.empty{background:#2c313a}
.row{display:flex;gap:12px;flex-wrap:wrap;margin:14px 0}
.dev{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 12px;min-width:210px}
.dev b{display:block}.dev small{color:var(--dim)}
.badge{display:inline-block;padding:0 7px;border-radius:9px;font-size:11px;color:#111;font-weight:600}
h2{font-size:14px;margin:22px 0 8px}h2 .dim,.dim{color:var(--dim);font-weight:400}
.cards{display:flex;flex-wrap:wrap;gap:10px}.scroll{overflow-x:auto;flex-wrap:nowrap;padding-bottom:6px}
.card{width:200px;flex:none;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}
.card.warn{border-color:var(--warn)}.card.sel{outline:2px solid var(--sel);outline-offset:1px}.card.junk{opacity:.4}
.card img{width:100%;aspect-ratio:16/9;object-fit:cover;background:#0b0c0e;display:block}
.pic{position:relative;cursor:pointer}.pic.scrub{cursor:col-resize}
.pic .sc{position:absolute;inset:0;display:none;background-repeat:no-repeat;background-color:#0b0c0e}
.pic .tc{position:absolute;right:4px;bottom:4px;background:#000b;padding:0 5px;border-radius:3px;font-size:11px;display:none}
.pic .st{position:absolute;left:4px;top:4px;display:flex;gap:3px}
.pic .st span{background:#000b;padding:0 5px;border-radius:3px;font-size:11px}
.wave{height:20px;background:#101216 no-repeat;background-size:100% 100%;position:relative}
.wave i{position:absolute;top:0;bottom:0;width:1px;background:#fff;display:none;z-index:2}
.mk{position:absolute;top:0;bottom:0;pointer-events:none}
.mk.r{background:#3fbf7f55;border-left:1px solid var(--range);border-right:1px solid var(--range)}
.card .m{padding:6px 8px;font-size:12px}.card .n{color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card .acts button{margin-top:4px;font-size:11px;padding:2px 7px}
.flag{color:var(--warn);font-size:11px;margin-top:2px}
.gap{margin:18px 0 0;color:var(--dim);font-size:12px;text-align:center;border-top:1px dashed var(--line);padding-top:6px}
#start{max-width:760px;margin:40px auto;padding:0 20px}#start h1{font-size:22px}
.recent{padding:8px 0;border-bottom:1px solid var(--line)}
.overlay{position:fixed;inset:0;background:#000a;z-index:40;display:flex;align-items:center;justify-content:center}
#modal .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;width:min(680px,94vw);height:min(620px,88vh);display:flex;flex-direction:column;gap:8px}
#modal h3{margin:0;font-size:15px}#modal .path{font-family:ui-monospace,monospace;font-size:12px;color:var(--dim);word-break:break-all}
#modal .list{overflow:auto;flex:1;border:1px solid var(--line);border-radius:6px}
.dir{padding:5px 10px;cursor:pointer;border-bottom:1px solid #22262d}.dir:hover{background:#2a3140}
#modal .btns{display:flex;gap:8px;justify-content:flex-end;align-items:center}#modal .btns .dim{margin-right:auto;font-size:12px}
/* cheat-sheet */
#keys{z-index:60}#keys .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(900px,95vw);max-height:92vh;overflow:auto}
#keys .cols{display:flex;gap:30px;flex-wrap:wrap}#keys .cols>div{flex:1;min-width:300px}
#keys table{border-collapse:collapse;width:100%}#keys td{padding:3px 8px 3px 0;vertical-align:top}#keys td:first-child{white-space:nowrap;width:1%}
#keys h3{margin:10px 0 6px;font-size:14px}
/* player */
#player{position:fixed;inset:0;z-index:30;background:#0b0c0e;display:flex;flex-direction:column}
#ptop{display:flex;gap:12px;align-items:center;padding:8px 16px;background:var(--panel);border-bottom:1px solid var(--line)}
#ptop .grow{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#pview{flex:1;min-height:0;position:relative;display:flex;align-items:center;justify-content:center;background:#000}
#pv{max-width:100%;max-height:100%;width:100%;height:100%;object-fit:contain}
#pstrip{background-repeat:no-repeat;background-color:#000}
#pmsg{position:absolute;top:10px;left:50%;transform:translateX(-50%);background:#000c;border:1px solid var(--line);padding:4px 12px;border-radius:6px;font-size:13px}
#ptl{position:relative;margin:8px 16px 0;cursor:pointer;user-select:none}
#plane{position:relative;height:38px;margin-bottom:4px;overflow:hidden;background:#ff7fbf0d;border-radius:5px}#ptl.tops #pmk,#ptl.tops #ppin{top:42px}
#plane .out{position:absolute;top:0;bottom:0;background:repeating-linear-gradient(45deg,#0000 0 6px,#0007 6px 12px)}#plane .tlp{top:0}
#pfilm{height:54px;display:flex;justify-content:center;background:#101216;overflow:hidden}
#pfilm div{width:96px;height:54px;flex:none;background-repeat:no-repeat}
#pwave{height:34px;background:#101216 no-repeat;background-size:100% 100%}
#pmk{position:absolute;inset:0}
#pph{position:absolute;top:-3px;bottom:-3px;width:2px;background:#fff;margin-left:-1px;pointer-events:none;box-shadow:0 0 3px #000}
#pcut{position:absolute;top:0;bottom:0;background:#e5393566;border:solid #ff5252;border-width:0 2px;box-sizing:border-box;pointer-events:none;z-index:3}#pcutb.on{background:#b3261e;color:#fff}
#ppin{position:absolute;top:0;bottom:0;width:0;border-left:2px dashed var(--range);pointer-events:none}
#pctl{display:flex;gap:6px;align-items:center;padding:8px 16px;flex-wrap:wrap}
#pctl .sep{width:12px}#ptime{font:13px ui-monospace,monospace;margin:0 8px}#pspeed{font:13px ui-monospace,monospace;min-width:44px;color:var(--dim)}
#pmarks{padding:0 16px 6px;display:flex;gap:6px;flex-wrap:wrap;max-height:84px;overflow:auto;font-size:12px}
#pmarks .pm{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:2px 4px 2px 8px;display:flex;gap:6px;align-items:center;cursor:pointer}
#pmarks .pm button{font-size:11px;padding:0 6px}
#phint{padding:6px 16px;border-top:1px solid var(--line);font-size:12px;color:var(--dim);display:flex;gap:14px;flex-wrap:wrap;align-items:center}
#toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#2a3140;border:1px solid var(--line);padding:8px 16px;border-radius:8px;z-index:70;box-shadow:0 4px 18px #0008;transition:opacity .3s;opacity:0;pointer-events:none}
#toast.show{opacity:1}body.playing #toast{bottom:auto;top:56px}
/* views */
.tabs{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden}.tabs button{border:0;border-radius:0}
.tabs button.on{background:#4f8cff;color:#fff}
/* pass 2: selections */
.selbar{display:flex;gap:10px 16px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
.srow{display:flex;gap:12px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px 10px;margin-bottom:6px;cursor:pointer}
.srow.on{outline:2px solid var(--sel);outline-offset:1px}.srow.many{background:#24344f}
#selmany{flex:1;display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;background:#24344f;border:1px solid var(--sel);border-radius:8px;padding:4px 10px}#selmany[hidden]{display:none}.srow.dropb{box-shadow:0 -3px 0 var(--sel)}.srow.dropa{box-shadow:0 3px 0 var(--sel)}
.srow .num{width:28px;text-align:right;color:var(--dim);font-variant-numeric:tabular-nums}
.sth{display:flex;gap:2px}.sth div{width:96px;height:54px;background:#0b0c0e no-repeat;border-radius:3px}
.sinfo{flex:1;min-width:0}.sinfo .dim{font-size:12px;margin-top:3px}
.sname{width:min(420px,100%);background:transparent;border:1px solid transparent;font-weight:600;font-size:14px;padding:2px 4px}
.sname:hover,.sname:focus{border-color:var(--line);background:var(--bg)}
.rate span{cursor:pointer;color:#4a5160;font-size:16px;padding:0 1px}.rate span.on{color:var(--star)}
.mk.act{background:#ffffff26;border:2px solid #fff;z-index:3}
.hd{position:absolute;top:0;bottom:0;width:10px;background:#fff;cursor:ew-resize;pointer-events:auto;opacity:.9}
.hd.soft{opacity:0}.hd.soft:hover{opacity:.9}
.hd.l{left:-6px;border-radius:4px 0 0 4px}.hd.r{right:-6px;border-radius:0 4px 4px 0}
#pmode{font-weight:600;color:var(--star)}
.editonly,.filmonly{display:none}body.mode-edit .editonly,body.mode-film .editonly,body.mode-film .filmonly{display:inline-block}#pmarksin #pmarks{padding:0;max-height:none}
body.mode-edit .browseonly,body.mode-film .browseonly{display:none}
#keys .box{width:min(1180px,96vw)}#keys .cols>div{min-width:320px}
/* map cards and the small map */
#pmap{display:block;background:#aad3df}
#pcap{position:absolute;pointer-events:none}
.capb{font-size:12px;padding:2px 7px;opacity:.45}.capb.on{opacity:1;background:#2f5a3f;border-color:#3fbf7f}
#pmini{position:absolute;top:10px;right:10px;background:#000c;border:1px solid var(--line);border-radius:8px;padding:4px;font-size:11px;color:var(--dim);width:250px}
#pmini canvas{display:block;width:240px;height:150px;border-radius:5px}#pminil{padding:3px 2px 0}
body.cardmode #ptl,body.cardmode .browseonly,body.cardmode .editonly,body.cardmode .dateb,body.cardmode #pmini{display:none!important}
.cardonly{display:none}body.cardmode .cardonly{display:block}
.cardonly label{color:var(--dim);font-size:12px}
.srow.map{border-left:3px solid #4fb3ff}.sth canvas{width:292px;height:54px;border-radius:3px;background:#1b2634;display:block}
.dir.file{color:#8ab4ff}
/* export */
#exportdlg{z-index:50}#exportbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(720px,95vw);max-height:92vh;overflow:auto}
#exportbox h2{margin:4px 0 10px}#exportbox table td{padding:5px 12px 5px 0;vertical-align:top}#exportbox td:first-child{color:var(--dim);white-space:nowrap}
.bar2{height:10px;background:#101216;border:1px solid var(--line);border-radius:5px;overflow:hidden;margin:8px 0}.bar2 i{display:block;height:100%;background:#4f8cff}
/* transitions in the preview, text, title cards */
#pview{overflow:hidden}#pmsg,#pmini{z-index:6}
#ptrc{position:absolute;left:0;top:0;pointer-events:none;z-index:4}
#pv2,#pv3{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000;opacity:0;pointer-events:none;z-index:4}#pcap2{position:absolute;pointer-events:none;z-index:4}#pmap2{position:absolute;inset:0;margin:auto;pointer-events:none;z-index:4}#pmap2[hidden]{display:none}.tlp.map{background:#16324a;border-color:#4fb3ff}body.cardtitle .notitle{display:none!important}
#pblack{position:absolute;inset:0;background:#000;opacity:0;pointer-events:none;z-index:5}
#pmid{flex:1;min-height:0;display:flex}#pleft{flex:1;min-width:0;display:flex;flex-direction:column}
#pside{display:none;width:324px;flex:none;flex-direction:column;border-left:1px solid var(--line);background:var(--panel);font-size:13px}body.mode-edit #pside,body.mode-film #pside{display:flex}
#ptabs{display:flex;border-bottom:1px solid var(--line)}#ptabs button{flex:1;background:none;border:0;border-bottom:2px solid transparent;border-radius:0;padding:9px 2px;color:var(--dim);white-space:nowrap;font-size:13px}#ptabs button:hover{color:var(--fg)}#ptabs button.on{color:var(--fg);border-bottom-color:var(--sel);font-weight:600}#ptabs i{color:#4f8cff;font-style:normal;font-size:11px}
#ppanes{flex:1;overflow:auto;padding:12px 14px}.pn{display:none;margin-bottom:12px}.pn[hidden]{display:none!important}
#pside[data-tab=cut] .pn-cut,#pside[data-tab=card] .pn-card,#pside[data-tab=look] .pn-look,#pside[data-tab=snd] .pn-snd,#pside[data-tab=txt] .pn-txt,#pside[data-tab=top] .pn-top{display:block}
#ppanes h4{margin:14px 0 6px;font-size:12px;color:var(--dim);font-weight:600}#ppanes .pn>h4:first-child{margin-top:2px}#ppanes p{font-size:12px;margin:8px 0}#ppanes .dim{font-size:12px}
.pf{display:flex;align-items:center;gap:8px;margin-bottom:8px}.pf>input:not([type=number]),.pf>select{flex:1;min-width:0}.ps{flex:1;display:flex;align-items:center;gap:8px}.ps input{flex:1;min-width:0}.ps .dim{width:42px;text-align:right}
.pr{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:6px 0}.pw{width:100%;box-sizing:border-box;margin-bottom:6px}#ppanes select{max-width:100%}
#pgrade>label{display:flex;align-items:center;gap:8px;margin:7px 0}#pgrade>label input{flex:1;min-width:0;width:auto!important}#pgrade>label .dim{text-align:right}#pgrade .sep{display:block;height:6px}#pgrade button{margin:8px 4px 0 0}#pgrade>.dim{display:block;margin-top:4px}
.ptp{border:1px solid var(--line);border-left:3px solid #ff7fbf;border-radius:6px;padding:6px 9px;margin:6px 0;cursor:pointer}.ptp:hover{background:#2a3140}.ptp.on{border-color:var(--sel);background:#24304a}.ptp .pr{margin:8px 0 2px}
#pctl .grow{flex:1}#pctl button{white-space:nowrap}#pview{cursor:pointer}
.trimonly{display:none}body.mode-edit .trimonly,body.mode-film .trimonly{display:inline-block}
.titleonly{display:none!important}body.cardtitle .titleonly{display:block!important}
body.cardtitle .cardonly{display:none!important}
.srow.top{margin-left:44px;border-left:3px solid #ff7fbf}.srow.title{border-left:3px solid #c9a0ff}.sth canvas.ttl{width:96px;height:54px;border-radius:3px;background:#000;display:block}
/* timeline tab */
#tlwrap{isolation:isolate;position:relative;z-index:0;overflow-x:auto;overflow-y:hidden;border:1px solid var(--line);border-radius:8px;background:#101216;user-select:none}
#tlin{position:relative;height:256px}
.tlb .snd{position:absolute;right:2px;top:2px;font-size:11px;background:#000a;border-radius:3px;padding:0 3px;pointer-events:none;line-height:15px}
.tlb.feat::after{content:'';position:absolute;left:0;right:0;top:0;height:3px;background:#ffb347;z-index:3;pointer-events:none}
.tlm{position:absolute;top:200px;height:25px;border-radius:5px;background:#12302f;border:1px solid #2f6f6a;overflow:hidden;cursor:grab;box-sizing:border-box}
.tlm.on{outline:2px solid #3fd0c0;outline-offset:1px;z-index:55}.tlm.drag{opacity:.6;cursor:grabbing}
.tlm canvas{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none}
.tlm .lb{position:absolute;left:4px;top:1px;font-size:11px;color:#c8fff6;white-space:nowrap;text-shadow:0 0 3px #000,0 0 2px #000;pointer-events:none}
.tlmx{position:absolute;top:206px;left:8px;font-size:12px;color:var(--dim);white-space:nowrap}
#tlmenu .mf{display:flex;gap:12px;justify-content:space-between}#tlmenu .mf span{color:var(--dim)}
.tlr{position:absolute;top:0;height:18px;border-left:1px solid #3a404c;font-size:10px;color:var(--dim);padding-left:3px;white-space:nowrap}
.tlo{position:absolute;top:22px;height:18px;border-radius:4px;font-size:11px;padding:0 5px;overflow:hidden;white-space:nowrap;cursor:pointer;line-height:18px}
.tlo.cap{background:#2d4a6b;color:#cfe3ff}.tlo.tx{background:#5a3f7a;color:#efdcff;top:42px}
.tlb{position:absolute;top:108px;height:64px;border-radius:5px;overflow:hidden;background:#0b0c0e;border:1px solid #3a404c;cursor:grab;box-sizing:border-box}
.tltail{position:absolute;top:108px;height:64px;box-sizing:border-box;border-radius:5px;border:1px dashed #ff7fbf;background:repeating-linear-gradient(45deg,#ff7fbf1f 0 6px,#0000 6px 12px);color:#ffb3d9;font-size:11px;line-height:62px;text-align:center;white-space:nowrap;overflow:hidden}
.tlb.on{outline:2px solid var(--sel);outline-offset:1px;z-index:50!important}.tlb.many::before,.tlp.many::before{content:'';position:absolute;inset:0;background:#4f8cff55;z-index:1;pointer-events:none}.tlb.drag{opacity:.55;cursor:grabbing}
.tlb .th{position:absolute;inset:0;display:flex}.tlb .th div{flex:none;height:64px;background-repeat:no-repeat}
.tlb .lb{position:absolute;left:0;right:0;bottom:0;background:#000a;font-size:11px;padding:1px 6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tlb .ov{position:absolute;top:0;bottom:0;left:0;background:linear-gradient(90deg,#fff6,#fff0);pointer-events:none}
.tlb.map{background:#1b2634}.tlb.title{background:#000}.tlb .big{position:absolute;left:6px;top:6px;right:6px;font-size:12px;color:#ddd;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tle{position:absolute;top:0;bottom:0;width:8px;cursor:ew-resize;z-index:2}.tle.l{left:0}.tle.r{right:0}.tle:hover{background:#fff8}
.tlt{position:absolute;top:176px;transform:translateX(-50%);font-size:12px;min-width:22px;height:18px;padding:0 4px;border-radius:9px;background:#2a3140;border:1px solid var(--line);cursor:pointer;text-align:center;line-height:16px;z-index:60}
.tlt.own{background:#4f8cff;color:#fff;border-color:#4f8cff}.tlt:hover{background:#344057}
#tldrop{position:absolute;top:104px;height:72px;width:3px;background:var(--sel);display:none;z-index:70;margin-left:-1px}
#tlmenu{position:fixed;z-index:80;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px;box-shadow:0 4px 18px #0008;font-size:13px}
#tlmenu div{padding:3px 10px;cursor:pointer;border-radius:4px}#tlmenu div:hover{background:#2a3140}#tlmenu div.on{color:#8ab4ff;font-weight:600}
#tltop{position:absolute;left:0;right:0;top:62px;height:42px;box-sizing:border-box;background:#ff7fbf0d;border-top:1px dashed #4a3544;border-bottom:1px dashed #4a3544;font-size:12px;color:var(--dim);line-height:40px;padding-left:8px;white-space:nowrap;pointer-events:none}#tltop.hot{background:#ff7fbf40}
.tlp{position:absolute;top:64px;height:38px;border-radius:5px;overflow:hidden;background:#0b0c0e;border:1px solid #ff7fbf;cursor:grab;box-sizing:border-box}.tlp.on{outline:2px solid var(--sel);outline-offset:1px;z-index:50!important}.tlp.drag{opacity:.6;cursor:grabbing;z-index:75!important}.tlp.hid{border-color:#e5484d;background:#4a1f22}
.tlp .th{position:absolute;inset:0;display:flex}.tlp .th div{flex:none;height:38px;background-repeat:no-repeat}.tlp .lb{position:absolute;left:0;right:0;bottom:0;background:#000a;font-size:11px;padding:0 6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#topdlg{z-index:50}#topbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(1180px,94vw);max-height:92vh;overflow:auto;box-sizing:border-box}#toplist{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px;max-height:64vh;overflow:auto}.tpk{width:176px;cursor:pointer;font-size:12px;border:2px solid transparent;border-radius:6px;padding:3px}.tpk:hover{border-color:var(--sel)}.tpk b,.tpk span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* style dialog */
#verdlg{z-index:50}#verbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(900px,95vw);max-height:92vh;overflow:auto;box-sizing:border-box}
#verbox table{width:100%;border-collapse:collapse}#verbox td{padding:6px 12px 6px 0;border-top:1px solid var(--line);vertical-align:middle}#verbox td:last-child{text-align:right;white-space:nowrap;padding-right:0}
#gradedlg{z-index:50}#gradebox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(1120px,95vw);max-height:92vh;overflow:auto;box-sizing:border-box}
.lookc{width:200px;padding:5px;border:2px solid var(--line);border-radius:8px;cursor:pointer;font-size:12px;box-sizing:border-box}.lookc.on{border-color:var(--sel);background:#24344f}.lookc canvas{width:100%;display:block;border-radius:4px;background:#000;margin-bottom:4px}
#pgr,#pgr2,#pgr3{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;pointer-events:none}#pgr2,#pgr3{z-index:4;background:#000}
#styledlg{z-index:50}#stylebox{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 20px;width:min(900px,95vw);max-height:92vh;overflow:auto}
#stylebox table td{padding:5px 12px 5px 0;vertical-align:middle}#stylebox td:first-child{color:var(--dim);white-space:nowrap}
#stylebox canvas{border-radius:6px;background:#333;display:block}
/* GPS track tab */
#gpsclip{display:flex;gap:16px;background:#1f3327;border:1px solid #3fbf7f;border-radius:8px;padding:10px 14px;margin-bottom:10px}
#gpsclip>img{width:176px;height:99px;object-fit:cover;border-radius:5px;background:#0b0c0e;flex:none}
#gpsclip .gct{width:176px;height:99px;border-radius:5px;flex:none}#gpsclip .gcm{flex:1;min-width:0}#gpsclip .gcm>div{margin-bottom:7px}
#gcps{display:flex;gap:6px;flex-wrap:wrap;max-height:92px;overflow:auto}
#gcnear{display:flex;gap:8px;flex:none;font-size:11px;color:var(--dim)}#gcnear div{width:124px}#gcnear img{width:124px;height:70px;object-fit:cover;border-radius:4px;display:block;background:#0b0c0e}
#gpsmapbox{position:relative;height:62vh;min-height:300px;border:1px solid var(--line);border-radius:8px;overflow:hidden;background:#aad3df}
#gpsmap{width:100%;height:100%;display:block;cursor:grab}#gpsmap.drag{cursor:grabbing}
#gpslegend{position:absolute;left:8px;top:8px;background:#000b;border-radius:6px;padding:4px 8px;font-size:12px;display:flex;gap:12px;flex-wrap:wrap;max-width:calc(100% - 16px)}
#gpslegend i{display:inline-block;width:14px;height:4px;border-radius:2px;vertical-align:middle;margin-right:4px}
#gpsday{margin:10px 0;min-height:32px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
#gpsdays{display:flex;flex-wrap:wrap;gap:12px 3px;align-items:flex-end;padding-bottom:10px}
.gd{width:11px;cursor:pointer;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:56px;position:relative}
.gd b{display:block;width:100%;border-radius:2px 2px 0 0;background:#ff5a1f;min-height:3px}.gd.off b{background:#6b7280}.gd.out b{background:#2f3540}
.gd.sel{outline:2px solid #ffd04f;outline-offset:1px}.gd s{width:4px;height:4px;border-radius:2px;background:#fff;margin-top:2px;text-decoration:none}.gd s.no{background:transparent}
.gm{font-size:11px;color:var(--dim);align-self:flex-end;margin:0 4px 0 8px;white-space:nowrap}
</style></head><body>
<div id="start" hidden></div>
<div id="app" hidden>
<header><h1>tripcut</h1><b id="pname"></b>
<span class="tabs" title="T: Clips / Film"><button id="tab-browse" class="on" onclick="setView('browse')" title="All your clips by date: watch them, choose the good moments">Clips</button><button id="tab-film" onclick="setView('film')" title="Your selections, as a list or as pictures, and the film on its timeline">Film <span id="selcount"></span></button><button id="tab-gps" onclick="setView('gps')" title="Your GPS track: choose the trip's days">Map</button></span>
<span id="jobs" onclick="menuOpen()" title="Background work: click for details"></span>
<span class="grow"></span>
<button onclick="if(!BULK)undo()" title="Undo the last change (Ctrl+Z)">↶ Undo</button>
<button class="main" onclick="openExport()" title="Make the finished film (E)">🎬 Export film</button>
<button id="menub" onclick="$('gmenu').hidden?menuOpen():menuClose()" title="Folders, style, film look, versions, trip dates, keys">⚙ Menu</button>
<div id="gmenu" hidden>
 <div class="gi" onclick="menuClose();$('setup').hidden=false;scrollTo(0,0)"><b>📁 Project &amp; folders</b><span>footage folders, GPS track, map cards, proxies</span></div>
 <div class="gi" onclick="menuClose();openStyle()"><b>🎨 Style</b><span>one look for all text; transitions, fades and sound of the film</span></div>
 <div class="gi" onclick="menuClose();openGrade()"><b>🎞️ Film look</b><span>colours of the whole film, cameras matched to each other</span></div>
 <div class="gi" onclick="menuClose();openVer()"><b>💾 Versions</b><span>save a version, go back to one, export a copy</span></div>
 <div class="gi" onclick="menuClose();showKeys()"><b>⌨ Keys</b><span>all keyboard shortcuts (?)</span></div>
 <div class="gt"><label>Trip starts <input id="ts" type="date"></label> <label>ends <input id="te" type="date"></label><br>
 <label>Local time = camera time + <input id="tz" type="number" step="0.5" style="width:60px"> h</label> <button onclick="saveProject();menuClose()">Apply</button></div>
 <div class="gt dim" id="jobsd"></div>
</div></header>
<main>
<div id="setup" class="panel" hidden></div>
<div id="browse">
<div class="selbar"><label class="dim">Show <select id="flt" onchange="this.blur();render()"><option value="all">all clips</option><option value="unseen">not seen yet</option><option value="marked">clips with selections</option></select></label><label class="dim"><input type="checkbox" id="showjunk" onchange="render()"> also junk</label><span id="summary" class="dim"></span></div>
<div id="hist"></div><div class="dim" id="histnote" style="margin-top:4px;font-size:12px"></div>
<div class="row" id="devices"></div>
<div id="attention"></div>
<div id="timeline"></div>
</div>
<div id="filmview" hidden>
<div id="filmbar" class="selbar"></div>
<div id="selview"><div id="selempty" class="dim"></div><div id="filmrows"></div></div>
<div id="filminfo"><div id="tlinfo"></div><div id="selmany" hidden></div><span class="tlz"><span class="z"><button onclick="tlZoom(1/1.5)" title="Timeline: zoom out (-, or the wheel)">−</button><button onclick="tlZoom(1.5)" title="Timeline: zoom in (+, or the wheel)">+</button><button onclick="tlFit()" title="Timeline: the whole film (Z)">Fit</button></span><button id="tlhide" onclick="tlHide()"></button></span></div>
<div id="tlview"></div>
</div>
<div id="gpsview" hidden><div id="gpsclip" hidden></div><div id="gpsbar" class="selbar"></div>
 <div id="gpsmapbox"><canvas id="gpsmap"></canvas><div id="gpslegend"></div></div>
 <div id="gpsday"></div><div id="gpsdays"></div></div>
</main></div>

<div id="player" hidden>
 <div id="ptop"><span id="pmode"></span><span id="pdev"></span><div class="grow" id="pinfo"></div>
  <button class="dateb" onclick="startDate(PL.id)" title="Change when this clip was recorded, by date or by clicking the place on the map (W)">📅 Date &amp; place <kbd>W</kbd></button>
  <button onclick="toggleMini()" title="Small map: where the GPS track puts you (G)">Map <kbd>G</kbd></button>
  <button onclick="showKeys()" title="Keyboard shortcuts (?)">Keys <kbd>?</kbd></button>
  <button onclick="closePlayer()" title="Close (Esc)">✕ Close <kbd>Esc</kbd></button></div>
 <div id="pmid"><div id="pleft">
 <div id="pview"><video id="pv" preload="auto" playsinline></video><canvas id="pgr" hidden></canvas><div id="pstrip" hidden></div><canvas id="pmap" hidden></canvas><canvas id="pcap" hidden></canvas><canvas id="ptrc" hidden></canvas><video id="pv2" preload="auto" playsinline></video><video id="pv3" preload="auto" playsinline></video><canvas id="pgr2" hidden></canvas><canvas id="pgr3" hidden></canvas><canvas id="pmap2" hidden></canvas><canvas id="pcap2" hidden></canvas><div id="pblack"></div><div id="pmsg" hidden></div>
  <div id="pmini" hidden title="Where the GPS track puts you at this moment (G hides it)"><canvas width="480" height="300"></canvas><div id="pminil"></div></div></div>
 <div id="ptl"><div id="plane" hidden></div><div id="pfilm"></div><div id="pwave"></div><div id="pmk"></div><div id="ppin" hidden></div><div id="pcut" hidden></div><div id="pph"></div></div>
 <div id="pctl">
  <button onclick="nav(-1)" title="Previous clip (↑)">⏮</button>
  <button id="pplay" onclick="togglePlay()" title="Play / pause (Space)">▶</button>
  <button onclick="nav(1)" title="Next clip (↓)">⏭</button>
  <span id="pspeed"></span><span id="ptime"></span><span class="sep"></span>
  <span class="browseonly">
  <button onclick="starHere()" title="Automatic range around this moment (S)">★ Star <kbd>S</kbd></button>
  <button onclick="setIn()" title="In point (I)">In <kbd>I</kbd></button>
  <button onclick="setOut()" title="Out point: makes a range (O)">Out <kbd>O</kbd></button>
  <button onclick="wholeClip(PL.id)" title="Select the whole clip (A)">Whole clip <kbd>A</kbd></button>
  <span class="sep"></span>
  <button id="pseen" onclick="toggleFlag(PL.id,'seen')" title="Seen / not seen (V)">Seen <kbd>V</kbd></button>
  <button id="pjunk" onclick="junkAndNext()" title="Junk, then next clip (X)">Junk <kbd>X</kbd></button>
  <button id="pcont" onclick="toggleCont()" title="Watch the day: go on to the next clip when one ends (C)">Watch the day <kbd>C</kbd></button>
  </span>
  <span class="trimonly"><button onclick="playSelection()" title="Play this one from its start (P)">↺ <kbd>P</kbd></button></span>
  <span class="editonly">
  <button onclick="setIn()" title="The selection starts here (I). You can also drag its white edges">In <kbd>I</kbd></button>
  <button onclick="setOut()" title="The selection ends here (O)">Out <kbd>O</kbd></button>
  <button id="pcutb" onclick="cutHere()" title="Take a part out of the middle: press at its start, then at its end (X). Clips on top stay on their moment. Shift+X only splits the selection here">✂ Cut <kbd>X</kbd></button>
  <button id="ptopb" onclick="topPick(PL.mark,cur())" title="Show another clip or a map on top from here, while the sound of this one goes on (B)">⬆ On top <kbd>B</kbd></button>
  </span>
  <span class="grow"></span>
  <span class="filmonly">
  <button id="pgo" onclick="PL.go=!PL.go;drawSwitches()"></button>
  <button id="peye" onclick="PL.eye=!PL.eye;drawSwitches()"></button></span>
  <span class="trimonly"><button onclick="deleteHere()" title="Delete this from the film (Del)">Delete <kbd>Del</kbd></button></span>
 </div>
 <div id="pmarks"></div>
 </div>
 <div id="pside"><div id="ptabs"></div><div id="ppanes">
  <div class="pn pn-cut">
   <label class="pf">Name <input id="pnm" placeholder="name of this selection" onchange="updateMark(PL.mark,{name:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()"></label>
   <div class="pf"><span>Rating</span><span class="rate" id="prate"></span></div>
   <h4>Speed</h4>
   <div class="pr"><select id="pspd" onchange="this.blur();setSpd(PL.mark,+this.value)" title="This selection's speed in the film (R faster, Shift+R slower)"></select><label>or <input id="pspdn" type="number" min="0.1" max="8" step="0.05" style="width:60px" title="Any speed from 0.1 (ten times slower) to 8 (eight times faster)" onchange="setSpd(PL.mark,+this.value)" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">×</label></div>
   <div id="pspdw" class="dim"></div>
  </div>
  <div class="pn pn-card">
   <div class="cardonly">
   <label class="pf">Text <input id="ctext" placeholder="optional, under the date" onchange="cardField('text',this.value)" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()"></label>
   <label class="pf">Length <span><input id="cdur" type="number" min="1" max="30" step="0.5" style="width:60px" onchange="cardField('dur',+this.value)"> s</span></label>
   <h4>The way it shows</h4>
   <select id="canim" onchange="this.blur();updCard(PL.card,{anim:this.value,...(this.value=='last'?{t0:null,lat0:null,lon0:null}:{})})"></select>
   <div id="cpos" class="pr"></div>
   <h4>Zoom</h4>
   <select id="czoom" onchange="if(['view','frame'].includes(this.value)&&!CD[PL.card].view&&!L.project.map_view)pickView(PL.card,this.value);else cardField('zoom',this.value)"></select>
   <h4>Date shown</h4>
   <label title="Take the date shown from the film, next to this card"><input type="checkbox" id="cauto" onchange="cardField('auto',this.checked)"> <span id="cautol">time of the previous selection</span></label>
   <input id="ctime" type="datetime-local" title="Local time (as shown everywhere in tripcut)" onchange="cardTimeSet(this.value)">
   </div>
   <div class="titleonly">
   <label class="pf">Title <input id="ttext" placeholder="e.g. Brittany by boat" onchange="cardField('text',this.value)" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()"></label>
   <label class="pf">Subtitle <input id="tsub" placeholder="optional, e.g. Day 12" onchange="cardField('sub',this.value)" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()"></label>
   <label class="pf">Length <span><input id="tdur" type="number" min="1" max="30" step="0.5" style="width:60px" onchange="cardField('dur',+this.value)"> s</span></label>
   </div>
  </div>
  <div class="pn pn-cut pn-card" id="ptrbox"><h4>Transition from the piece before</h4>
   <div class="pr"><select id="ptrtype" onchange="this.blur();setTr(PL.mark,{type:this.value})"></select>
   <label><input id="ptrdur" type="number" min="0.1" max="5" step="0.1" style="width:56px" onchange="setTr(PL.mark,{dur:+this.value})"> s</label></div>
   <div id="ptrnote" class="dim"></div></div>
  <div class="pn pn-cut"><h4>Selections from this clip</h4><div id="pmarksin"></div>
   <div class="pr"><button onclick="setIn(true)" title="Start another selection in this clip here (Shift+I)">New: in <kbd>⇧I</kbd></button><button onclick="setOut(true)" title="End the new selection here (Shift+O)">New: out <kbd>⇧O</kbd></button>
   <button onclick="wholeClip(PL.id)" title="Make this selection the whole clip (A)">Take the whole clip <kbd>A</kbd></button></div></div>
  <div class="pn pn-look"><div id="pgrade"></div></div>
  <div class="pn pn-snd">
   <h4>Camera sound in the film</h4>
   <select id="psnd" title="Feature = full, the music goes down under it; Background = quieter; Mute (F cycles)" onchange="this.blur();setSnd(PL.mark,{snd:this.value||null})"></select>
   <label class="pf" style="margin-top:8px">Volume <span class="ps"><input id="pvol" type="range" min="0" max="2" step="0.05" title="Fine volume of this selection's camera sound (0–200%)" oninput="$('pvoll').textContent=Math.round(this.value*100)+'%'" onchange="this.blur();setSnd(PL.mark,{vol:+this.value})"><span id="pvoll" class="dim"></span></span></label>
   <p class="dim"><b>Feature</b>: full, the music goes down under it. <b>Background</b>: quieter, under the music. <kbd>F</kbd> goes from one to the next.</p></div>
  <div class="pn pn-txt">
   <h4>Text over this selection</h4>
   <input id="ptx" class="pw" placeholder="text" onchange="setTx({text:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
   <input id="ptxs" class="pw" placeholder="second line (optional)" onchange="setTx({sub:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
   <label class="pf">Where <select id="ptxpos" onchange="this.blur();setTx({pos:this.value})"><option value="bottom">bottom left</option><option value="center">centre</option><option value="top">top left</option></select></label>
   <div class="pf"><span>When</span><span id="ptxwhen" class="dim"></span></div>
   <div class="pr"><button onclick="txWhen('from')" title="The text starts at the playhead">Starts here</button><button onclick="txWhen('to')" title="The text ends at the playhead">Ends here</button><button onclick="txWhen('whole')" title="The text shows for the whole selection">Whole</button></div>
   <h4>Date and time</h4>
   <div class="pr"><button id="pcapb" class="capb" onclick="toggleCaption(PL.mark)" title="Show the date and time over this selection in the film (D)">📅 Show the date <kbd>D</kbd></button></div>
   <input id="pctext" class="pw" placeholder="line under the date (optional)" onchange="updateMark(PL.mark,{ctext:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()"></div>
  <div class="pn pn-top"><div id="pover"></div></div>
 </div></div>
 </div>
 <div id="phint"></div>
</div>

<div id="exportdlg" class="overlay" hidden onclick="if(event.target===this)closeExport()"><div class="box" id="exportbox"></div></div>
<div id="gradedlg" class="overlay" hidden onclick="if(event.target===this)closeGrade()"><div class="box" id="gradebox"></div></div>
<div id="styledlg" class="overlay" hidden onclick="if(event.target===this)closeStyle()"><div class="box" id="stylebox"></div></div>
<div id="verdlg" class="overlay" hidden onclick="if(event.target===this)closeVer()"><div class="box" id="verbox"></div></div>
<div id="topdlg" class="overlay" hidden onclick="if(event.target===this)topClose()"><div class="box" id="topbox"></div></div>
<div id="tlmenu" hidden></div>
<div id="keys" class="overlay" hidden onclick="if(event.target===this)hideKeys()"><div class="box">
 <div style="display:flex;align-items:center"><h2 style="margin:4px 0;flex:1">Keyboard shortcuts</h2><button onclick="hideKeys()">Close <kbd>Esc</kbd></button></div>
 <p class="dim" style="margin:4px 0 8px">Open this any time with <kbd>?</kbd> or ⚙ Menu → Keys. Everything is saved at once; <kbd>Ctrl</kbd>+<kbd>Z</kbd> undoes. Two places, <kbd>T</kbd> switches: <b>Clips</b> (all your footage: find the good moments) and <b>Film</b> (your selections, as a list or as pictures, and the film on its timeline: trim, name, rate, order, transitions, text, music). The third, <b>Map</b>, is your GPS track.</p>
 <div class="cols"><div>
  <h3>Clips <span class="dim">(move the mouse over a clip)</span></h3><table>
  <tr><td><i>move mouse</i></td><td>scrub through the clip</td></tr>
  <tr><td><i>click</i> or <kbd>Enter</kbd></td><td>open the clip in the player, at that moment</td></tr>
  <tr><td><kbd>←</kbd> <kbd>→</kbd></td><td>select the previous / next clip</td></tr>
  <tr><td><kbd>S</kbd></td><td>star: an automatic range around the moment under the mouse</td></tr>
  <tr><td><kbd>A</kbd></td><td>select the whole clip</td></tr>
  <tr><td><kbd>V</kbd></td><td>mark the clip seen / not seen</td></tr>
  <tr><td><kbd>X</kbd></td><td>mark the clip as junk (hidden) / not junk</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>Z</kbd></td><td>undo the last mark or change</td></tr>
  <tr><td><kbd>?</kbd></td><td>this cheat-sheet</td></tr></table>
  <h3>Marks</h3><table>
  <tr><td><kbd>S</kbd> ★ star</td><td>an automatic range around a good moment: in and out are set <span class="starb">3</span> s before and <span class="stara">5</span> s after (change in <i>Project &amp; folders</i>); then edit it like any range</td></tr>
  <tr><td><span style="color:var(--range)">▭ range</span></td><td>exact in and out points, set with <kbd>I</kbd> then <kbd>O</kbd>, as many per clip as you like; <kbd>A</kbd> makes one of the whole clip</td></tr>
  <tr><td>✓ seen</td><td>set by itself once you have watched or scrubbed about 80% of a clip</td></tr></table>
  <p class="dim">Every range is a <b>selection</b>: a piece that can go in the film.</p>
 </div><div>
  <h3>Player <span class="dim">(opened from Clips)</span></h3><table>
  <tr><td><kbd>Space</kbd></td><td>play / pause</td></tr>
  <tr><td><kbd>L</kbd></td><td>play forward; press again for faster (1×, 1.5×, 2×, 4×)</td></tr>
  <tr><td><kbd>J</kbd></td><td>play backwards; press again for faster</td></tr>
  <tr><td><kbd>K</kbd></td><td>pause</td></tr>
  <tr><td><kbd>,</kbd> <kbd>.</kbd></td><td>one frame back / forward</td></tr>
  <tr><td><kbd>←</kbd> <kbd>→</kbd></td><td>5 s back / forward (with <kbd>Shift</kbd>: 1 s)</td></tr>
  <tr><td><kbd>↑</kbd> <kbd>↓</kbd></td><td>previous / next clip</td></tr>
  <tr><td><kbd>S</kbd></td><td>star: an automatic range around this moment</td></tr>
  <tr><td><kbd>I</kbd> then <kbd>O</kbd></td><td>in point, then out point: makes a range (repeat for more ranges in the same clip)</td></tr>
  <tr><td><i>drag an edge</i></td><td>of any range on the strip to move its in or out point</td></tr>
  <tr><td><i>click a range</i></td><td>in the list under the video: <kbd>I</kbd> <kbd>O</kbd> now move its in / out point to here; <kbd>Shift</kbd>+<kbd>I</kbd> starts a new range; <kbd>Esc</kbd> lets go</td></tr>
  <tr><td><kbd>A</kbd></td><td>select the whole clip</td></tr>
  <tr><td><kbd>V</kbd></td><td>seen / not seen</td></tr>
  <tr><td><kbd>X</kbd></td><td>junk, and go to the next clip</td></tr>
  <tr><td><kbd>C</kbd></td><td>watch the day: go on to the next clip when one ends</td></tr>
  <tr><td><i>click / drag</i></td><td>on the strip under the video to jump</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>Z</kbd></td><td>undo</td></tr>
  <tr><td><kbd>Esc</kbd></td><td>close the player</td></tr></table>
 </div><div>
  <h3>Film <span class="dim">(selections above, timeline below: always the same piece selected)</span></h3><table>
  <tr><td>☰ <i>List</i> / ▦ <i>Pictures</i></td><td>how the selections show; ▾ next to Fit hides the timeline</td></tr>
  <tr><td><kbd>←</kbd> <kbd>→</kbd></td><td>select the previous / next piece; <kbd>↑</kbd> <kbd>↓</kbd> the same in the list, the row above / below in the pictures</td></tr>
  <tr><td><kbd>Shift</kbd>+<i>arrow</i></td><td>move it earlier / later in the film (or drag it: in the list, the pictures or the timeline)</td></tr>
  <tr><td><kbd>Enter</kbd> or <i>double-click</i></td><td>open it in the player to work on it</td></tr>
  <tr><td><kbd>P</kbd> or <kbd>Space</kbd></td><td>play the film from this piece</td></tr>
  <tr><td><kbd>1</kbd>…<kbd>5</kbd>, <kbd>0</kbd></td><td>rate it (0 clears)</td></tr>
  <tr><td><kbd>N</kbd> <kbd>Del</kbd></td><td>name it / delete it</td></tr>
  <tr><td><kbd>D</kbd> or 📅</td><td>date and time over it in the film: on / off (automatic: on for the first selection of each day)</td></tr>
  <tr><td><kbd>R</kbd> / <kbd>Shift</kbd>+<kbd>R</kbd></td><td>⏱ faster / slower in the film, 0.1× to 8× (also in the player). Text stays on the same moment; the sound keeps its pitch</td></tr>
  <tr><td><kbd>Ctrl</kbd>+click, <kbd>Shift</kbd>+click</td><td>select several, one by one / all from the last one clicked to this one, above or on the timeline; <kbd>Ctrl</kbd>+<kbd>A</kbd>: all; <kbd>Esc</kbd>: back to one</td></tr>
  <tr><td><i>several selected</i></td><td><kbd>Del</kbd>, <kbd>0</kbd>…<kbd>5</kbd>, <kbd>D</kbd>, <kbd>F</kbd>, <kbd>R</kbd>, <kbd>Q</kbd>, <kbd>Ctrl</kbd>+<kbd>V</kbd>, <kbd>Shift</kbd>+<kbd>B</kbd>, <kbd>Shift</kbd>+<i>arrow</i> and dragging act on all of them, as one step to undo. Moved together, they end up side by side</td></tr></table>
  <h3>Timeline <span class="dim">(at the bottom of Film)</span></h3><table>
  <tr><td><i>drag</i></td><td>a piece to move it · its left / right edge to trim it (cards: the right edge sets the length)</td></tr>
  <tr><td><i>wheel</i> <kbd>+</kbd> <kbd>-</kbd> <kbd>Z</kbd></td><td>zoom in / out / whole film (Shift+wheel scrolls)</td></tr>
  <tr><td><i>click ╳ |</i></td><td>the mark between two pieces: choose the transition and its length</td></tr>
  <tr><td><i>rows above</i></td><td>📅 date captions and 💬 text, where they show</td></tr></table>
  <h3>Player, a piece of the film <span class="dim">(<kbd>Enter</kbd>: stopped, to work on it; <kbd>P</kbd>: plays the film from there)</span></h3><table>
  <tr><td><kbd>Space</kbd> or <i>click the picture</i></td><td>play / pause; at the end of the piece: again from its start</td></tr>
  <tr><td><kbd>L</kbd> <kbd>J</kbd> <kbd>K</kbd></td><td>faster (1×, 1.5×, 2×, 4×) / backwards / pause</td></tr>
  <tr><td><kbd>←</kbd> <kbd>→</kbd> <kbd>,</kbd> <kbd>.</kbd></td><td>5 s / one frame back or forward</td></tr>
  <tr><td><kbd>↑</kbd> <kbd>↓</kbd> <kbd>P</kbd></td><td>piece before / after, this one from its start</td></tr>
  <tr><td>⏹ <i>Stops at end</i> / ⏩ <i>Goes on</i></td><td>what happens at the end of the piece</td></tr>
  <tr><td>👁 <i>Film</i> / <i>Only this clip</i></td><td>with the clips on top, the music and the sound levels of the film, or the clip itself with its full sound</td></tr>
  <tr><td><kbd>I</kbd> <kbd>O</kbd> or <i>drag the white edges</i></td><td>move its start / end to here. While it plays, <kbd>O</kbd> also ends it there. To make it longer, click outside the white frame and play from there</td></tr>
  <tr><td><kbd>X</kbd> then <kbd>X</kbd></td><td>✂ take a part out of the middle: once at its start, once at its end. The selection becomes two; clips and maps on top stay on their moment. <kbd>Esc</kbd> cancels</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>X</kbd></td><td>only split it in two here</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>I</kbd> then <kbd>Shift</kbd>+<kbd>O</kbd></td><td>another selection from the same clip; <kbd>A</kbd>: this one takes the whole clip</td></tr>
  <tr><td><i>panel on the right</i></td><td>Cut, Look, Sound, Text, On top: everything else about this piece. A blue dot: something is set there</td></tr>
  <tr><td><kbd>1</kbd>…<kbd>5</kbd> <kbd>N</kbd> <kbd>D</kbd> <kbd>F</kbd> <kbd>R</kbd></td><td>rate, name, date shown, sound, speed</td></tr>
  <tr><td><i>click a clip on top</i></td><td>in the row over the strip: choose it (then <kbd>Del</kbd> takes it off); double-click opens it, <kbd>Esc</kbd> comes back</td></tr>
  <tr><td><kbd>Del</kbd> <kbd>Esc</kbd></td><td>delete the piece / close the player</td></tr></table>
  <h3>Map cards <span class="dim">(needs your GPS track: Project &amp; folders)</span></h3><table>
  <tr><td><kbd>M</kbd></td><td>add a map card after the selected piece. It shows the way from the clip before it to the clip after it; <i>Shows</i> in its editor changes that (what new cards do: Project &amp; folders)</td></tr>
  <tr><td><kbd>Enter</kbd></td><td>edit it: text, time, length, animation, zoom</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>M</kbd></td><td>add a map card and choose its start and its end: two clicks on your track (Map). The card follows the track between these two moments; if you were there several times, choose which (<kbd>Enter</kbd>: the marked one)</td></tr>
  <tr><td><i>Start where the last map ended</i></td><td>a button while you choose the start on the map, or in the editor: <i>Shows</i> → the way from where the last map ended. It follows if you change that card</td></tr>
  <tr><td>🔭 <i>Frame the view…</i></td><td>in the editor: frame on the map where the zoom starts, or a view to stay on without zoom (<kbd>Enter</kbd>: for this card; a button does it for all). Or <i>Zoom</i> → from the area around. Default for all cards: Project &amp; folders</td></tr>
  <tr><td>📍 <i>Start…</i> <i>End…</i></td><td>in the editor: choose one or both on the track. A click away from the track (more than 30 pixels) sets only the place, and the way is a straight line; ✕ goes back to what the film and the track say</td></tr>
  <tr><td><kbd>P</kbd> <kbd>Space</kbd> <kbd>L</kbd></td><td>play it again / pause / faster</td></tr>
  <tr><td><kbd>N</kbd> <kbd>Del</kbd></td><td>its text / delete it</td></tr>
  <tr><td><kbd>G</kbd></td><td>in the player: show or hide the small map of where you were</td></tr></table>
  <h3>A clip's date and place</h3><table>
  <tr><td><kbd>W</kbd> or <i>Fix date</i></td><td>on a clip in Clips, or in the player: change when it was recorded. In the player this is about the picture you are at</td></tr>
  <tr><td><i>click the map</i></td><td>where it was filmed: the GPS track lists when you were there (trip dates only); choose one, and the moment with the slider. Or type the date</td></tr>
  <tr><td><i>Apply to</i></td><td>only this clip, all clips of that camera (its clock was wrong), or the camera <i>from a clip on</i> (its clock changed during the trip): choose the first wrong clip under <i>starting at</i>; earlier clips keep their date</td></tr>
  <tr><td><kbd>Enter</kbd> <kbd>Esc</kbd></td><td>save / cancel; <kbd>Ctrl</kbd>+<kbd>Z</kbd> undoes afterwards</td></tr></table>
  <h3>Map <span class="dim">(your GPS track)</span></h3><table>
  <tr><td><i>drag / wheel</i></td><td>move / zoom the map</td></tr>
  <tr><td><i>click</i></td><td>a track or a day in the bar: select that day · a clip dot: open the clip · a map card: edit it</td></tr>
  <tr><td><kbd>←</kbd> <kbd>→</kbd></td><td>previous / next tracked day</td></tr>
  <tr><td><kbd>X</kbd></td><td>leave the selected day out of the trip / bring it back</td></tr>
  <tr><td><kbd>Esc</kbd></td><td>clear the selected day</td></tr></table>
  <h3>Clips on top <span class="dim">(you talk, the picture shows something else)</span></h3><table>
  <tr><td><kbd>B</kbd></td><td>on the selection where you talk: choose a selection to show on top, from the playhead (on the Film screen: from its start). The sound of the one below goes on</td></tr>
  <tr><td><kbd>B</kbd> on a clip on top</td><td>choose another one that starts right when it ends, without coming back to the clip below. It stays attached (⇥) when you trim or move the first one. Dragging one near the end of another attaches it too; <i>⇥ Right after…</i> does it for two that are already there; drag it away to detach</td></tr>
  <tr><td>🗺 <i>maps on top</i></td><td>map cards go on top like clips: <kbd>B</kbd> → <i>+ New map card</i> or one of the film, drag one up on the timeline, or <kbd>B</kbd> on a map card: over the end of the clip before it. The way shown is the one it would show right after the clip below</td></tr>
  <tr><td><i>drag a piece up</i></td><td>on the timeline: the same, where you drop its left edge</td></tr>
  <tr><td><i>drag it, or its edges</i></td><td>move it / trim it; if it is longer than the clip below, it goes on after it with its own sound, and the next piece starts when it ends. <kbd>Shift</kbd>+<kbd>←</kbd> <kbd>→</kbd>: half a second</td></tr>
  <tr><td><i>pink row over the film strip</i></td><td>in the player: drag a clip on top to move it (<kbd>Shift</kbd>: slowly), its edges to trim it; click it for what else you can do, double-click to open it</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>B</kbd>, or <i>drag it down</i></td><td>take it off: a normal piece again</td></tr>
  <tr><td><kbd>F</kbd></td><td>its own sound: silent over the clip below unless you choose Background or Feature (after the end of that clip you hear it like any piece, unless you choose Mute). <i>Crossfade</i> is set under the list or in the player</td></tr></table>
  <h3>Title cards, text, transitions</h3><table>
  <tr><td><kbd>H</kbd></td><td>add a title card (title + subtitle on black) after the selected piece, or at the start of the film</td></tr>
  <tr><td>💬 <i>Text</i></td><td>while trimming: text over the selection, two lines, bottom / centre / top; <i>Starts here</i> / <i>Ends here</i> at the playhead</td></tr>
  <tr><td><i>Transition in</i></td><td>while trimming or on a card: cut, crossfade, fade through black, wipe, slide, and how long; "default" follows 🎨 Style</td></tr>
  <tr><td>🎨 <i>Style</i></td><td>one font, size, colours and box for all text; the default transition; the film's fade in / out; the sound fade at cuts</td></tr>
  <tr><td><i>sound</i></td><td>never jumps: cuts fade out and in, crossfades blend both sounds, fades through black dip both</td></tr></table>
  <h3>Colours (grading)</h3><table>
  <tr><td>🎞️ <i>Look</i></td><td>the film look (Natural, Warm film, Sea &amp; skin, Soft pastel) and its strength, for the whole film; and the camera match, worked out from your own clips, which brings the other cameras closer to the Fuji</td></tr>
  <tr><td><i>sliders</i></td><td>while trimming or in the film preview: brightness, warmth, contrast, saturation of this selection. Double-click a name: back to 0</td></tr>
  <tr><td><kbd>Q</kbd></td><td>Auto: sets the four sliders from the pictures, as a starting point (also on the Film screen, on one or several selections)</td></tr>
  <tr><td>hold <kbd>C</kbd></td><td>in the player: the picture as recorded, without any grading</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>C</kbd> <kbd>Ctrl</kbd>+<kbd>V</kbd></td><td>copy the four values of a selection, paste them on one or several</td></tr>
  <tr><td><i>where it shows</i></td><td>in the player while trimming, the film preview and the export. Clips, the list and the timeline show them as recorded; cards and text are never graded</td></tr></table>
  <h3>Stabilization</h3><table>
  <tr><td>🎯 <i>Stabilize</i></td><td>while trimming or in the film preview: how steady this selection becomes (0 = off). It shows at once; the first time, tripcut measures the camera's movement for a few seconds. The picture is zoomed in a little to hide its moving edges: the text next to the slider says how much. Hold <kbd>C</kbd> to compare</td></tr>
  <tr><td><i>several rows</i></td><td>🎯 Stabilize in the bar: all of them at 50, or off again</td></tr></table>
  <h3>Sound and music</h3><table>
  <tr><td><kbd>F</kbd></td><td>a selection's camera sound: 🔊 Feature (full; the music goes down under it) → 🔉 Background (quieter) → 🔇 Mute. On the Film screen and in the player</td></tr>
  <tr><td>🔊 <i>Sound</i></td><td>while trimming: the level ("default" follows 🎨 Style) and a fine volume, 0–200%</td></tr>
  <tr><td><i>+ Music 🎵</i></td><td>on the Film screen: put songs (mp3, m4a, wav, flac, ogg) in the project's <code>music\</code> folder, then add one at the selected piece. It plays until it ends or the next song crossfades in</td></tr>
  <tr><td><i>music row</i></td><td>drag a song to move it (it stays with the piece it starts at); its left edge to start later in the song, its right edge to stop it earlier; <kbd>Del</kbd> removes it. The waveform shows its fades and where it ducks</td></tr>
  <tr><td>🎨 <i>Style → Sound</i></td><td>default level, Background level, music volume, how far it ducks, song fades, loudness evened out at export (−14 LUFS)</td></tr>
  <tr><td><i>preview</i></td><td>the film preview plays the music with ducking and fades; above 100% and the loudness evening-out are heard only in the export</td></tr></table>
  <h3>Versions (backups)</h3><table>
  <tr><td><b>💾 Versions</b></td><td>save your work under a name, go back to an earlier version (what you have now is saved first), export a copy to keep on another disk, import one. tripcut also saves one by itself when you open the project and every 15 minutes while you change things</td></tr></table>
  <h3>Export the film</h3><table>
  <tr><td><kbd>E</kbd></td><td>open the export (or 🎬 Export film at the top): picture size, frame rate, format, quality, encoder, vertical clips, file name</td></tr>
  <tr><td><i>what goes in</i></td><td>the film as on the Film screen, in its order, with the rating filter you choose there; date captions and map cards included; cut from the original files</td></tr>
  <tr><td><i>while it runs</i></td><td>keep the page open while it draws the map cards; after that you can keep working (proxies wait). Stop keeps what is done; the next export reuses unchanged parts</td></tr>
  <tr><td><i>where</i></td><td><code>exports\</code> in the project folder; ▶ Watch or Show in folder when done</td></tr></table>
 </div></div></div></div>

<div id="modal" class="overlay" hidden><div class="box"></div></div>
<div id="toast"></div>
<script>
let S=null,L=null,J=null,CL={},ORDER=[],libVersion=-1,lastLoad=0,wasScanning=false,wasImporting=false,hovering=false;
let sel=null,hoverT=null;                 // selected card in the grid, time under the mouse
let VIEW='browse',selRow=null,SELLIST=[],minRating=0,dragId=null;  // VIEW: browse (Clips), film, gps (Map)
const UNDO=[],COVER={},manualSeen=new Set();
// player mode: 'browse' (a clip), 'edit' (trimming selection PL.mark) or 'film' (playing PL.seq in order)
const PL={id:null,rate:1,shuttle:0,last:0,pendingIn:null,cont:false,strip:false,t:0,drag:false,raf:0,
          mode:'browse',mark:null,seq:[],si:0,stopAt:null,edge:null,edgeOld:null};
const COLORS=['#4f8cff','#ff8a4f','#3fbf7f','#c46bff','#ffd04f','#ff6b9a'];
const RATES=[1,1.5,2,4];
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const q=v=>esc(JSON.stringify(v));  // a JS value inside an onclick="..." attribute
const fmt=s=>{s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60),r=s%60;return h?`${h}h ${m}m`:m?`${m}m ${String(r).padStart(2,'0')}s`:`${r}s`};
const fmtT=s=>{s=Math.max(0,Math.floor(s));return `${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`};
const fmtTC=t=>`${fmtT(t)}.${String(Math.floor((t%1)*100+1e-6)).padStart(2,'0')}`;  // m:ss.hundredths
const fmtOff=s=>{const sg=s<0?'-':'+';s=Math.abs(Math.round(s));return `${sg}${Math.floor(s/86400)}d ${Math.floor(s%86400/3600)}h ${Math.floor(s%3600/60)}m`};
const dayNum=d=>Date.UTC(...d.split('-').map((x,i)=>i==1?x-1:+x))/86400000;
const NICE={},nice=d=>NICE[d]??=new Date(d+'T00:00:00Z').toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short',year:'numeric',timeZone:'UTC'});
const col=name=>COLORS[Math.max(0,L.devices.findIndex(d=>d.name===name))%COLORS.length];
const snap=(c,t)=>{t=Math.max(0,Math.min(c.dur,t));return c.fps?Math.round(t*c.fps)/c.fps:t};
async function getJSON(u){return (await fetch(u)).json()}
async function api(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});return r.json()}
let toastTimer;function toast(msg){const t=$('toast');t.innerHTML=msg;t.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.classList.remove('show'),2600)}

// ---------- start page: open or create a project ----------
async function boot(){
  S=await getJSON('/api/state');
  if(!S.project){$('app').hidden=true;$('start').hidden=false;renderStart();return}
  $('start').hidden=true;$('app').hidden=false;$('pname').textContent=S.project.name;
  if(localStorage.getItem('tc-hint-hidden'))$('phint').hidden=true;
  renderSetup();if(!S.project.folders.length)$('setup').hidden=false;
  await load();poll();if(S.project.notice)alert(S.project.notice);
  if(!localStorage.getItem('tc-keys-shown')){localStorage.setItem('tc-keys-shown','1');showKeys()}}
function renderStart(){
  $('start').innerHTML=`<h1>tripcut</h1><p class="dim">A project keeps everything tripcut makes for one film: the list of footage folders, your date fixes, marks, previews and proxies. Your footage itself is never changed.</p>
  <p><button onclick="newProject()">New project…</button> <button onclick="openProject()">Open project…</button></p>
  <h2>Recent projects</h2>${S.recent.length?S.recent.map(r=>`<div class="recent">${r.exists?`<a href="#" onclick="openPath(${q(r.path)},false);return false"><b>${esc(r.name)}</b></a>`:`<b>${esc(r.name)}</b> <span class="flag">not found</span>`} <span class="dim">${esc(r.path)}</span></div>`).join(''):'<p class="dim">None yet.</p>'}`}
async function newProject(){
  const p=await pickFolder({title:'New project: choose where to put it, then name it',newName:true,ok:'Create project here'});
  if(p)openPath(p,true)}
async function openProject(){
  const p=await pickFolder({title:'Open project: choose its folder (marked "project")',ok:'Open this project'});
  if(p)openPath(p,false)}
async function openPath(path,create){const r=await api('/api/open',{path,create});if(r.error)alert(r.error);else location.reload()}
async function closeProject(){await api('/api/close',{});location.reload()}

// ---------- folder picker ----------
function pickFolder(opt){return new Promise(resolve=>{
  const m=$('modal'),box=m.querySelector('.box');m.hidden=false;
  const done=v=>{m.hidden=true;box.innerHTML='';resolve(v)};
  async function show(path){
    const b=await getJSON('/api/browse?path='+encodeURIComponent(path)+(opt.ext?'&ext='+encodeURIComponent(opt.ext):''));
    if(b.error){alert(b.error);return}
    box.innerHTML=`<h3>${esc(opt.title)}</h3><div class="path">${esc(b.path||'This computer')}</div>
     <div class="list">${b.parent!==null?`<div class="dir" data-p="${esc(b.parent)}">⬆ Up</div>`:''}
     ${b.dirs.map(d=>`<div class="dir" data-p="${esc(d.path)}">▸ ${esc(d.name)}${d.project?' <span class="badge" style="background:#3fbf7f">project</span>':''}</div>`).join('')}
     ${(b.files||[]).map(f=>`<div class="dir file" data-f="${esc(f.path)}">📄 ${esc(f.name)} <span class="dim">${(f.size/1048576).toFixed(f.size<1048576?2:0)} MB</span></div>`).join('')}
     ${b.dirs.length||(b.files||[]).length?'':`<div class="dim" style="padding:8px">${opt.ext?`No folders or ${esc(opt.ext)} files here.`:'No folders inside.'}</div>`}</div>
     ${opt.newName&&b.path?`<label>Name of the new project folder <input id="nn" value="tripcut_project" style="width:240px"></label>`:''}
     <div class="btns"><span class="dim">${opt.ext?`Click a ${esc(opt.ext)} file to use it`:b.path?`${b.videos} video file(s) directly in this folder${b.project?' · this is a tripcut project':''}`:'Pick a drive'}</span>
     <button id="mcancel">Cancel</button>${opt.ext?'':`<button id="mok" ${b.path?'':'disabled'}>${esc(opt.ok||'Use this folder')}</button>`}</div>`;
    box.querySelectorAll('.dir').forEach(e=>e.onclick=()=>e.dataset.f?done(e.dataset.f):show(e.dataset.p));
    if(opt.ext){$('mcancel').onclick=()=>done(null);return}
    $('mcancel').onclick=()=>done(null);
    $('mok').onclick=()=>{if(!opt.newName)return done(b.path);const n=$('nn').value.trim();if(n)done(b.path.replace(/[\\/]+$/,'')+b.sep+n)}}
  show(opt.start||'')})}

const MAP_ZOOM={zoomin:'zoom in from the whole trip',region:'zoom in from the area around',view:'zoom in from the view you chose',frame:'the view you chose, no zoom',trip:'whole trip',area:'close, no zoom'};  // how a map card's picture moves
const MAP_MOVE={clips:'the way from the clip before to the clip after',last:'the way from where the last map ended to the clip after',travel:'the way from the previous map card to the clip before',static:'just the position'};
// ---------- project & folders panel ----------
function renderSetup(){
  const P=S.project,st=P.settings;
  $('setup').innerHTML=`<button style="float:right" onclick="$('setup').hidden=true">✕ Close</button><h2>Footage folders <span class="dim">· the folders with your original clips</span></h2>
  ${P.folders.length?`<table>${P.folders.map(f=>`<tr><td><b>${esc(f.name)}</b></td><td class="dim">${esc(f.path)}</td>
   <td>${f.online?`${f.count} files`:'<span class="flag">not found (drive unplugged?)</span>'}</td>
   <td><button onclick="repoint(${q(f.name)})">Re-point…</button> <button onclick="removeFolder(${q(f.name)})">Remove</button></td></tr>`).join('')}</table>`
   :'<p class="dim">No footage folders yet. Add each folder that holds original clips (one per camera is fine).</p>'}
  <p><button onclick="addFolder()">Add footage folder…</button></p>
  <h2>Proxies <span class="dim">· small copies for smooth playback in the browser</span></h2>
  <label>Resolution <select id="ph" onchange="saveSettings()">${[540,720,1080].map(h=>`<option value="${h}" ${st.proxy_height==h?'selected':''}>${h}p</option>`).join('')}</select></label>
  <label>Encoder <select id="enc" onchange="saveSettings()"><option value="auto" ${st.encoder=='auto'?'selected':''}>Intel Quick Sync, CPU when it can't (faster)</option><option value="cpu" ${st.encoder=='cpu'?'selected':''}>CPU only (x264)</option></select></label>
  <h2>Stars <span class="dim">· how much a star keeps around the starred moment</span></h2>
  <label><input id="sb" type="number" min="0" max="60" step="0.5" value="${st.star_before}" style="width:60px" onchange="saveSettings()"> s before</label>
  <label><input id="sa" type="number" min="0" max="60" step="0.5" value="${st.star_after}" style="width:60px" onchange="saveSettings()"> s after</label>
  <span class="dim">(applies to new stars)</span>
  <h2>GPS track &amp; map cards <span class="dim">· a map of where you were, between selections in the film</span></h2>
  ${P.gps?`<p>Track: <b>${esc(P.gps.name)}</b> · ${P.gps.n.toLocaleString('en')} points kept (of ${(P.gps.points_read||0).toLocaleString('en')}) · ${P.gps.first} → ${P.gps.last}
     <button onclick="importGPX()">Replace…</button> <button onclick="removeGPX()">Remove</button></p>`
   :'<p class="dim">No GPS track yet. <button onclick="importGPX()">Import GPX file…</button> (read once, then kept in the project in a small form)</p>'}
  <div id="gpsjob" class="dim"></div>
  <label>New map cards last <input id="md" type="number" min="1" max="30" step="0.5" value="${st.map_dur}" style="width:56px" onchange="saveSettings()"> s</label>
  <label title="For the map cards you add from now on; each card can be changed in its editor">New map cards show <select id="ma" onchange="saveSettings()">${Object.entries(MAP_MOVE).map(([v,t])=>`<option value="${v}" ${st.map_new==v?'selected':''}>${t}</option>`).join('')}</select></label>
  <label>Zoom <select id="mz" onchange="saveSettings()">${Object.entries(MAP_ZOOM).filter(([v])=>v!='view'&&v!='frame'||st.map_view).map(([v,t])=>`<option value="${v}" ${st.map_zoom==v?'selected':''}>${t}</option>`).join('')}</select></label>
  <p><label>Trip track from <input id="mf" type="date" value="${st.map_from}" onchange="saveSettings()"> to <input id="mt" type="date" value="${st.map_to}" onchange="saveSettings()"></label>
   <span class="dim" id="gpsrange">${st.map_from||st.map_to?'':'(empty = worked out from your clips)'}</span></p>
  <p class="dim">Map images come from OpenStreetMap, with the OpenSeaMap sea marks on top. Each one is downloaded once, when a card needs it, and kept in the project (tiles folder).</p>
  <p class="dim">Project folder: ${esc(P.path)} · <a href="#" onclick="closeProject();return false">Close project</a></p>`}
async function refreshState(){S=await getJSON('/api/state');if(S.project)renderSetup()}
async function folderAction(body){const r=await api('/api/folders',body);if(r.error)alert(r.error);await refreshState();poll(true)}
async function addFolder(){
  const p=await pickFolder({title:'Add footage folder: choose a folder with original clips'});if(!p)return;
  const name=prompt('Short name for this folder inside the project (e.g. fuji, gopro, iphone):',p.split(/[\\/]/).filter(Boolean).pop()||'footage');
  if(name)folderAction({action:'add',path:p,name})}
async function repoint(name){
  const p=await pickFolder({title:`Re-point "${name}": choose where this folder is now`});
  if(p)folderAction({action:'repoint',name,path:p})}
function removeFolder(name){if(confirm(`Remove "${name}" from the project? Its clips disappear from the timeline. Nothing is deleted from disk.`))folderAction({action:'remove',name})}
async function saveSettings(){
  const s={proxy_height:+$('ph').value,encoder:$('enc').value,star_before:+$('sb').value,star_after:+$('sa').value,
    map_dur:+$('md').value,map_new:$('ma').value,map_zoom:$('mz').value,map_from:$('mf').value,map_to:$('mt').value};
  const r=await api('/api/settings',s);
  if(r.error)alert(r.error);else if(L){Object.assign(L.project,s);gpsRange();relist()}
  refreshState();poll(true)}
async function importGPX(){
  const f=await pickFolder({title:'Import GPS track: open the folder with your .gpx file, then click the file',ext:'.gpx'});
  if(!f)return;const r=await api('/api/gps',{action:'import',path:f});
  if(r.error)return alert(r.error);toast('Reading the GPX file… (a large file takes a minute or two)');poll()}
async function removeGPX(){if(!confirm('Remove the GPS track from the project? Map cards stay, but show no map until you import a track again.'))return;
  await api('/api/gps',{action:'remove'});GPS=null;await refreshState();load()}

// ---------- background jobs ----------
let pollTimer=null;
async function poll(){
  clearTimeout(pollTimer);
  try{const watch=!$('player').hidden&&PL.strip?PL.id:'';
    J=await getJSON('/api/jobs'+(watch?'?watch='+watch:''));if(!J.error){renderJobs();
    if(watch&&J.watch&&PL.id===watch&&PL.strip&&!$('player').hidden){CL[watch].proxy=true;openPlayer(watch,PL.t,false);toast('The proxy is ready: playback with sound')}
    const ended=wasScanning&&!J.scan.running;wasScanning=J.scan.running;
    if(ended)refreshState();
    const gj=J.gps||{};if($('gpsjob'))$('gpsjob').innerHTML=gj.running?`Reading ${esc(gj.name||'GPX')}… ${Math.round(gj.progress*100)}%`:gj.error?`<span class="flag">${esc(gj.error)}</span>`:'';
    if(wasImporting&&!gj.running){await refreshState();await load();toast(gj.error?esc(gj.error):'GPS track imported: add map cards with <kbd>M</kbd> in Film')}
    wasImporting=!!gj.running;
    const xj=J.export||{};if(!$('exportdlg').hidden)renderExportProgress();
    if(EXP.was&&!xj.running)toast(xj.phase=='done'?`🎬 The film is ready: ${esc(xj.name)}`:esc(xj.error||'Export ended'));
    EXP.was=!!xj.running;
    const typing=document.activeElement&&document.activeElement.classList.contains('sname');
    if(J.version!==libVersion&&!J.scan.running&&!hovering&&!typing&&!dragId&&$('player').hidden&&(ended||Date.now()-lastLoad>10000))await load()}}catch(e){}
  pollTimer=setTimeout(poll,J&&J.export&&J.export.running?1000:2000)}
function renderJobs(){
  let t;
  if(J.scan.running)t=`Reading footage info… ${J.scan.done}/${J.scan.total}`;
  else{const s=J.strips,p=J.proxies,cur=J.current;
    t=`Previews ${s.done}/${s.total} · Proxies (${J.settings.proxy_height}p) ${p.done}/${p.total}`;
    if(cur)t+=` · now: ${{proxy:'proxy',stab:'camera movement'}[cur.kind]||'preview'} of ${esc(cur.name)}${cur.progress!=null?` ${Math.round(cur.progress*100)}%`:''}`;
    if(J.speed)t+=` · proxies at ${J.speed.toFixed(1)}× real time`;
    if(J.eta&&!J.paused)t+=` · about ${fmt(J.eta)} left`;
    const f=s.failed+p.failed;if(f)t+=` · <span class="flag">${f} failed (see the terminal)</span>`;
    if(!cur&&s.done+s.failed==s.total&&p.done+p.failed==p.total&&s.total)t+=' · all done'}
  if(J.gps&&J.gps.running)t+=` · reading GPX ${Math.round(J.gps.progress*100)}%`;
  const x=J.export||{};if(x.running)t=`<a href="#" onclick="openExport();return false">🎬 Exporting the film ${Math.round((x.progress||0)*100)}%${x.eta?`, about ${fmt(x.eta)} left`:''}</a> · ${t}`;
  const s=J.strips,p=J.proxies,left=s.total-s.done-s.failed+p.total-p.done-p.failed,bad=s.failed+p.failed;  // in the bar: a few words, and only while something goes on
  $('jobs').innerHTML=x.running?`🎬 ${Math.round((x.progress||0)*100)}%${x.eta?` · ${fmt(x.eta)} left`:''}`:J.scan.running?`⏳ reading footage ${J.scan.done}/${J.scan.total}`:J.paused&&left?`⏸ background work paused · ${left} to do`:left||J.current?`⏳ preparing clips${left?` · ${left} to do`:''}${J.eta?` · ${fmt(J.eta)}`:''}`:bad?`<span class="flag">⚠ ${bad} clips could not be prepared</span>`:'';
  $('jobsd').innerHTML=`${t}${J.paused?' · <b>paused</b>':''}<button onclick="pauseJobs(${!J.paused})">${J.paused?'Resume':'Pause'}</button>`}
function menuOpen(){$('gmenu').hidden=false;setTimeout(()=>document.addEventListener('mousedown',menuOut))}
function menuOut(e){if(!e.target.closest('#gmenu,#menub,#jobs'))menuClose()}
function menuClose(){$('gmenu').hidden=true;document.removeEventListener('mousedown',menuOut)}
async function pauseJobs(v){await api('/api/jobs',{paused:v});poll()}

// ---------- marks, seen, junk (saved at once, with undo) ----------
// A mark (star or range) is a "selection": a piece that can go in the film. MK finds one by id.
let MK={};
const sortMarks=c=>c.marks.sort((a,b)=>a.in-b.in);
async function addMark(m,undoable=true){
  const r=await api('/api/marks',{action:'add',mark:m});
  if(r.error){toast(esc(r.error));return null}
  const c=CL[m.clip],mk={...r.mark,clip:m.clip};MK[mk.id]=mk;
  c.marks=c.marks.filter(x=>x.id!==mk.id).concat([mk]);sortMarks(c);
  if(undoable)UNDO.push({label:'range',undo:()=>delMark(m.clip,mk.id,false)});
  changed(m.clip);return mk}
async function delMark(cid,mid,undoable=true){
  const c=CL[cid],m=c.marks.find(x=>x.id===mid),oldOrder=(L.order||[]).slice();
  const r=await api('/api/marks',{action:'delete',id:mid});if(r.error)return toast(esc(r.error));
  c.marks=c.marks.filter(x=>x.id!==mid);delete MK[mid];L.order=(L.order||[]).filter(x=>x!==mid);
  if(undoable&&m)UNDO.push({label:'delete',undo:async()=>{await addMark({...m,clip:cid},false);if(oldOrder.length)await setOrder(oldOrder,false)}});
  changed(cid)}
async function updateMark(id,fields,undoable=true,old=null){  // in / out / name / rating
  const m=MK[id];if(!m)return null;
  if(!old){old={};for(const k in fields)old[k]=m[k]}
  const r=await api('/api/marks',{action:'update',id,fields});
  if(r.error){Object.assign(m,old);changed(m.clip);toast(esc(r.error));return null}
  Object.assign(m,r.mark);sortMarks(CL[m.clip]);
  if(PL.mode=='edit'&&PL.mark===id)PL.stopAt=m.out;
  if(PL.mode=='film'&&PL.mark===id&&!$('player').hidden)PL.stopAt=m.out-(PL.trOut&&OVERLAP(PL.trOut.type)?PL.trOut.d*spdOf(m):0);  // film preview follows the new out point
  if(undoable)UNDO.push({label:'change',undo:()=>updateMark(id,old,false)});
  changed(m.clip);if('over' in fields||['in','out','spd'].some(k=>k in fields)&&(isTop(m)||topsOf(id).length))resync();else if(PL.mode=='film'&&!$('player').hidden)musPrep();return m}
async function together(steps){  // several changes at once, all or none: [{path, action, …}]
  const r=await api('/api/together',{steps});if(r.error){toast(esc(r.error));return false}
  const cl=new Set();steps.forEach((s,i)=>{const x=r.results[i];
    if(s.path=='/api/music')Object.assign(L.music.find(m=>m.id===s.id),x.music);
    else if(s.path=='/api/cards'){const k=CD[s.id].kind;Object.assign(CD[s.id],x.card,{kind:k})}
    else if(s.action=='order')L.order=s.ids;
    else if(s.action=='delete'){const m=MK[s.id],c=CL[m.clip];c.marks=c.marks.filter(y=>y.id!==s.id);delete MK[s.id];L.order=(L.order||[]).filter(y=>y!==s.id);cl.add(c)}
    else if(s.action=='add'){const c=CL[s.mark.clip],m={...x.mark,clip:c.id};MK[m.id]=m;c.marks.push(m);cl.add(c)}
    else{Object.assign(MK[s.id],x.mark);cl.add(CL[MK[s.id].clip])}});
  for(const c of cl){sortMarks(c);updateCard(c.id)}relist();return true}
// ----- ✂ taking a part out of a selection: it becomes two, and what is on top stays on its moment
function cutHere(){  // X: first press = where the part starts, second = where it ends (either way round)
  const m=MK[PL.mark];if(!m||PL.card)return;if(PL.tail)return toast('This is the rest of a clip on top: go to the clip itself to cut it');
  const t=Math.max(m.in,Math.min(m.out,snap(CL[m.clip],cur())));
  if(!PL.cutA||PL.cutA.id!==m.id){PL.cutA={id:m.id,t};drawHead();return toast('✂ Go to the other end of the part to remove, then press <kbd>X</kbd> again · <kbd>Esc</kbd> cancels')}
  const a=PL.cutA.t;if(Math.abs(a-t)<.03)return toast('Go to the other end of the part first · <kbd>Shift</kbd>+<kbd>X</kbd> only splits here · <kbd>Esc</kbd> cancels');
  PL.cutA=null;drawHead();return cutPart(m.id,Math.min(a,t),Math.max(a,t))}
function cutCancel(){PL.cutA=null;drawHead();toast('Nothing was cut')}
function splitHere(){const m=MK[PL.mark];if(!m||PL.card||PL.tail)return;PL.cutA=null;const t=snap(CL[m.clip],cur());
  if(t-m.in<.2||m.out-t<.2)return toast('Too close to the start or the end of the selection to split it');return cutPart(m.id,t,t)}
async function cutPart(id,a,b){  // takes a..b (s of the clip) out of selection id; a = b: only splits it
  const m=MK[id],sp=spdOf(m),say=`${((b-a)/sp).toFixed(1)} s removed`,on=!$('player').hidden,play=on&&!PL.strip&&!V().paused;
  const left=a-m.in,right=m.out-b;
  if(left<.2&&right<.2)return toast('That is the whole selection: <kbd>Del</kbd> deletes it');
  if(left<.2||right<.2){if(await updateMark(id,left<.2?{in:b}:{out:a})){if(on)seek(left<.2?b:a-.04);toast(`✂ ${say} at the ${left<.2?'start':'end'}${CTRLZ}`)}return}
  const nid='cut'+Math.random().toString(16).slice(2,12),tx=m.tx,part=tx&&tx.text&&(tx.from||tx.to),d=b-m.in;
  const tx1=!part?tx:tx.from>=left?null:{...tx,to:tx.to&&tx.to<left?tx.to:0},tx2=!part?tx:tx.to&&tx.to<=d?null:{...tx,from:Math.max(0,(tx.from||0)-d),to:tx.to?tx.to-d:0};
  const M='/api/marks',upd=(x,f)=>({path:isCard(x)?'/api/cards':M,action:'update',id:x.id,fields:f}),go=[],back=[];
  const old=(L.order||[]).slice(),ids=allOrder().map(x=>x.id);
  go.push(upd(m,{out:a,tx:tx1||null}),{path:M,action:'add',mark:{...m,id:nid,kind:'range',t:b,in:b,tx:tx2||null,caption:m.caption===true?false:m.caption,ctext:'',tr:{type:'cut',dur:.5},over:isTop(m)?{...m.over,after:id}:null}});
  const moved=new Set();let late=null,n=0,past=null;
  const over=(x,o)=>{go.push(upd(x,{over:o}));back.push(upd(x,{over:{...x.over}}))};
  if(isTop(m))for(const f of followers(id))over(f,{...f.over,after:nid});
  for(const x of topsOf(id)){const s=topAt(x),l=leadOf(x);if(s<a-.002){if(s+itemLen(x)*sp>a+.05)past=x;continue}  // starts before the cut: stays on the first part
    const gone=s<b-.002,after=l&&moved.has(l.id)?l.id:gone&&late?late:null;  // it started in the part removed: goes to the start of what follows, one after the other
    over(x,{...x.over,host:nid,at:Math.max(s,b),after});moved.add(x.id);if(gone){late=x.id;n++}}
  for(const u of L.music||[])if(u.at===id&&(u.shift||0)*sp>=left-.001){go.push({path:'/api/music',action:'update',id:u.id,fields:{at:nid,shift:Math.max(0,u.shift-d/sp)}});back.push({path:'/api/music',action:'update',id:u.id,fields:{at:id,shift:u.shift}})}
  const t1=chrono(m),t2=t1+(b-m.in);
  if(old.length||allOrder().some(x=>x!==m&&!isTop(x)&&chrono(x)>=t1&&chrono(x)<=t2)){ids.splice(ids.indexOf(id)+1,0,nid);go.push({path:M,action:'order',ids})}
  back.push({path:M,action:'delete',id:nid},upd(m,{out:m.out,tx:m.tx||null}),{path:M,action:'order',ids:old});
  if(on)pause();if(!await together(go))return;
  const show=(x,t)=>{if($('player').hidden){if(VIEW!='browse')selectRow(x,true);return}
    if(PL.mode!='browse'){openEdit(x);seek(t);if(play&&!PL.card){PL.auto=true;if(!V().onloadedmetadata)V().play()}}};
  UNDO.push({label:'cut',undo:async()=>{if(!await together(back))throw Error('not undone');show(id,a-.04)}});
  show(nid,b);const k=moved.size;
  toast(`✂ ${b>a?say:'Split in two'}${k?` · ${k} clip${k==1?'':'s'} on top went along with the second part${n?`, ${n} of them started in the part removed and now start${n==1?'s':''} right after it`:''}`:''}${past?` · <b>${esc(nameOf(past))}</b> runs past the cut: it plays to its end before the second part starts`:''}${CTRLZ}`)}
async function setOrder(ids,undoable=true){  // film order ([] = by date)
  const old=(L.order||[]).slice();
  const r=await api('/api/marks',{action:'order',ids});if(r.error)return toast(esc(r.error));
  L.order=ids;if(undoable)UNDO.push({label:'order',undo:()=>setOrder(old,false)});
  relist();updateSummary()}
async function wholeClip(cid){  // a range covering the whole clip (or, while trimming, stretch the selection)
  if(!cid)return;const c=CL[cid];
  if(!$('player').hidden&&trimming()&&MK[PL.mark]){await updateMark(PL.mark,{in:0,out:c.dur});return toast('The selection now covers the whole clip')}
  const m=await addMark({clip:cid,kind:'range',t:0,in:0,out:c.dur});
  if(m)toast(`<span style="color:var(--range)">▭</span> Whole clip selected: ${esc(c.name)} (${fmt(c.dur)}) · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
async function setFlag(cid,field,value,undoable=true){
  const r=await api('/api/clipflag',{id:cid,field,value});if(r.error)return toast(esc(r.error));
  CL[cid][field]=value;
  if(undoable)UNDO.push({label:field,undo:()=>setFlag(cid,field,!value,false)});
  changed(cid)}
function toggleFlag(cid,field){
  if(!cid)return;const v=!CL[cid][field];
  if(field=='seen')manualSeen.add(cid);
  setFlag(cid,field,v);toast(field=='seen'?(v?'✓ Marked seen':'Marked not seen'):(v?'Marked as junk: hidden from the grid':'No longer junk'))}
async function undo(){const u=UNDO.pop();if(!u)return toast('Nothing to undo');try{await u.undo()}catch(e){return toast('⚠ Could not undo: the connection to tripcut failed. Is it still running?')}toast('Undone')}
async function star(cid,t){  // S: an ordinary range, its in and out set for you around this moment
  const c=CL[cid];t=snap(c,t);
  const m=await addMark({clip:cid,kind:'range',t,in:snap(c,t-L.project.star_before),out:snap(c,t+L.project.star_after)});
  if(m)toast(`<span style="color:var(--range)">▭</span> Range ${fmtT(m.in)}–${fmtT(m.out)} around ${fmtT(t)} in ${esc(c.name)} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
function cover(cid,sec){  // remembers which seconds of a clip you have seen; ~80% = seen
  const c=CL[cid];if(!c||c.seen||manualSeen.has(cid))return;
  const s=COVER[cid]||(COVER[cid]=new Set());s.add(sec);
  if(s.size>=0.8*Math.max(1,Math.ceil(c.dur))){manualSeen.add(cid);setFlag(cid,'seen',true,false)}}
function changed(cid){updateCard(cid);if(!$('player').hidden&&PL.id===cid)drawPlayer();relist()}

// ---------- timeline ----------
async function load(){
  const r=await getJSON('/api/library');if(r.error)return;
  L=r;libVersion=L.version;lastLoad=Date.now();CL={};MK={};CD={};
  L.clips.forEach(c=>{CL[c.id]=c;c.marks.forEach(m=>{m.clip=c.id;MK[m.id]=m})});
  (L.cards||[]).forEach(c=>CD[c.id]={...c,kind:c.type=='title'?'title':'map'});
  render();relist();if((L.music||[]).length&&!MUS.files)loadMusic().then(relist);
  const had=GPS&&GPS.key;await loadGPS();if(GPS&&GPS.key!==had)relist();if(VIEW=='gps')renderGps()}
async function saveProject(){const r=await api('/api/project',{trip_start:$('ts').value,trip_end:$('te').value,tz:$('tz').value||0});if(r.error)alert(r.error);load()}
async function reset(device){
  const r=await api('/api/reset',{device});if(r.error)return toast(esc(r.error));
  dateUndo(device,r.undo);await load();toast('Date corrections removed · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo')}
async function resetStep(device,step){
  const r=await api('/api/reset',{device,step});if(r.error)return toast(esc(r.error));
  dateUndo(device,r.undo);await load();toast('Clock change removed · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo')}
// was clip c recorded at or after clip s (same camera)? As is_after on the server
function isAfter(c,s){const a=c.num,b=s.num;
  if(a!=null&&b!=null&&a!=b)return Math.abs(a-b)<5000||Math.max(a,b)>9999?a>b:a<b;return c.raw>=s.raw}
function dateUndo(device,to){UNDO.push({label:'date',undo:async()=>{const r=await api('/api/reset',{device,to});if(r.error)toast(esc(r.error));await load();if(!$('player').hidden)drawPlayer()}})}
function jump(day){const e=$('day-'+day);if(e)e.scrollIntoView({behavior:'smooth',block:'start'})}
function visible(c){const f=$('flt').value;return ($('showjunk').checked||!c.junk)&&(f=='all'||(f=='unseen'&&!c.seen)||(f=='marked'&&c.marks.length>0))}
function select(id,scroll){
  if(sel!==id){document.querySelectorAll('.card.sel').forEach(e=>e.classList.remove('sel'));sel=id;
    document.querySelectorAll(`[data-card="${id}"]`).forEach(e=>e.classList.add('sel'))}
  if(scroll){const e=$('timeline').querySelector(`[data-card="${id}"]`);if(e)e.scrollIntoView({block:'center'})}}
function hov(e,el){
  hovering=true;
  const id=el.closest('.card').dataset.card,c=CL[id],r=el.getBoundingClientRect();
  const f=Math.min(.9999,Math.max(0,(e.clientX-r.left)/r.width));
  select(id);hoverT=f*c.dur;
  const s=c.strip,w=el.parentNode.querySelector('.wave i');
  if(w){w.style.display='block';w.style.left=(f*100)+'%'}
  if(!s)return;
  const i=Math.min(s.n-1,Math.floor(f*s.n)),sc=el.querySelector('.sc'),W=r.width,H=r.height;
  if(!sc.style.backgroundImage)sc.style.backgroundImage=`url('/strip/${c.id}.jpg?v=${s.v}')`;
  sc.style.display='block';sc.style.backgroundSize=`${s.cols*W}px ${s.rows*H}px`;
  sc.style.backgroundPosition=`${-(i%s.cols)*W}px ${-Math.floor(i/s.cols)*H}px`;
  const tc=el.querySelector('.tc');tc.style.display='block';tc.textContent=`${fmtT(i*s.interval)} / ${fmtT(c.dur)}`;
  cover(id,Math.floor(i*s.interval))}
function unhov(el){hovering=false;hoverT=null;el.querySelectorAll('.sc,.tc').forEach(x=>x.style.display='none');const w=el.parentNode.querySelector('.wave i');if(w)w.style.display='none'}
function markBits(c,act,all){  // act: the range being edited gets white drag handles; all: every range can be dragged by its edges (they show under the mouse)
  if(!c.dur)return'';const p=t=>(100*t/c.dur).toFixed(3);
  return c.marks.map(m=>{const on=m.id===act,k=`class="hd ${on?'':'soft '}`,h=on||all?`<div ${k}l" data-e="in" data-m="${m.id}" title="Drag to move the in point"></div><div ${k}r" data-e="out" data-m="${m.id}" title="Drag to move the out point"></div>`:'';
    return `<div class="mk r ${on?'act':''}" style="left:${p(m.in)}%;width:${p(m.out-m.in)}%">${h}</div>`}).join('')}
const isWhole=(m,c)=>m.in<=0.01&&m.out>=c.dur-0.05;
const markLabel=(m,c)=>isWhole(m,c)?`<span style="color:var(--range)">▭</span> whole clip${spdTag(m)}`:`<span style="color:var(--range)">▭</span> ${fmtT(m.in)}–${fmtT(m.out)}${spdTag(m)}`;
function card(c){
  const s=c.strip,ranges=c.marks.length;
  return `<div class="card ${c.flags.length?'warn':''} ${c.junk?'junk':''} ${c.id===sel?'sel':''}" data-card="${c.id}">
  <div class="pic ${s?'scrub':''}" onmousemove="hov(event,this)" onmouseleave="unhov(this)" onclick="openClip(${q(c.id)},hoverT||0)">
   <img loading="lazy" src="/thumb/${c.id}.jpg" alt="">${s?'<div class="sc"></div><div class="tc"></div>':''}
   <div class="st">${c.seen?'<span title="seen">✓</span>':''}${ranges?`<span style="color:var(--range)">▭${ranges}</span>`:''}${c.junk?'<span>junk</span>':''}</div></div>
  <div class="wave" ${c.wave?`style="background-image:url('/wave/${c.id}.png?v=${s.v}')"`:''}><i></i>${markBits(c)}</div>
  <div class="m"><span class="badge" style="background:${col(c.dev)}">${esc(c.dev)}</span> <b>${c.day.slice(5)} ${c.time}</b> · ${fmt(c.dur)}
  <div class="n" title="${esc(c.rel)}">${esc(c.name)}${c.parts>1?` (+${c.parts-1} parts)`:''}</div>
  <div class="dim">${c.w}×${c.h} · ${+c.fps}fps${c.gps?' · GPS':''} · ${c.proxy?'proxy ready':'proxy pending'}</div>
  ${c.flags.map(f=>`<div class="flag">⚠ ${esc(f)}</div>`).join('')}
  <div class="acts"><button onclick="startDate(${q(c.id)})" title="Change when this clip was recorded: type it, or click the place on the map (W)">Fix date</button></div></div></div>`}
function dayStat(day){
  const cs=L.clips.filter(c=>c.day===day&&!c.junk),st=cs.reduce((n,c)=>n+c.marks.length,0);
  return `· ${cs.length} clips · ${fmt(cs.reduce((s,c)=>s+c.dur,0))} · ${cs.filter(c=>c.seen).length}/${cs.length} seen${st?` · <span style="color:var(--star)">${st} mark${st>1?'s':''}</span>`:''}`}
function updateSummary(){
  const S2=L.summary,ok=L.clips.filter(c=>!c.junk),mk=ok.reduce((n,c)=>n+c.marks.length,0),junk=L.clips.length-ok.length;
  $('selcount').textContent=mk?`(${mk})`:'';
  $('summary').innerHTML=`${S2.count} clips · ${fmt(S2.total_dur)} · ${S2.first||'-'} → ${S2.last||'-'} · ${ok.filter(c=>c.seen).length}/${ok.length} seen · ${mk} mark${mk==1?'':'s'}${junk?` · ${junk} junk`:''}`}
function updateCard(id){
  const c=CL[id],els=document.querySelectorAll(`[data-card="${id}"]`);
  if(!els.length){if(visible(c))render();return}
  hovering=false;  // the card under the mouse is replaced: its mouseleave never fires
  if(!visible(c)){hoverT=null;ORDER=ORDER.filter(x=>x!==id)}
  els.forEach(e=>{if(visible(c))e.outerHTML=card(c);else e.remove()});
  const ds=$('day-'+c.day);if(ds)ds.querySelector('.ds').innerHTML=dayStat(c.day);
  updateSummary()}
function render(){
  const P=L.project,S2=L.summary;
  updateSummary();
  if(document.activeElement.tagName!=='INPUT'){$('ts').value=P.trip_start;$('te').value=P.trip_end;$('tz').value=P.tz}
  document.querySelectorAll('.starb').forEach(e=>e.textContent=P.star_before);document.querySelectorAll('.stara').forEach(e=>e.textContent=P.star_after);
  const byDay={};L.clips.forEach(c=>byDay[c.day]=(byDay[c.day]||0)+c.dur);
  const a=P.trip_start||S2.first,b=P.trip_end||S2.last;let bars=[];
  if(a&&b)for(let d=dayNum(a);d<=dayNum(b)&&bars.length<800;d++){const k=new Date(d*86400000).toISOString().slice(0,10);bars.push([k,byDay[k]||0])}
  const mx=Math.max(1,...bars.map(x=>x[1]));
  $('hist').innerHTML=bars.map(([k,v])=>`<div class="bar ${v?'':'empty'}" title="${k}: ${v?fmt(v):'no footage'}" style="height:${v?Math.max(4,v/mx*100):3}%" onclick="jump('${k}')"></div>`).join('');
  const outside=L.clips.filter(c=>!bars.some(x=>x[0]===c.day)).length;
  $('histnote').textContent=`Footage per day${outside?` · ${outside} clip(s) fall outside this range`:''}`;
  $('devices').innerHTML=L.devices.map(d=>`<div class="dev"><span class="badge" style="background:${col(d.name)}">${esc(d.name)}</span>
   <b>${d.count} clips · ${fmt(d.dur)}</b><small>clock correction ${fmtOff(d.offset)}${d.overrides?` · ${d.overrides} single fix(es)`:''}</small>${d.steps.map(s=>`<small>from ${esc(s.name)} (${s.count} clips): ${fmtOff(s.add)} <button onclick="resetStep(${q(d.name)},${q(s.clip)})" title="Remove this clock change" style="font-size:10px;padding:0 5px">✕</button></small>`).join('')}
   ${(d.offset||d.overrides||d.steps.length)?`<br><button onclick="reset(${q(d.name)})" style="font-size:11px;margin-top:4px">Undo corrections</button>`:''}</div>`).join('');
  const vis=L.clips.filter(visible);ORDER=vis.map(c=>c.id);
  const flagged=vis.filter(c=>c.flags.length);
  $('attention').innerHTML=flagged.length?`<h2>Needs attention <span class="dim">· ${flagged.length} clip(s). Use "Fix date" on a clip you know the real time of.</span></h2><div class="cards scroll">${flagged.map(card).join('')}</div>`:'';
  const days=[];vis.forEach(c=>{const d=days[days.length-1];if(d&&d.day===c.day)d.clips.push(c);else days.push({day:c.day,clips:[c]})});
  let html='',prev=null;
  for(const d of days){
    if(prev){const g=dayNum(d.day)-dayNum(prev)-1;if(g>0)html+=`<div class="gap">${g} day${g>1?'s':''} without footage</div>`}
    const dn=P.trip_start?dayNum(d.day)-dayNum(P.trip_start)+1:null;
    html+=`<h2 id="day-${d.day}">${nice(d.day)} <span class="dim">${dn&&dn>0?`· Day ${dn} `:''}<span class="ds">${dayStat(d.day)}</span></span></h2><div class="cards">${d.clips.map(card).join('')}</div>`;
    prev=d.day}
  $('timeline').innerHTML=html||`<p class="dim">${!S.project.folders.length?'Add a footage folder in "Project & folders" to start.':L.clips.length?'No clips match this filter.':'No clips found yet.'}</p>`}

// ---------- player ----------
const V=()=>$('pv');
const cur=()=>PL.card?PL.cel:PL.strip?PL.t:V().onloadedmetadata?PL.seekTo:V().currentTime;  // PL.card: a map card is showing (PL.cel s into it)
// the range I / O move: the current selection, or in Clips the one you clicked (unless a new range is being made)
const moving=()=>trimming()?MK[PL.mark]:PL.pendingIn==null?MK[PL.pick]:null;
// PL.mode: 'browse' = a clip from Clips; 'film' = a piece of the film, with everything that shows or sounds over it;
// 'edit' = a selection by itself: a clip on top (or one hidden by the rating filter, or without its proxy yet)
const trimming=()=>PL.mode=='edit'||PL.mode=='film';
const playing=()=>PL.card?!!PL.cplay:PL.shuttle>0||!PL.strip&&(!V().paused||!!V().onloadedmetadata&&!!PL.auto);
PL.go=true;PL.eye=true;  // go: on to the next piece at the end of this one (else it stops there); eye: the clips on top, the music and the sound levels of the film (else only the clip itself)
function drawSwitches(){
  $('pgo').innerHTML=PL.go?'⏩ Goes on':'⏹ Stops at end';$('pgo').title=PL.go?'At the end of this one, the film goes on with the next. Click: stop there':'At the end of this one, it stops. Click: go on with the next, like the film';
  $('peye').innerHTML=PL.eye?'👁 Film':'👁 Only this clip';$('peye').classList.toggle('on',PL.eye);$('peye').title=PL.eye?'You see and hear the film: clips on top, music, sound levels. Click: only this clip, with its full sound':'Only this clip, with its full sound. Click: with the clips on top and the music, as in the film'}
function setMode(mode){$(mode=='browse'?'pleft':'pmarksin').append($('pmarks'));PL.mode=mode;if(mode!='film')filmFx(null);document.body.classList.toggle('mode-edit',mode=='edit');document.body.classList.toggle('mode-film',mode=='film')}
function openClip(id,t){setMode('browse');PL.mark=null;PL.stopAt=null;openPlayer(id,t,false)}  // from Clips
function openPlayer(id,t,autoplay){
  const c=CL[id];if(!c)return;
  leaveCard();stopShuttle();PL.id=id;PL.pendingIn=null;PL.pick=null;select(id,true);
  $('player').hidden=false;$('keys').hidden=true;document.body.classList.add('playing');
  const v=V();
  if(c.proxy){
    PL.strip=false;v.hidden=false;$('pstrip').hidden=true;$('pmsg').hidden=true;
    v.src='/proxy/'+id+'.mp4';setRate();
    PL.seekTo=t;PL.auto=autoplay;  // (seek and endDate change them until the video is loaded)
    v.onloadedmetadata=()=>{v.onloadedmetadata=null;v.currentTime=Math.min(PL.seekTo,Math.max(0,v.duration-0.05));if(PL.auto)v.play()}}
  else{
    PL.strip=true;v.pause();v.removeAttribute('src');v.load();v.hidden=true;$('pstrip').hidden=false;PL.t=t;
    $('pmsg').hidden=false;$('pmsg').textContent=c.strip?'Proxy not ready yet: it is being made next. Scrub here meanwhile (no sound).':'Preview and proxy not ready yet: being made next.';
    api('/api/prioritize',{id});poll()}
  drawPlayer();
  cancelAnimationFrame(PL.raf);PL.raf=requestAnimationFrame(tick)}
function closePlayer(){
  leaveCard();stopShuttle();PL.stopAt=null;filmFx(null);const v=V();v.onloadedmetadata=null;v.pause();v.removeAttribute('src');v.load();PL.back=PL.tsel=null;
  $('player').hidden=true;document.body.classList.remove('playing');cancelAnimationFrame(PL.raf);$('pmini').hidden=true;$('pcap').hidden=true;
  if(VIEW=='film'){relist();if(PL.mode!='browse'&&IT(PL.mark))selectRow(PL.mark,true)}
  else if(PL.id)select(PL.id,true)}
function renderHint(){
  const h=$('phint');if(localStorage.getItem('tc-hint-hidden')){h.hidden=true;return}
  const k=(keys,txt)=>`<span>${keys.split(' ').map(x=>`<kbd>${x}</kbd>`).join('')} ${txt}</span>`;
  const items=PL.card?[k('Space','play / pause'),k('P','from the start'),k('↑ ↓','piece before / after'),k('M','another map card after this'),k('Del','delete'),k('Esc',PL.back?'back to the clip below':'close')]
    :trimming()?[k('Space','play / pause'),k('J K L','back / pause / faster'),k(', .','one frame'),k('← →','5 s'),k('↑ ↓','piece before / after'),k('I O','in / out here'),k('X','cut out a part'),k('B','put on top'),k('1 – 5','rate'),k('Esc',PL.back?'back to the clip below':'close')]
    :MK[PL.pick]?[k('I O','move in / out here'),k('⇧I','new range'),k('Space','play/pause'),k('J K L','back/pause/forward'),k(', .','frame'),k('← →','5 s'),k('Ctrl Z','undo'),k('Esc','let go of this range')]
    :[k('Space','play/pause'),k('J K L','back/pause/forward'),k(', .','frame'),k('← →','5 s'),k('↑ ↓','clip'),k('S','automatic range'),k('I O','range'),k('A','whole clip'),k('Ctrl Z','undo')];
  h.innerHTML=items.join('')+`<a href="#" onclick="showKeys();return false">all keys <kbd>?</kbd></a><a href="#" onclick="hideHint();return false" style="margin-left:auto">hide this bar</a>`}
function drawPlayer(){
  if(PL.card)return drawCardPlayer();
  const c=CL[PL.id],am=PL.mode!='browse'?MK[PL.mark]:null;
  $('pmode').innerHTML=isTop(am)?`${PL.back?`<button onclick="playerBack()" title="Back to the clip below (Esc)">◀ Back to ${esc(nameOf(MK[am.over.host]))}</button> `:''}⬆ On top`:am?`Film ${seqPos()}`:'';
  if(am){$('pmode').innerHTML+=am.name?` · ${esc(am.name)}`:'';if(document.activeElement!==$('pnm'))$('pnm').value=am.name||'';$('prate').innerHTML=rateHtml(am);if(document.activeElement!==$('pctext'))$('pctext').value=am.ctext||''}
  renderHint();
  $('pdev').innerHTML=`<span class="badge" style="background:${col(c.dev)}">${esc(c.dev)}</span>`;
  const dayClips=ORDER.filter(x=>CL[x].day===c.day),k=dayClips.indexOf(c.id)+1;
  $('pinfo').innerHTML=`<b>${nice(c.day)} ${c.time}</b> · ${esc(c.name)}${c.parts>1?` (+${c.parts-1} parts)`:''} · ${fmt(c.dur)}${k?` · <span class="dim">clip ${k} of ${dayClips.length} this day</span>`:''}${c.flags.length?` · <span class="flag">⚠ ${esc(c.flags.join(', '))}</span>`:''}`;
  $('pseen').classList.toggle('on',c.seen);$('pjunk').classList.toggle('on',c.junk);$('pcont').classList.toggle('on',PL.cont);
  // film strip under the video
  const s=c.strip,film=$('pfilm');
  if(s){  // tiles fill the full width, so they line up with the marks and the playhead
    const n=Math.max(1,Math.round(film.clientWidth/96)),tw=film.clientWidth/n;let h='';
    for(let k2=0;k2<n;k2++){const i=Math.min(s.n-1,Math.floor((k2+0.5)/n*s.n));
      h+=`<div style="width:${tw}px;background-image:url('/strip/${c.id}.jpg?v=${s.v}');background-size:${s.cols*tw}px ${s.rows*54}px;background-position:${-(i%s.cols)*tw}px ${-Math.floor(i/s.cols)*54}px"></div>`}
    film.innerHTML=h}else film.innerHTML='';
  $('pwave').style.backgroundImage=c.wave?`url('/wave/${c.id}.png?v=${s.v}')`:'none';
  drawMarks();drawStrip();drawHead();PL.ovsig='';drawCaption();if(PL.mode!='browse')renderTrUI()}
function drawMarks(){
  drawLane();
  const c=CL[PL.id],act=trimming()?PL.mark:PL.edge?PL.edgeId:PL.pick;
  $('pmk').innerHTML=markBits(c,act,!trimming());
  $('pmarks').innerHTML=c.marks.length?c.marks.map(m=>`<span class="pm" ${m.id===act?'style="border-color:#fff"':''} onclick="markClick(${q(m.id)})" title="${PL.mode=='browse'?'Click to edit: I and O then move its in and out point':'Click to open this one'}">${markLabel(m,c)}${m.name?` <b>${esc(m.name)}</b>`:''}
    <button onclick="event.stopPropagation();deleteSel(${q(m.id)})" title="Delete this mark">✕</button></span>`).join(''):'<span class="dim">No marks in this clip yet: <kbd>S</kbd> stars a moment, <kbd>I</kbd> and <kbd>O</kbd> make a range, <kbd>A</kbd> takes the whole clip.</span>'}
function markClick(id){
  if(PL.mode=='browse'){PL.pendingIn=null;PL.pick=PL.pick===id?null:id;drawPlayer();if(!PL.pick)return;seek(MK[id].in);
    return toast('<kbd>I</kbd> <kbd>O</kbd> now move this range · <kbd>Shift</kbd>+<kbd>I</kbd> starts a new one · <kbd>Esc</kbd> lets go')}
  if(id!==PL.mark&&MK[id])openEdit(id);else seek(MK[id].in)}
function drawStrip(){  // the big picture when there is no proxy yet
  if(!PL.strip)return;const c=CL[PL.id],s=c.strip,box=$('pstrip');if(!s){box.style.backgroundImage='none';return}
  const pv=$('pview'),W=Math.min(pv.clientWidth,pv.clientHeight*16/9),H=W*9/16,i=Math.min(s.n-1,Math.floor(PL.t/s.interval));
  box.style.width=W+'px';box.style.height=H+'px';box.style.backgroundImage=`url('/strip/${c.id}.jpg?v=${s.v}')`;
  box.style.backgroundSize=`${s.cols*W}px ${s.rows*H}px`;box.style.backgroundPosition=`${-(i%s.cols)*W}px ${-Math.floor(i/s.cols)*H}px`}
function drawHead(){
  if(PL.card){const cd=CD[PL.card];if(!cd)return;
    $('ptime').textContent=`${fmtTC(PL.cel)} / ${fmtT(cardDur(cd))}`;$('pplay').textContent=PL.cplay?'⏸':'▶';$('pspeed').textContent=PL.cplay?`${PL.rate}×`:'';return}
  const c=CL[PL.id],t=cur(),f=c.dur?t/c.dur:0;
  $('pph').style.left=(f*100)+'%';
  $('ptime').textContent=`${fmtTC(t,c.fps)} / ${fmtT(c.dur)}`;
  const pin=$('ppin');if(PL.pendingIn!=null&&c.dur){pin.hidden=false;pin.style.left=(100*PL.pendingIn/c.dur)+'%'}else pin.hidden=true;
  const cz=$('pcut'),ca=PL.cutA&&PL.cutA.id===PL.mark&&PL.mode!='browse'&&c.dur?PL.cutA.t:null;cz.hidden=ca==null;$('pcutb').classList.toggle('on',ca!=null);
  $('pcutb').innerHTML=ca!=null?`✂ Remove up to here (${(Math.abs(t-ca)/spdOf(MK[PL.mark])).toFixed(1)} s) <kbd>X</kbd>`:'✂ Cut <kbd>X</kbd>';
  if(ca!=null){const m=MK[PL.mark],x=Math.max(m.in,Math.min(m.out,t));cz.style.left=100*Math.min(ca,x)/c.dur+'%';cz.style.width=`max(2px,${100*Math.abs(x-ca)/c.dur}%)`}
  const playing=PL.shuttle||(!PL.strip&&!V().paused);
  $('pplay').textContent=playing?'⏸':'▶';
  $('pspeed').textContent=PL.shuttle<0?`◀ ${-PL.shuttle}×`:PL.shuttle>0?`${PL.shuttle}×`:(!PL.strip&&!V().paused?`${PL.rate}×${Math.abs(V().playbackRate-PL.rate)>0.001?` · clip ${spdTxt(spdOf(MK[PL.mark]))}`:''}`:'')}
function tick(now){
  cancelAnimationFrame(PL.raf);if($('player').hidden)return;PL.raf=requestAnimationFrame(tick);queueMicrotask(gradeTick);  // always exactly one loop
  if(PL.card){const cd=CD[PL.card];if(!cd)return;
    const D=cardDur(cd),dt=Math.min(0.25,Math.max(0,(now-PL.last)/1000));PL.last=now;
    const end=PL.mode=='film'?Math.min(D,PL.cardEnd??D):D;
    if(PL.cplay){PL.cel=Math.min(end,PL.cel+dt*PL.rate);
      if(PL.cel>=end){PL.cplay=false;if(PL.mode=='film'&&PL.go){drawCardFrame();return playFilm(PL.si+1,true)}}}
    if(PL.mode=='film'){topTick();filmFx(PL.cel);musTick()}
    drawCardFrame();drawHead();return}
  if(now-(PL.miniAt||0)>300){PL.miniAt=now;drawMini()}
  const c=CL[PL.id];
  if(PL.shuttle){const dt=Math.min(0.25,(now-PL.last)/1000);PL.last=now;
    if(PL.strip||!V().seeking){const t=cur()+PL.shuttle*dt;seek(t);if(t<=0||t>=c.dur)stopShuttle()}}
  if(PL.shuttle||(!PL.strip&&!V().paused))cover(PL.id,Math.floor(cur()));
  const was=PL.pt??-1;PL.pt=cur();
  if(PL.stopAt!=null&&!PL.strip&&!V().paused&&was<PL.stopAt&&PL.pt>=PL.stopAt){  // the end of a selection goes by (started after it: plays on, to find a new end)
    if(PL.mode=='film'&&PL.go)return playFilm(PL.si+1,true);V().pause();seek(PL.stopAt);PL.ended=true}
  if(PL.mode=='film'&&MK[PL.mark]){topTick();const x=filmPiece();filmFx((cur()-x.in)/spdOf(x));musTick()}
  if(PL.mode!='browse')drawCaption();
  if(!PL.strip&&!V().paused)setRate();
  drawHead()}
function seek(t){
  if(PL.card){PL.cel=Math.max(0,Math.min(cardDur(CD[PL.card]),t));drawCardFrame();drawHead();return}
  const c=CL[PL.id];t=Math.max(0,Math.min(c.dur,t));PL.pt=t;PL.ended=false;
  if(PL.strip){PL.t=t;drawStrip()}else if(V().onloadedmetadata)PL.seekTo=t;else{const v=V();v.currentTime=Math.min(t,isFinite(v.duration)?v.duration-0.01:t)}
  if(PL.strip)cover(PL.id,Math.floor(t));drawHead()}
function stopShuttle(){PL.shuttle=0}
function startShuttle(speed){if(!PL.strip)V().pause();PL.shuttle=speed;PL.last=performance.now()}
function togglePlay(){
  if(PL.card){if(!PL.cplay&&PL.cel>=Math.min(cardDur(CD[PL.card]),PL.mode=='film'?PL.cardEnd??99:99)-.01)PL.cel=0;PL.cplay=!PL.cplay;PL.last=performance.now();return}
  if(PL.strip){PL.shuttle?stopShuttle():startShuttle(1);return}
  const v=V();stopShuttle();if(v.paused){if(PL.ended&&trimming())seek(filmPiece().in);setRate();v.play()}else v.pause()}
function forward(){  // L
  if(PL.card){if(!PL.cplay){PL.rate=1;togglePlay()}else PL.rate=RATES[Math.min(RATES.length-1,RATES.indexOf(PL.rate)+1)];return}
  if(PL.strip){startShuttle(PL.shuttle>0?Math.min(4,PL.shuttle*2):1);return}
  const v=V();stopShuttle();
  if(v.paused){PL.rate=1;setRate();v.play()}else{PL.rate=RATES[Math.min(RATES.length-1,RATES.indexOf(PL.rate)+1)];setRate()}}
function backward(){if(PL.card)return seek(PL.cel-1);startShuttle(PL.shuttle<0?Math.max(-4,PL.shuttle*2):-1)}  // J
function pause(){if(PL.card){PL.cplay=false;return}stopShuttle();if(!PL.strip)V().pause()}
function frameStep(d){pause();if(PL.card)return seek(PL.cel+d/25);const c=CL[PL.id];if(PL.strip)return seek(cur()+d);const fps=c.fps||24;seek((Math.round(cur()*fps)+d)/fps+0.001)}
function nav(d,autoplay){
  if(trimming()){let j=PL.si+d;while(PL.seq[j]&&(!piece(PL.seq[j])||String(PL.seq[j]).startsWith('tail:')&&(d<0||!playing())))j+=d;
    if(j<0||j>=PL.seq.length)return toast(d>0?'This is the last one':'This is the first one');
    return PL.mode=='film'&&playing()?playFilm(j):openEdit(PL.seq[j])}
  const i=ORDER.indexOf(PL.id),j=i+d;
  if(i<0||j<0||j>=ORDER.length)return toast(d>0?'This is the last clip':'This is the first clip');
  const was=autoplay??(PL.shuttle>0||(!PL.strip&&!V().paused));openPlayer(ORDER[j],0,was)}
function starHere(){star(PL.id,cur())}
// I / O: while browsing they make a new range (as many per clip as you like);
// while trimming or in the film preview they move the current selection, and Shift+I / Shift+O make a new one.
function setIn(fresh){
  const c=CL[PL.id],t=snap(c,cur());
  const m=moving();
  if(m&&!fresh){if(t>=m.out)return toast('The in point must be before the out point');
    return updateMark(m.id,{in:t}).then(r=>r&&toast(`In point moved to ${fmtTC(t,c.fps)} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`))}
  const o=trimming()?'<kbd>Shift</kbd>+<kbd>O</kbd>':'<kbd>O</kbd>';
  PL.pendingIn=t;drawHead();toast(`New range: in point at ${fmtTC(t,c.fps)}: now ${o} for its out point`)}
async function setOut(fresh){
  const c=CL[PL.id],out=snap(c,cur());
  const mv=moving();
  if(mv&&!fresh){const m=mv;if(out<=m.in)return toast('The out point must be after the in point');
    const on=trimming()&&playing(),r=await updateMark(m.id,{out});if(r&&on){if(PL.mode=='film'&&PL.go)playFilm(PL.si+1,true);else pause()}if(r)toast(`Out point moved to ${fmtTC(out,c.fps)} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`);return}
  const i=trimming()?'<kbd>Shift</kbd>+<kbd>I</kbd>':'<kbd>I</kbd>';
  if(PL.pendingIn==null||PL.pendingIn>=out)return toast(`Set an in point with ${i} first, before this moment`);
  const m=await addMark({clip:PL.id,kind:'range',t:PL.pendingIn,in:PL.pendingIn,out});
  if(!m)return;
  PL.pendingIn=null;
  if(trimming())resync();
  drawPlayer();
  const n=CL[PL.id].marks.length;
  toast(`<span style="color:var(--range)">▭</span> New range ${fmtT(m.in)}–${fmtT(m.out)} (${n} in this clip) · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
async function junkAndNext(){
  const id=PL.id,c=CL[id];
  if(c.junk){toggleFlag(id,'junk');return}
  const i=ORDER.indexOf(id),next=ORDER[i+1]??ORDER[i-1];
  await setFlag(id,'junk',true);toast('Marked as junk: hidden from the grid · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo');
  if(next&&next!==id)openPlayer(next,0,false);else closePlayer()}
function toggleCont(){PL.cont=!PL.cont;$('pcont').classList.toggle('on',PL.cont);toast(PL.cont?'Watch the day: on. The next clip starts when one ends.':'Watch the day: off')}
V().addEventListener('ended',()=>{if($('player').hidden)return;if(PL.mode=='film'&&PL.go)playFilm(PL.si+1,true);else if(trimming())PL.ended=true;else if(PL.cont&&PL.mode=='browse')nav(1,true)});
(()=>{const tl=$('ptl');
  const tAt=e=>{const r=tl.getBoundingClientRect();return Math.max(0,Math.min(1,(e.clientX-r.left)/r.width))*CL[PL.id].dur};
  tl.addEventListener('mousedown',e=>{
    stopShuttle();
    const tb=e.target.closest('.tlp');
    if(tb){if(e.button)return;e.preventDefault();const N=laneOf(),id=tb.dataset.lane,p=N&&N.tops.find(y=>y.m.id===id);if(!p)return;pause();  // a clip on top: move it, or trim its edges
      PL.ldrag={id,N,p,x:e.clientX,dt:0,edge:e.target.dataset.e||null,orig:isCard(p.m)?{dur:cardDur(p.m),over:p.m.over}:{in:p.m.in,out:p.m.out,over:p.m.over},moved:false};return}
    if(e.target.classList.contains('hd')&&MK[e.target.dataset.m]){  // dragging an edge of a range
      const m=MK[e.target.dataset.m];PL.edgeId=m.id;PL.edge=e.target.dataset.e;PL.edgeOld={in:m.in,out:m.out};pause();e.preventDefault();return}
    PL.drag=true;if(PL.tsel){PL.tsel=null;drawPlayer()}seek(tAt(e))});
  $('pview').addEventListener('click',e=>{if(!e.target.closest('#pmini'))togglePlay()});
  window.addEventListener('mousemove',e=>{
    if(PL.ldrag)laneMove(e);
    else if(PL.edge){const c=CL[PL.id],m=MK[PL.edgeId],t=snap(c,tAt(e)),gap=1/(c.fps||24);
      if(PL.edge=='in')m.in=Math.min(t,m.out-gap);else m.out=Math.max(t,m.in+gap);
      drawMarks();seek(PL.edge=='in'?m.in:m.out)}
    else if(PL.drag)seek(tAt(e))});
  window.addEventListener('mouseup',()=>{
    if(PL.ldrag)laneUp();
    if(PL.edge){const m=MK[PL.edgeId],o=PL.edgeOld;PL.edge=null;if(m.in!==o.in||m.out!==o.out)updateMark(m.id,{in:m.in,out:m.out},true,o);else drawMarks()}
    PL.drag=false})})();
window.addEventListener('resize',()=>{if(!$('player').hidden)drawPlayer()});

// ---------- pass 2: selections ----------
const isCard=x=>!!x&&(x.kind=='map'||x.kind=='title');  // map cards and title cards (no clip, no rating)
const chrono=m=>isCard(m)?m.t:CL[m.clip].t+m.in;
let ORD1=null;  // the order while the Film screen is drawn: it is asked for some 200 times
const once=(k,f)=>!ORD1?f():ORD1[k]??=f();  // the same for what is worked out from it
function allOrder(){  // every selection (not in junk clips) and map card in film order: your order, new ones slotted in by date
  if(ORD1)return ORD1;const all=Object.values(CD);for(const c of L.clips)if(!c.junk)all.push(...c.marks);
  const byId=Object.fromEntries(all.map(m=>[m.id,m]));
  const out=(L.order||[]).filter(id=>byId[id]).map(id=>byId[id]),placed=new Set(out.map(m=>m.id));
  for(const m of all.filter(m=>!placed.has(m.id)).sort((a,b)=>chrono(a)-chrono(b))){
    const k=chrono(m);let pos=0;for(let i=0;i<out.length;i++)if(chrono(out[i])<=k)pos=i+1;out.splice(pos,0,m)}
  return out}
// ---------- clips on top ----------
// A selection with over = {host, at, fade} shows on top of selection `host`, from second `at` of the host's clip:
// its picture covers the host, the sound below goes on. It is not a piece of the film itself. If it is longer than
// the host, its rest (the "tail") plays right after the host, as a piece with its own sound, and the next piece waits
// for its end. Lists of pieces do not hold tails: filmTimes counts them, withTails puts them in (preview, export).
const IT=id=>MK[id]||CD[id];  // a selection or a card
const rated=(m,minR)=>isCard(m)||(m.rating||0)>=minR;  // passes the rating filter (cards always)
const canTop=x=>!!x&&x.kind!='title';  // selections and map cards can go on top, only selections can be under
const isTop=m=>{if(!m||!m.over)return false;const h=MK[m.over.host];return !!h&&h!==m&&!h.over&&!CL[h.clip].junk};
const filmOrder=()=>allOrder().filter(m=>!isTop(m));  // the pieces of the film, one after the other
const topsOf=id=>allOrder().filter(m=>isTop(m)&&m.over.host===id).sort((a,b)=>topOff(a,MK[id])-topOff(b,MK[id]));
// over.after = another clip on top of the same host: this one starts right when that one ends, wherever that is
const leadOf=m=>{const a=m.over&&m.over.after&&IT(m.over.after);return a&&a!==m&&isTop(a)&&a.over.host===m.over.host?a:null};
const followers=id=>[...Object.values(MK),...Object.values(CD)].filter(f=>isTop(f)&&(leadOf(f)||{}).id===id);
const follows=(m,id)=>{for(let k=0,a=m;a&&k<50;k++){if(a.id===id)return true;a=leadOf(a)}return false};
const topOff=(m,h,minR=minRating,n=0)=>{const a=n<50&&leadOf(m);  // s of the film after its host's start (more than the host's length: after its end)
  return a?topOff(a,h,minR,n+1)+(rated(a,minR)?itemLen(a):0):Math.max(0,Math.min(itemLen(h),(m.over.at-h.in)/spdOf(h)))};
const topAt=m=>{const h=MK[m.over.host];return h.in+topOff(m,h)*spdOf(h)};  // the same in seconds of the host's clip
const prevTop=m=>topsOf(m.over.host).filter(x=>!follows(x,m.id)&&topAt(x)<=topAt(m)).pop();  // the clip on top before this one
const nameOf=m=>isCard(m)?m.text||(m.kind=='map'?'Map card':'Title card'):m.name||CL[m.clip].name;
const cardList=()=>once('list',cardList_),cardTimes=(l,r=minRating)=>r===minRating?once('times',()=>cardTimes_(l,r)):cardTimes_(l,r),cardEnds=(l,r=minRating)=>r===minRating?once('ends',()=>cardEnds_(l,r)):cardEnds_(l,r);
function cardList_(){  // the pieces, each followed by the map cards on top of it: a map on top is worked out as if it came right after the clip below
  const by={};for(const m of Object.values(CD))if(isTop(m))(by[m.over.host]=by[m.over.host]||[]).push(m);
  return filmOrder().flatMap(x=>by[x.id]?[x,...by[x.id].sort((a,b)=>topOff(a,x)-topOff(b,x))]:[x])}
function tailsOf(minR=minRating){  // host id -> [what its clips on top still show after its end, one after the other]
  const by={},out=new Map();
  for(const m of allOrder())if(isTop(m)&&rated(m,minR))(by[m.over.host]=by[m.over.host]||[]).push({m,off:topOff(m,MK[m.over.host],minR)});
  for(const id in by){const hl=itemLen(MK[id]),l=by[id].sort((a,b)=>a.off-b.off),o=[];
    l.forEach(({m,off},k)=>{const full=off+itemLen(m),end=Math.min(full,k+1<l.length?l[k+1].off:Infinity),from=Math.max(off,hl);if(end-from<0.2)return;
      if(isCard(m))return o.push({...m,id:'tail:'+m.id,top:m.id,cut:from-off,full:itemLen(m),dur:end-from,over:null,tr:{type:'cut',dur:0.5}});  // cut: s of it already shown
      const cut=(from-off)*spdOf(m),x=m.tx,tx=x&&x.text&&!(x.to&&x.to<=cut+0.01)?{...x,from:Math.max(0,(x.from||0)-cut),to:x.to?x.to-cut:0}:null;
      o.push({...m,id:'tail:'+m.id,top:m.id,in:m.in+cut,in0:m.in,out:end<full-1e-6?m.in+(end-off)*spdOf(m):m.out,over:null,tr:{type:'cut',dur:0.5},tx})});
    if(o.length)out.set(id,o)}
  return out}
const withTails=(list,minR=minRating)=>{const t=tailsOf(minR);return list.flatMap(x=>[x,...(t.get(x.id)||[])])};
const piece=id=>MK[id]||CD[id]||(String(id).startsWith('tail:')?[...tailsOf().values()].flat().find(x=>x.id===id):undefined);
const filmPiece=()=>PL.mode=='film'&&PL.tail||MK[PL.mark]||CD[PL.mark];  // what the film preview plays now (a tail: PL.mark is its clip on top)
const filmSeq=()=>withTails(filmList()).map(x=>x.id);
const seqPos=()=>{const n=l=>l.filter(x=>!x.startsWith('tail:')).length;return `${n(PL.seq.slice(0,PL.si+1))} of ${n(PL.seq)}`};
function topPlan(list,T,minR=minRating){  // where the clips on top play in this film: [{m, S, L, on, tail, fi, fo}]: on = s over the host, tail = s after it; L < 0.1: hidden by the next one
  const at=new Map(list.map((x,i)=>[x.id,i])),out=[];
  for(const m of allOrder()){if(!isTop(m)||!rated(m,minR)||!at.has(m.over.host))continue;
    const i=at.get(m.over.host),h=list[i],off=topOff(m,h,minR),hl=itemLen(h),tl=(T.tails.get(h.id)||[]).find(t=>t.x.top===m.id);
    out.push({m,i,off,tl,end:T.start[i]+hl,S:off<hl-1e-6?T.start[i]+off:tl?tl.S:T.start[i]+hl})}
  out.sort((a,b)=>a.S-b.S);
  out.forEach((p,k)=>{p.on=Math.max(0,Math.min(p.S+itemLen(p.m),p.end,k+1<out.length?out[k+1].S:T.total)-p.S);p.tail=p.tl?itemLen(p.tl.x):0;p.L=p.on+p.tail});
  const on=out.filter(p=>p.L>=0.1);on.forEach((p,k)=>{p.fi=p.fo=Math.min(p.m.over.fade||0,p.on/2);if(p.tail)p.fo=0;
    const a=on[k-1];if(a&&p.S-a.S-a.L<=0.2){p.fi=a.fo=0;if(!a.tail)a.on=a.L=p.S-a.S}});  // one right after the other: a cut between them, and the first runs on until then (no flash of the clip below; server: TOP_GAP)
  return out}
const filmIdx=id=>{const m=IT(id),k=isTop(m)?m.over.host:id;return Math.max(0,filmList().findIndex(x=>x.id===k))};  // piece number; a clip on top: its host's
function rowIds(){  // pieces, each followed by its clips on top
  const by={};for(const m of allOrder())if(isTop(m)&&rated(m,minRating))(by[m.over.host]=by[m.over.host]||[]).push(m);
  return filmList().flatMap(x=>[x.id,...(by[x.id]||[]).sort((a,b)=>topAt(a)-topAt(b)).map(m=>m.id)])}
function resync(){  // pieces went on top or came back: the sequence being trimmed or played changes
  SELLIST=rowIds();if($('player').hidden||PL.mode=='browse')return;
  if(PL.mode=='edit'){if(inFilm(PL.mark)){const t=cur();openEdit(PL.mark);return seek(t)}  // taken off: a piece of the film again
    PL.seq=editSeq(PL.mark);PL.si=PL.seq.indexOf(PL.mark);return drawPlayer()}
  const was=PL.tail?PL.tail.id:PL.mark,m=IT(PL.mark);
  PL.seq=filmSeq();PL.si=PL.seq.indexOf(was);if(PL.si<0){const h=isTop(m)?m.over.host:PL.mark;return h&&PL.seq.includes(h)&&!playing()?openEdit(h):playFilm(Math.max(0,PL.seq.indexOf(h)))}
  const X=piece,it=X(was),prev=X(PL.seq[PL.si-1]),next=X(PL.seq[PL.si+1]);PL.tail=it.top?it:null;
  PL.trIn=prev?trJoin(prev,it):null;PL.trOut=next?trJoin(it,next):null;PL.filmEdge={start:!prev,end:!next};
  const cut=PL.trOut&&OVERLAP(PL.trOut.type)?PL.trOut.d:0;if(PL.card)PL.cardEnd=cardDur(it)-cut;else PL.stopAt=it.out-cut*spdOf(it);
  musPrep();drawPlayer()}
const setOver=(id,over)=>MK[id]?updateMark(id,{over},false):updCard(id,{over},false);
async function saveTop(id,o){  // after dragging an edge: saves its new length (and start); o: how it was
  const x=IT(id);if(!isCard(x))return updateMark(id,{in:x.in,out:x.out,over:x.over},true,o);
  const f={dur:x.dur,over:x.over};Object.assign(x,o);return updCard(id,f)}
async function topsSet(list,label){  // [[id, over]]: changes several clips on top as one step to undo
  const done=[];
  const back=async()=>{for(const [id,o] of [...done].reverse())await setOver(id,o)};
  for(const [id,o] of list){const old=IT(id).over||null;if(!await setOver(id,o)){await back();return false}done.push([id,old])}
  if(label&&done.length)UNDO.push({label,undo:back});return back}
const freed=(id,to)=>{const h=IT(id)&&IT(id).over&&MK[IT(id).over.host];  // the ones that follow clip on top `id`, when it leaves: they follow the one before it, or stay where they are
  return followers(id).map(f=>[f.id,{...f.over,after:to?to.id:null,at:Math.min(h.out,topAt(f))}])};
async function putOnTop(id,host,at,after=null){  // selection id over selection host, from second `at` of the host's clip, or right after clip on top `after`
  const m=IT(id),h=MK[host];if(!canTop(m)||!h)return toast('Only selections and map cards can go on top, and only over a selection');
  if(id===host)return;
  if(isTop(h))return toast('That one is itself on top: choose the selection under it');
  if(topsOf(id).length)return toast(`<b>${esc(nameOf(m))}</b> has clips on top of it: take those off first`);
  const was=isTop(m),lead=was?leadOf(m):null,A=after&&after!==id&&IT(after),same=lead&&A===lead,ch=[];
  const alone=was&&!same&&!!(lead||host!==m.over.host||A&&follows(A,id));  // its followers stay behind; else they come along
  if(alone)ch.push(...freed(id,lead));
  const end=A?Math.min(h.out,topAt(A)+itemLen(A)*spdOf(h)):Math.max(h.in,Math.min(h.out,at));
  ch.push([id,{host,at:end,fade:m.over?m.over.fade:0,after:A?A.id:null}]);
  if(A&&!same){let last=id;if(!alone)for(let k=0,f;k<50&&(f=followers(last)[0]);k++)last=f.id;  // put between two: the second one follows it
    for(const f of followers(A.id))if(f.id!==id)ch.push([f.id,{...f.over,after:last}])}
  if(!await topsSet(ch,'change'))return;
  if($('player').hidden)selectRow(id,true);
  if(!was)toast(`⬆ <b>${esc(nameOf(m))}</b> now shows ${A?`right after <b>${esc(nameOf(A))}</b>`:'on top'}${A?', ':' of '}${A?'on top of ':''}<b>${esc(nameOf(h))}</b> · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`);return IT(id)}
const endFit=(h,x)=>Math.max(h.in,h.out-itemLen(x)*spdOf(h));  // where x starts to end together with h
function topCard(id){  // a map card of the film goes on top of the clip before it, and ends with it
  const l=filmList();let i=l.findIndex(x=>x.id===id)-1;while(i>=0&&isCard(l[i]))i--;
  if(i<0)return toast('There is no clip before this map card to put it on');return putOnTop(id,l[i].id,endFit(l[i],CD[id]))}
async function newTopMap(){  // from the picker: a new map card, on top; one step to undo
  topClose();const {host,at,after}=TP,n=UNDO.length,id=await addCard(host);if(!id)return;
  if(!await putOnTop(id,host,at,after))return;const l=UNDO.splice(n);UNDO.push({label:'map card',undo:async()=>{for(const u of l.reverse())await u.undo()}});
  if($('player').hidden)selectRow(id,true)}
async function takeOff(id){const m=IT(id);if(!isTop(m))return toast('This selection is not on top of another one');
  if(await topsSet([...freed(id,leadOf(m)),[id,null]],'take off'))toast(`<b>${esc(nameOf(m))}</b> is a normal piece of the film again · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
function topSnap(S,id,tops,tol,end){  // dragging clip on top id to second S: next to another one it sticks. {S, after}; end: where the clip below ends
  const o=tops.filter(p=>!follows(p.m,id)).map(p=>({p,e:p.S+itemLen(p.m)})),near=o.filter(x=>Math.abs(x.e-S)<=tol).sort((a,b)=>Math.abs(a.e-S)-Math.abs(b.e-S))[0];
  const c=near||(end!=null&&S>end?o.filter(x=>x.e>end&&Math.abs(x.p.end-end)<0.01).sort((a,b)=>b.e-a.e)[0]:null);if(c)return{S:c.e,after:c.p.m.id};
  const len=itemLen(IT(id)),b=o.find(x=>Math.abs(S+len-x.p.S)<=tol&&x.p.S>=len);return b?{S:b.p.S-len,after:null}:null}
function hostEnd(S,list,T){let i=-1;for(let k=0;k<list.length;k++)if(T.start[k]<=S+1e-6)i=k;return i<0||isCard(list[i])?null:T.start[i]+itemLen(list[i])}
function topPlace(x,tl){  // where a clip on top starts, with what you can do about it
  const a=leadOf(x),p=!a&&prevTop(x);
  return `${a?`right after <b>${esc(nameOf(a))}</b>`:tl?'':`from ${fmtT(topAt(x))}`}${p?` <button onclick="putOnTop(${q(x.id)},${q(x.over.host)},0,${q(p.id)})" title="Start right when ${esc(nameOf(p))} ends, without coming back to the clip below; it follows when you trim or move that one">⇥ Right after ${esc(nameOf(p))}</button>`:''} <button onclick="topPick(${q(x.id)})" title="Choose another clip on top that starts when this one ends">⬆ Add one right after <kbd>B</kbd></button>`}
function setFade(id,v){const m=IT(id),o=m&&m.over&&{...m.over,fade:v};if(o&&v>=0&&v<=5)MK[id]?updateMark(id,{over:o}):updCard(id,{over:o});else toast('A crossfade lasts 0 to 5 seconds')}
function nudgeTop(id,d){const m=IT(id),h=MK[m.over.host];const at=topAt(m);
  if(at>h.out-0.01)return toast('It starts after the end of the clip below: drag it to move it');return putOnTop(id,h.id,at+d*spdOf(h))}
function topEdge(x,h,o,edge,dt){  // dragging an edge of clip on top x (over h) by dt s of the film; o: how it was
  const c=CL[x.clip],ds=dt*spdOf(x),off=topOff({over:o.over},h);
  if(isCard(x)){const r1=v=>Math.round(v*10)/10;  // a map: 1 to 30 s
    if(edge=='r'){x.dur=r1(Math.max(1,Math.min(30,o.dur+dt)));return}
    const lead=leadOf({over:o.over});x.dur=r1(Math.max(1,Math.min(30,o.dur-Math.max(lead?-30:-off,dt))));
    if(!lead)x.over={...o.over,at:h.in+Math.max(0,off+o.dur-x.dur)*spdOf(h)};return}
  if(edge=='r')x.out=snap(c,Math.max(o.in+0.2,Math.min(c.dur,o.out+ds)));
  else if(leadOf({over:o.over}))x.in=snap(c,Math.max(0,Math.min(o.out-0.2,o.in+ds)));  // stays right after the one before it
  else{x.in=snap(c,Math.max(0,o.in-off*spdOf(x),Math.min(o.out-0.2,o.in+ds)));  // its left edge: the pictures stay where they are
    x.over={...o.over,at:h.in+Math.max(0,off+(x.in-o.in)/spdOf(x))*spdOf(h)}}}
// the row of clips on top over the player's film strip: same scale as the strip (s of the clip below)
function laneOf(){
  const h=MK[PL.mark];if(PL.mode=='browse'||PL.card||!h||isTop(h)||h.clip!==PL.id)return null;
  let list=PL.mode=='film'?PL.seq.map(IT).filter(Boolean):filmList(),minR=minRating;
  if(!list.includes(h)){list=filmOrder();minR=0}  // hidden by the rating filter
  const i=list.indexOf(h);if(i<0)return null;
  const T=filmTimes(list,minR),S0=T.start[i],len=itemLen(h);
  return{h,list,T,S0,len,tops:topPlan(list,T,minR).filter(p=>p.m.over.host===h.id||p.L>=0.1&&p.S<S0+len&&p.S+p.L>S0)}}
function drawLane(){
  const el=$('plane'),N=laneOf(),on=!!(N&&N.tops.length);el.hidden=!on;$('ptl').classList.toggle('tops',on);if(!on){el.innerHTML='';return}
  const h=N.h,D=CL[h.clip].dur||1,W=el.clientWidth||1,sp=spdOf(h),X=S=>(h.in+(S-N.S0)*sp)/D*W;
  let b=`<div class="out" style="left:0;width:${h.in/D*W}px"></div><div class="out" style="left:${h.out/D*W}px;right:0" title="After the end of this selection: a clip on top goes on here until its end, then the next piece starts"></div>`;
  N.tops.forEach((p,k)=>{const x=p.m,c=CL[x.clip],hid=p.L<0.1,x0=X(p.S),w=Math.max(14,X(p.S+p.L)-x0),tw=68,n=Math.min(40,Math.ceil(w/tw)),full=itemLen(x),more=p.tail;let th='';
    if(c)for(let i=0;i<n;i++)th+=`<div style="width:${tw}px;${tile(c,x.in+Math.min(full,(i+0.5)*tw/w*p.L)*spdOf(x),tw,38)}"></div>`;
    b+=`<div class="tlp ${isCard(x)?'map':''} ${hid?'hid':''} ${PL.ldrag&&PL.ldrag.id===x.id||PL.tsel===x.id?'on':''}" data-lane="${x.id}" style="left:${x0}px;width:${w}px;z-index:${k+1}" title="${esc(nameOf(x))} · on top for ${p.L.toFixed(1)} s${hid?' · hidden: another one starts at the same moment':p.L<full-0.05?` · cut short (it is ${full.toFixed(1)} s long)`:''} · drag to move (Shift: slowly), edges to trim, double-click to edit">
      <div class="th">${th}</div><div class="lb">${isCard(x)?'🗺 ':''}${leadOf(x)?'⇥ ':''}${esc(nameOf(x))}${more>0.05?` <span style="color:#ff7fbf">→ ${more.toFixed(1)} s after the end</span>`:''}</div>${w>=30?'<div class="tle l" data-e="l"></div><div class="tle r" data-e="r"></div>':''}</div>`});
  el.innerHTML=b}
function laneMove(e){  // the picture follows: the moment below where the clip on top starts (or ends)
  const d=PL.ldrag,{h,S0,len,list,T}=d.N,x=IT(d.id),sp=spdOf(h);
  if(!d.moved&&Math.abs(e.clientX-d.x)<4)return;d.moved=true;
  d.dt+=(e.clientX-d.x)/($('plane').clientWidth||1)*CL[h.clip].dur/sp*(e.shiftKey?0.1:1);d.x=e.clientX;
  const host=MK[d.orig.over.host];let at;
  if(d.edge){topEdge(x,host,d.orig,d.edge,d.dt);at=d.edge=='l'?d.p.S+(isCard(x)?d.orig.dur-x.dur:(x.in-d.orig.in)/spdOf(x)):d.p.S+itemLen(x)-0.04}
  else{const raw=Math.max(Math.min(d.p.S,S0),d.p.S+d.dt),sn=topSnap(raw,d.id,d.N.tops,8/($('plane').clientWidth||1)*CL[h.clip].dur/sp,S0+len);
    const S=at=sn?sn.S:Math.min(S0+len-0.1,raw);
    const an=S>=S0-1e-6?{host:h.id,at:Math.min(h.out,h.in+(S-S0)*sp)}:anchorAt(S,null,list,T);if(an)x.over={...d.orig.over,...an,after:sn&&sn.after||null}}
  if(PL.mode=='film')musPrep();
  drawLane();seek(Math.max(h.in,Math.min(h.out-0.04,h.in+(at+(d.edge=='r'?0:0.04)-S0)*sp)))}  // (one frame in: surely after its start)
async function laneUp(){
  const d=PL.ldrag;PL.ldrag=null;if(!d.moved)return topClick(d.id,true);const x=IT(d.id);
  const o=x.over;let r;if(d.edge)r=await saveTop(d.id,d.orig);else{x.over=d.orig.over;r=await putOnTop(d.id,o.host,o.at,o.after)}
  if(PL.mode!='browse'&&!$('player').hidden)drawLane();
  if(r)toast(`⬆ <b>${esc(nameOf(r))}</b> ${d.edge?`lasts ${itemLen(r).toFixed(1)} s`:leadOf(r)?`starts right after <b>${esc(nameOf(leadOf(r)))}</b>`:`starts at ${fmtTC(r.over.at,CL[MK[r.over.host].clip].fps)}`} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
function anchorAt(t,not,l=TL.list,T=TL.T){  // the selection that plays at second t of the film, and where in its clip (cards: the end of the selection before)
  let i=-1;for(let k=0;k<l.length;k++)if(T.start[k]<=t+1e-6)i=k;
  while(i>=0&&isCard(l[i]))i--;const h=l[i];if(!h||h.id===not)return null;
  return{host:h.id,at:h.in+Math.max(0,Math.min(itemLen(h),t-T.start[i]))*spdOf(h)}}
const TP={};
function topPick(host,at){  // choose the selection to put on top
  let h=IT(host);if(!h)return toast('Select a selection first');
  const A=isTop(h)?h:null;if(!A&&isCard(h))return h.kind=='map'?topCard(host):toast('Clips go on top of a selection, not of a title card');if(A){h=MK[A.over.host];host=h.id;at=topAt(A)+itemLen(A)*spdOf(h)}  // on a clip on top: what comes right after it
  if(!$('player').hidden)pause();
  TP.after=A?A.id:null;TP.host=host;TP.at=Math.max(h.in,Math.min(h.out,at));const t=CL[h.clip].t+TP.at,hosts=new Set(allOrder().filter(isTop).map(m=>m.over.host));
  TP.list=allOrder().filter(m=>canTop(m)&&m!==h&&!isTop(m)&&!hosts.has(m.id)).sort((a,b)=>Math.abs(chrono(a)-t)-Math.abs(chrono(b)-t));
  $('topdlg').hidden=false;$('topbox').innerHTML=`<div style="display:flex;align-items:center"><h2 style="flex:1;margin:4px 0">⬆ ${A?`Put right after ${esc(nameOf(A))}, on top of ${esc(nameOf(h))}`:`Put on top of ${esc(nameOf(h))}, from ${fmtT(TP.at)}`}</h2><button onclick="topClose()">Close <kbd>Esc</kbd></button></div>
   <p class="dim" style="margin:4px 0 8px">Its picture covers the film, the sound of ${esc(nameOf(h))} goes on. It leaves its own place in the film. Nearest in time first. A map has no sound.</p>
   <input id="topq" placeholder="search: name, file, camera or date" style="width:320px" oninput="topList()" onkeydown="if(event.key=='Enter'&&TP.shown[0])topChoose(TP.shown[0].id)"><div id="toplist"></div>`;topList();$('topq').focus()}
function topList(){
  const w=$('topq').value.toLowerCase().split(/\s+/).filter(Boolean),l=TP.shown=TP.list.filter(m=>{const c=CL[m.clip],x=isCard(m)?`map card ${m.text||''} ${fmtLocal(m.t)}`.toLowerCase():`${m.name||''} ${c.name} ${c.dev} ${c.local} ${nice(c.day)}`.toLowerCase();return w.every(y=>x.includes(y))});
  const nw=L.gps&&w.every(y=>'new map card'.includes(y))?`<div class="tpk" id="topnew" onclick="newTopMap()"><div style="width:176px;height:99px;display:flex;align-items:center;justify-content:center;font-size:40px;background:#16324a">🗺</div><b>+ New map card</b><span class="dim">shown over this clip</span></div>`:'';
  $('toplist').innerHTML=nw+l.slice(0,60).map(m=>{const c=CL[m.clip];if(isCard(m))return `<div class="tpk" onclick="topChoose(${q(m.id)})"><canvas data-tm="${m.id}" width="176" height="99"></canvas><b>🗺 ${esc(nameOf(m))}</b><span class="dim">map card of the film · ${itemLen(m).toFixed(1)} s</span></div>`;return `<div class="tpk" onclick="topChoose(${q(m.id)})"><div style="width:176px;height:99px;${tile(c,(m.in+m.out)/2,176,99)}"></div><b>${esc(nameOf(m))}</b><span class="dim">${esc(c.dev)} · ${fmtLocal(c.t+m.in).slice(5)} · ${itemLen(m).toFixed(1)} s${m.rating?' · '+'★'.repeat(m.rating):''}</span></div>`}).join('')
    +(l.length>60?`<p class="dim" style="width:100%">${l.length-60} more: type to search</p>`:l.length?'':'<p class="dim">No selection found. Make one first in Clips.</p>');
  document.querySelectorAll('#toplist canvas[data-tm]').forEach(cv=>drawMapCard(cv,CD[cv.dataset.tm],cardInfo(cv.dataset.tm),1,{thumb:true}))}
function topClose(){$('topdlg').hidden=true}
function topChoose(id){topClose();putOnTop(id,TP.host,TP.at,TP.after)}
// the film preview's second video, over the first one
const offPiece=x=>!PL.card&&!!x&&!!x.clip&&(cur()<x.in-.05||cur()>x.out+.05*spdOf(x)+.05);  // the playhead is outside the piece: looking for a new in or out point
function filmNow(){const x=filmPiece();return !x||!PL.eye||!PL.mstart||PL.mstart[x.id]==null||offPiece(x)?null:PL.mstart[x.id]+Math.max(0,PL.card?PL.cel:(cur()-x.in)/spdOf(x))}
const TV=()=>[$('pv2'),$('pv3')],topV=()=>TV().find(v=>+v.style.opacity>0)||$('pv2');  // the one that shows
function topHide(off){PL.topA=0;$('pcap2').hidden=true;$('pmap2').hidden=true;
  for(const v of TV()){v.style.opacity=0;if(!v.paused)v.pause();if(off&&v.dataset.id){delete v.dataset.id;v.onloadedmetadata=null;v.removeAttribute('src');v.load()}}}
function topVid(p,not){  // the video for clip on top p (loads it; not: the one to leave alone), or null without a proxy
  const c=CL[p.m.clip];
  if(!c.proxy){if(!p.asked){p.asked=true;api('/api/prioritize',{id:c.id});toast(`${esc(c.name)} cannot show on top yet: its proxy is being made`)}return null}
  const v=TV().find(v=>v.dataset.id===p.m.id)||TV().find(v=>v!==not);
  if(v.dataset.id!==p.m.id){v.pause();v.style.opacity=0;v.dataset.id=p.m.id;v.src='/proxy/'+c.id+'.mp4';v.onloadedmetadata=()=>{v.onloadedmetadata=null;const f=filmNow();v.currentTime=p.m.in+Math.max(0,(f??p.S)-p.S)*spdOf(p.m)}}
  return v}
function mapTop(p,ft,next){  // a map card on top: drawn over the video
  const cv=$('pmap2'),u=ft-p.S,a=Math.max(0,Math.min(1,p.fi?u/p.fi:1,p.fo?(p.L-u)/p.fo:1));sizeMap(cv);
  if(!p.info)p.info=cardInfo(p.m.id);drawMapCard(cv,p.m,p.info,Math.min(1,u/cardDur(p.m)));
  cv.style.opacity=PL.topA=a;cv.hidden=false;$('pcap2').hidden=true;
  for(const o of TV()){o.style.opacity=0;if(!o.paused)o.pause()}
  if(next)topNext(next)}
function topNext(p,not){  // ready at its first picture, for its start
  if(isCard(p.m)){const n=p.warm||0,t=performance.now();if(n>=15||t-(p.warmT||0)<150)return;  // a map: fetches its map images
    p.warm=n+1;p.warmT=t;if(!p.info)p.info=cardInfo(p.m.id);const cv=PL.wcv=PL.wcv||document.createElement('canvas');sizeMap(cv);return drawMapCard(cv,p.m,p.info,n%5/4)}
  const v=topVid(p,not);if(!v||v.onloadedmetadata)return;v.style.opacity=0;if(!v.paused)v.pause();if(Math.abs(v.currentTime-p.m.in)>0.05&&!v.seeking)v.currentTime=p.m.in}
function topTick(){  // keeps it in step with the film
  const P=PL.mode=='film'&&PL.tops||[],ft=P.length?filmNow():null;if(ft==null)return topHide();
  const now=P.findLast(p=>ft>=p.S&&ft<p.S+p.L+1e-4);
  if(!now&&PL.tail&&PL.hand<2){  // its tail has just started: it runs on until the first video shows the same picture
    const v2=topV(),v=V(),ok=!v.seeking&&v.readyState>=3&&!v.onloadedmetadata;
    if(PL.topA>0&&v2.dataset.id===PL.tail.top&&!v2.paused&&performance.now()-PL.switchAt<2500){
      if(!ok)return;
      if(!PL.hand&&v2.currentTime-cur()>0.08*spdOf(PL.tail)){PL.hand=1;return seek(v2.currentTime+0.06*v2.playbackRate)}}
    PL.hand=2}
  const next=P.find(p=>p.S>ft&&p.S-ft<4);if(!now){topHide();if(next)topNext(next);return}
  if(isCard(now.m))return mapTop(now,ft,next);
  const p=now,shown=TV().find(v=>+v.style.opacity>0),v2=topVid(p,shown),v=V(),sp=spdOf(p.m),pos=p.m.in+Math.max(0,ft-p.S)*sp;
  if(!v2)return topHide();
  if(v2.onloadedmetadata)return;  // (the one before it runs on meanwhile)
  const loading=!PL.card&&(v.seeking||v.readyState<3||!!v.onloadedmetadata),playing=PL.card?PL.cplay:!v.paused,run=playing||loading&&performance.now()-(PL.switchAt||0)<1500;
  const r=Math.max(0.0625,Math.min(16,PL.rate*sp));if(Math.abs(v2.playbackRate-r)>1e-6)v2.playbackRate=r;
  if(!(loading&&run)&&!v2.seeking&&Math.abs(v2.currentTime-pos)>(run?0.3*Math.max(1,r):0.05))v2.currentTime=pos;  // (the next piece below is loading: it runs on)
  if(run&&v2.paused&&!v2.seeking&&!v2.ended)v2.play().catch(()=>{});else if(!run&&!v2.paused)v2.pause();
  const u=ft-p.S,a=Math.max(0,Math.min(1,p.fi?u/p.fi:1,p.fo?(p.L-u)/p.fo:1)),sf=Math.max(0.05,L.project.snd_fade??0.25);
  if(v2.readyState<2)return;
  $('pmap2').hidden=true;
  for(const o of TV())if(o!==v2){o.style.opacity=0;if(!o.paused)o.pause()}
  if(next)topNext(next,v2);
  PL.topA=a;v2.style.opacity=a;v2.volume=Math.max(0,Math.min(1,camGain(p.m)*Math.min(1,u/Math.max(sf,p.fi),(p.L-u)/Math.max(sf,p.fo))));
  drawOv($('pcap2'),v2,p.m,u);$('pcap2').style.opacity=a}
function setView(v){
  if(v=='sel'||v=='tl')v='film';if(v!='gps')GV.clip=null;
  VIEW=v;$('browse').hidden=v!='browse';$('filmview').hidden=v!='film';$('gpsview').hidden=v!='gps';document.querySelector('main').classList.toggle('film',v=='film');
  for(const t of ['browse','film','gps'])$('tab-'+t).classList.toggle('on',v==t);
  if(v=='film'){relist();scrollSel(true)}if(v=='gps')renderGps();window.scrollTo(0,0)}
function tile(c,t,w,h){  // one frame of the preview strip as a background
  const s=c.strip;if(!s)return'';const i=Math.min(s.n-1,Math.max(0,Math.floor(t/s.interval)));
  return `background-image:url('/strip/${c.id}.jpg?v=${s.v}');background-size:${s.cols*w}px ${s.rows*h}px;background-position:${-(i%s.cols)*w}px ${-Math.floor(i/s.cols)*h}px`}
const rateHtml=m=>[1,2,3,4,5].map(k=>`<span class="${(m.rating||0)>=k?'on':''}" onclick="event.stopPropagation();rate(${q(m.id)},${k})" title="Rate ${k} (${k})">★</span>`).join('');
const filmList=()=>filmOrder().filter(x=>isCard(x)||(x.rating||0)>=minRating);  // with the rating filter (cards always)
function cardRow(m,T){
  const top=isTop(m);
  const t=T[m.id],I=cardInfo(m.id),pos=I.P,o=mapOpts(m);
  return `<div class="srow map ${top?'top':''}" ${rowAttr(m.id)}>
     <span class="num"></span>
     <div class="sth"><canvas data-map="${m.id}" width="584" height="108"></canvas></div>
     <div class="sinfo"><input class="sname" value="${esc(m.text||'')}" placeholder="Map card: text under the date (optional)…" onclick="event.stopPropagation()" onchange="updCard(${q(m.id)},{text:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
      <div class="dim"><span class="badge" style="background:#4fb3ff">Map</span> ${fmtLocal(t)} ${!m.auto?'(time set by you)':m.t1!=null?'(when you were at the end you picked)':I.way?'(start of the selection after it)':'(end of the selection before it)'} · ${{clips:'from the clip before to the clip after',last:lastEnd(m.id)?'from where the last map ended to the clip after':'from the clip before (no map card before this one) to the clip after',travel:'travel from the previous map card',static:'position only'}[o.anim]}, ${MAP_ZOOM[o.zoom]} · <b style="color:var(--fg)">${cardDur(m).toFixed(1)} s</b>${top?` · <span style="color:#ff9ecf">on top ${leadOf(m)?`right after ${esc(nameOf(leadOf(m)))}, over`:`from ${fmtT(topAt(m))} of`} ${esc(nameOf(MK[m.over.host]))}</span>`:''}${hasStart(m)&&o.anim!='static'?` · 📍 start${hasEnd(m)?' and end':''} set by you`:hasEnd(m)?` · 📍 ${I.go?'end':'position'} set by you`:''}
      ${!L.gps?' · <span class="flag">no GPS track imported</span>':pos&&pos.off>0?` · <span class="flag">no track at this time (nearest ${fmt(pos.off)} away)</span>`:''}</div></div>
     <span class="rate"></span>
     <button onclick="event.stopPropagation();openEdit(${q(m.id)})" title="Edit the map card (Enter)">Edit</button>
     <button onclick="event.stopPropagation();playFilmFrom(filmIdx(${q(m.id)}))" title="Play the film from here (P)">▶</button>
     <button onclick="event.stopPropagation();deleteSel(${q(m.id)})" title="Delete (Del)">✕</button></div>`}
// ---------- the Film screen: the selections (a list, or pictures) and the timeline, one selected piece for both ----------
let FVIEW=localStorage.getItem('tc-film-view')=='pics'?'pics':'list';
const ROWS=new Map(),THUMBS=new Set();let CTIMES={};  // id -> {h: its html, el, num}: only the rows that changed are drawn again; map and title pictures: only those in sight
const rowEl=id=>(ROWS.get(id)||{}).el;
const thumbIO=new IntersectionObserver(l=>{for(const e of l)if(e.isIntersecting){THUMBS.add(e.target);drawThumb(e.target)}else THUMBS.delete(e.target)},{root:$('selview'),rootMargin:'300px'});
new ResizeObserver(()=>document.documentElement.style.setProperty('--hh',document.querySelector('header').offsetHeight+'px')).observe(document.querySelector('header'));
const rowAttr=id=>`data-mark="${id}" draggable="true" onclick="rowClick(event,${q(id)},'t')" ondblclick="if(!event.ctrlKey&&!event.shiftKey&&!event.metaKey)openEdit(${q(id)})" ondragstart="dragId=${q(id)}" ondragover="dragOver(event)" ondragleave="dragOut(this)" ondrop="dropOn(event,${q(id)})"`;
function setHtml(e,h){if(e._h!==h)e.innerHTML=e._h=h}
function relist(){  // draws the Film screen again. Under the open player: when it closes
  if(BULK||VIEW!='film')return;SELLIST=rowIds();if(selRow&&!SELLIST.includes(selRow))selRow=null;
  if(!$('player').hidden){TL.list=filmList();TL.T=filmTimes(TL.list);return}
  for(const x of SELM)if(!SELLIST.includes(x))SELM.delete(x);  // gone, or hidden by the rating filter
  if(SELM.size&&!SELM.has(selRow))SELM.clear();
  ORD1=allOrder();try{renderTl();renderBar();renderSel()}finally{ORD1=null}showMany()}
function filmView(v){FVIEW=v;localStorage.setItem('tc-film-view',v);relist();scrollSel('l')}
function tlHide(set=true){const f=$('filmview');if(set)localStorage.setItem('tc-film-tl',f.classList.contains('notl')?'1':'0');
  const no=localStorage.getItem('tc-film-tl')=='0';f.classList.toggle('notl',no);$('tlhide').textContent=no?'▴ Timeline':'▾';$('tlhide').title=no?'Show the timeline':'Hide the timeline';if(!no&&set){scrollSel('t')}}
tlHide(false);
function renderBar(){
  const list=TL.list,all=minRating?filmOrder().length:list.length,junkN=L.clips.reduce((n,c)=>n+(c.junk?c.marks.length:0),0);
  setHtml($('filmbar'),`<span><b>${countText(list)}</b> · film length <b>${fmt(TL.T.total)}</b></span>
   <button onclick="playFilmFrom(filmIdx(selRow))" ${list.length?'':'disabled'} title="Play the film from the selected piece (P); nothing selected: from the start">▶ Play the film <kbd>P</kbd></button>
   <button onclick="addTitle(selRow)" title="Add a title card after the selected piece, or at the start (H)">+ Title <kbd>H</kbd></button>
   <button onclick="addCard(selRow)" title="Add a map card after the selected piece (M)">+ Map <kbd>M</kbd></button><button onclick="addCard(selRow,true)" title="Add a map card and choose its start and end on the map (Shift+M)">📍 <kbd>⇧M</kbd></button>
   <button onclick="musMenu(this)" title="Add a song from the project's music folder, starting at the selected piece">+ Music 🎵</button>
   <label title="Show, play and export only the selections with at least this rating (cards always)">Rated <select onchange="minRating=+this.value;relist()">${[0,1,2,3,4,5].map(r=>`<option value="${r}" ${r==minRating?'selected':''}>${r?'★'.repeat(r)+' and up':'all'}</option>`).join('')}</select></label>
   <button onclick="if(confirm('Put every selection back in date order? (Ctrl+Z undoes)'))setOrder([])" title="Forget your order and sort by recording date">Sort by date</button>
   ${all>list.length||junkN?`<span class="dim">${[all>list.length?`${all-list.length} hidden by the rating`:'',junkN?`${junkN} in junk clips not shown`:''].filter(Boolean).join(' · ')}</span>`:''}
   <span class="seg"><button class="${FVIEW=='list'?'on':''}" onclick="filmView('list')" title="Your selections as a list, with everything about them">☰ List</button><button class="${FVIEW=='pics'?'on':''}" onclick="filmView('pics')" title="Your selections as pictures: many at once">▦ Pictures</button></span>`)}
function renderSel(){
  const list=TL.list,T=CTIMES=cardTimes(cardList()),auto=capAuto(),box=$('filmrows'),pics=FVIEW=='pics';box.className=pics?'pics':'';
  setHtml($('selempty'),list.length?'':minRating&&filmOrder().length?'No selections with this rating.':'No selections yet. In <b>Clips</b>, press <kbd>S</kbd> to star a moment, <kbd>I</kbd> then <kbd>O</kbd> for a range, or <kbd>A</kbd> for a whole clip.');
  const now=new Set(SELLIST);for(const [id,r] of ROWS)if(!now.has(id)){r.el.remove();ROWS.delete(id)}
  let n=0,at=box.firstChild;
  for(const id of SELLIST){const m=IT(id),top=isTop(m);if(!top)n++;
    const h=pics?picTile(m,auto,n-1):m.kind=='map'?cardRow(m,T):m.kind=='title'?titleRow(m,n-1):selRowHtml(m,auto,n-1);let r=ROWS.get(id);
    if(!r||r.h!==h){const t=document.createElement('template');t.innerHTML=h;const el=t.content.firstElementChild;
      if(r){if(at===r.el)at=el;r.el.replaceWith(el)}ROWS.set(id,r={h,el,num:el.querySelector('.num')});const cv=el.querySelector('canvas');if(cv)thumbIO.observe(cv)}
    if(r.el===at)at=at.nextSibling;else box.insertBefore(r.el,at);
    const k=top?'⬆':String(n);if(r.num.textContent!==k)r.num.textContent=k}
  for(const cv of THUMBS)if(cv.isConnected)drawThumb(cv);else THUMBS.delete(cv)}
function drawThumb(cv){  // the small picture of a map or title card
  const id=cv.dataset.map,cd=CD[id||cv.dataset.title];if(!cd)return;if(!id)return drawTitleCard(cv,cd,0.5);
  const I=cardInfo(id),t=CTIMES[id];if(I.go)return drawMapCard(cv,cd,I,1,{thumb:true});
  drawMapCard(cv,cd,{T:t,prevT:t,P:cardPos(cd,t),PP:cardPos(cd,t)},1,{thumb:true})}
function picTile(m,auto,i){  // a piece as a picture
  const top=isTop(m),c=isCard(m)?null:CL[m.clip],sn=c&&sndOf(m);
  return `<div class="spic ${m.kind=='map'?'map':m.kind=='title'?'title':''} ${top?'top':''}" ${rowAttr(m.id)} title="${esc(nameOf(m))}${c?` · ${esc(c.name)}`:''}${top?` · on top of ${esc(nameOf(MK[m.over.host]))}`:''} · double-click to trim">
   ${c?`<div class="pp" style="${tile(c,(m.in+m.out)/2,176,99)}"></div>`:m.kind=='map'?`<canvas data-map="${m.id}" width="352" height="198"></canvas>`:`<canvas data-title="${m.id}" width="320" height="180"></canvas>`}
   <span class="num"></span><span class="ic">${c?[capOn(m,auto)?'📅':'',m.tx&&m.tx.text?'💬':'',sn=='bg'||top&&sn=='mute'?'':SND_ICON[sn],c.proxy?'':'⏳'].join(''):''}</span><span class="st">${'★'.repeat(m.rating||0)}</span>
   <input class="sname" value="${esc((isCard(m)?m.text:m.name)||'')}" placeholder="${m.kind=='map'?'Map card':m.kind=='title'?'Title card':'Name…'}" onclick="event.stopPropagation()" ondblclick="event.stopPropagation()" onchange="${isCard(m)?`updCard(${q(m.id)},{text:this.value})`:`updateMark(${q(m.id)},{name:this.value})`}" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
   <div class="dim"><b style="color:var(--fg)">${itemLen(m).toFixed(1)} s</b>${c?` · ${nice(c.day)} ${c.time}${spdTag(m)}`:''}</div></div>`}
function selRowHtml(m,auto,i){
  const c=CL[m.clip],d=itemLen(m),cap=capOn(m,auto),top=isTop(m),ho=top&&MK[m.over.host];
  return `<div class="srow ${top?'top':''}" ${rowAttr(m.id)}>
     <span class="num"></span>
     <div class="sth"><div style="${tile(c,m.in,96,54)}" title="in"></div><div style="${tile(c,(m.in+m.out)/2,96,54)}" title="middle"></div><div style="${tile(c,Math.max(m.in,m.out-0.5),96,54)}" title="out"></div></div>
     <div class="sinfo"><input class="sname" value="${esc(m.name||'')}" placeholder="Name this selection…" onclick="event.stopPropagation()" onchange="updateMark(${q(m.id)},{name:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
      <div class="dim"><span class="badge" style="background:${col(c.dev)}">${esc(c.dev)}</span> ${nice(c.day)} ${c.time} · ${esc(c.name)} · ${markLabel(m,c)} · <b style="color:var(--fg)">${d.toFixed(1)} s</b>${c.proxy?'':' · <span class="flag">proxy pending</span>'}${grTag(m)}${stabTag(m)}${m.tx&&m.tx.text?` · 💬 ${esc(m.tx.text)}`:''}${top?` · <span style="color:#ff9ecf">on top ${leadOf(m)?`right after ${esc(nameOf(leadOf(m)))}, over`:`from ${fmtT(topAt(m))} of`} ${esc(nameOf(ho))}</span>`:trTag(m,i)}</div></div>
     <button class="capb ${cap?'on':''}" onclick="event.stopPropagation();toggleCaption(${q(m.id)})" title="${cap?'The date and time show over this selection':'No date over this selection'}${m.caption==null?' (automatic: on for the first selection of each day)':' (set by you)'}. Click or D to switch.">📅${m.caption==null?'':' •'}</button>
     <button class="capb ${sndOf(m)=='feature'?'on':''}" onclick="event.stopPropagation();cycleSnd(${q(m.id)})" title="Camera sound: ${SND_NAMES[sndOf(m)]}${m.snd?'':' (the film\'s default)'}${(m.vol??1)!=1?`, volume ${Math.round(m.vol*100)}%`:''}. Click or F: Feature → Background → Mute.">${SND_ICON[sndOf(m)]}${(m.vol??1)!=1?' '+Math.round(m.vol*100)+'%':''}</button>
     <span class="rate">${rateHtml(m)}</span>
     <button onclick="event.stopPropagation();openEdit(${q(m.id)})" title="Trim in the player (Enter)">Trim</button>
     <button onclick="event.stopPropagation();playFilmFrom(filmIdx(${q(m.id)}))" title="Play the film from here (P)">▶</button>
     <button onclick="event.stopPropagation();deleteSel(${q(m.id)})" title="Delete (Del)">✕</button></div>`}
function countText(list,minR=minRating){
  const nm=list.filter(m=>m.kind=='map').length,nt=list.filter(m=>m.kind=='title').length,ns=list.length-nm-nt;
  return `${ns} selection${ns==1?'':'s'}${nm?` + ${nm} map card${nm==1?'':'s'}`:''}${nt?` + ${nt} title card${nt==1?'':'s'}`:''}${(n=>n?` + ${n} on top`:'')(topPlan(list,filmTimes(list,minR),minR).length)}`}
const trTag=(x,i)=>i&&x.tr?` · <span title="Transition in from the piece before (set by you)">${TR_ICON[x.tr.type]} ${TR_NAMES[x.tr.type]}${x.tr.type!='cut'?` ${x.tr.dur} s`:''}</span>`:'';
function titleRow(m,i){
  return `<div class="srow title" ${rowAttr(m.id)}>
     <span class="num"></span>
     <div class="sth"><canvas class="ttl" data-title="${m.id}" width="320" height="180"></canvas></div>
     <div class="sinfo"><input class="sname" value="${esc(m.text||'')}" placeholder="Title card: the title…" onclick="event.stopPropagation()" onchange="updCard(${q(m.id)},{text:this.value})" onkeydown="if(event.key=='Enter'||event.key=='Escape')this.blur()">
      <div class="dim"><span class="badge" style="background:#c9a0ff">Title</span> ${m.sub?esc(m.sub)+' · ':''}on black · <b style="color:var(--fg)">${cardDur(m).toFixed(1)} s</b>${trTag(m,i)}</div></div>
     <span class="rate"></span>
     <button onclick="event.stopPropagation();openEdit(${q(m.id)})" title="Edit the title card (Enter)">Edit</button>
     <button onclick="event.stopPropagation();playFilmFrom(filmIdx(${q(m.id)}))" title="Play the film from here (P)">▶</button>
     <button onclick="event.stopPropagation();deleteSel(${q(m.id)})" title="Delete (Del)">✕</button></div>`}
async function addTitle(afterId){  // a new title card after afterId (nothing selected: at the start of the film, as an opening title)
  if(isTop(IT(afterId)))afterId=IT(afterId).over.host;
  const list=allOrder(),ids=list.map(x=>x.id),pos=afterId&&ids.includes(afterId)?ids.indexOf(afterId)+1:0;
  const t=list[pos]?chrono(list[pos]):list[pos-1]?chrono(list[pos-1]):Date.now()/1000;
  const old=(L.order||[]).slice(),r=await api('/api/cards',{action:'add',card:{type:'title',t,text:'',dur:4}});if(r.error)return toast(esc(r.error));
  const cd={...r.card,kind:'title'};CD[cd.id]=cd;ids.splice(pos,0,cd.id);await setOrder(ids,false);
  UNDO.push({label:'title card',undo:async()=>{await delCard(cd.id,false);await setOrder(old,false)}});
  if(!$('player').hidden&&PL.mode!='browse'){const k=PL.seq.indexOf(afterId);PL.seq=PL.seq.slice();PL.seq.splice(k<0?0:k+1,0,cd.id)}
  if(VIEW=='film')SELLIST=rowIds();
  PL.ctab='card';openEdit(cd.id);setTimeout(()=>{const e=$('ttext');e.focus()},50);
  toast('Title card added: type the title · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo')}
// several rows selected in the list (Ctrl / Shift + click): SELM holds them all, selRow is the last one clicked
let SELM=new Set(),selAnchor=null,BULK=0;  // BULK: one action on many rows is running, the list is drawn once at its end
const many=()=>SELM.size>1&&SELM.has(selRow)?SELLIST.filter(x=>SELM.has(x)):[];
function rowClick(e,id,other){  // other: where to bring it into view: the timeline (t) after a click in the list, the list (l) after one in the timeline
  if(BULK)return;const ctrl=e.ctrlKey||e.metaKey,a=SELLIST.indexOf(selAnchor??selRow),b=SELLIST.indexOf(id);
  if(!ctrl&&!e.shiftKey)return selectRow(id,other);
  TL.msel=null;if(!SELM.has(selRow))SELM=new Set(selRow?[selRow]:[]);
  if(e.shiftKey&&a>=0){if(!ctrl)SELM.clear();for(const x of SELLIST.slice(Math.min(a,b),Math.max(a,b)+1))SELM.add(x);selAnchor=SELLIST[a];selRow=id}
  else if(SELM.has(id)&&SELM.size>1){SELM.delete(id);selAnchor=selRow=selRow===id?[...SELM].pop():selRow}
  else{SELM.add(id);selAnchor=selRow=id}
  showMany();scrollSel(other)}
function selectAll(){if(!SELLIST.length)return;SELM=new Set(SELLIST);if(!SELLIST.includes(selRow))selRow=SELLIST[0];selAnchor=selRow;TL.msel=null;showMany()}
function showMany(){  // marks what is selected in the list and in the timeline, and shows what can be done with it
  if(VIEW!='film')return;const l=many(),on=new Set(l.length?l:[selRow]),e=$('selmany');
  const mark=(x,id)=>{const y=on.has(id);x.classList.toggle('on',y);x.classList.toggle('many',y&&l.length>0)};
  for(const [id,r] of ROWS)mark(r.el,id);
  document.querySelectorAll('.tlb,.tlp').forEach(x=>mark(x,x.dataset.id||x.dataset.top));document.querySelectorAll('.tlm').forEach(x=>x.classList.toggle('on',x.dataset.mu===TL.msel));
  e.hidden=!l.length;$('tlinfo').hidden=l.length>0;if(!l.length)return tlInfo();
  e.innerHTML=`<b>${l.length} selected</b> <span class="dim">${fmt(l.reduce((n,x)=>n+itemLen(IT(x)),0))}</span>
   <span class="rate">${[1,2,3,4,5].map(k=>`<span onclick="rateMany(${k})" title="Rate them ${k} (${k}; 0 clears)">★</span>`).join('')}</span>
   <button onclick="capMany()" title="Date over them in the film: on / off (D)">📅 <kbd>D</kbd></button><button onclick="sndMany()" title="Their camera sound: Feature → Background → Mute (F)">🔉 <kbd>F</kbd></button>
   <button onclick="spdMany(-1)" title="Slower (Shift+R)">⏱ −</button><button onclick="spdMany(1)" title="Faster (R)">⏱ +</button>
   <button onclick="grAuto()" title="Auto colours: a starting point for each (Q)">🎚️ Auto <kbd>Q</kbd></button><button onclick="grPaste()" title="Paste the copied colours on all of them (Ctrl+V; Ctrl+C on a selection copies)">🎚️ Paste</button><button onclick="grReset()" title="Their colours as recorded">🎚️ ✕</button>
   <button onclick="stabMany()" title="Stabilize them (strength 50; fine-tune each while trimming), or turn it off">🎯 Stabilize</button>
   <button onclick="moveMany(-1)" title="Earlier in the film, side by side (Shift+↑)">↑</button><button onclick="moveMany(1)" title="Later in the film, side by side (Shift+↓)">↓</button>
   <button onclick="delMany()">Delete <kbd>Del</kbd></button><button onclick="selectRow(selRow)">Let go <kbd>Esc</kbd></button>`}
async function bulk(fn){  // one action on many rows: one step to undo
  if(BULK)return false;const n=UNDO.length;let ok=true;if(many().length>20)toast('Working on '+many().length+' rows…');
  BULK=1;try{await fn()}catch(e){ok=false}finally{BULK=0}
  const l=UNDO.splice(n);if(l.length)UNDO.push(undoAll(l));
  relist();if(!ok)toast('⚠ Stopped partway: the connection to tripcut failed. <kbd>Ctrl</kbd>+<kbd>Z</kbd> undoes what was done');return ok}
const undoAll=l=>({label:'change',undo:async()=>{  // what could not be undone stays to be undone again
  BULK=1;try{while(l.length){await l[l.length-1].undo();l.pop()}}catch(e){UNDO.push(undoAll(l));throw e}finally{BULK=0;relist()}}});
async function updateMarks(list,undoable=true){  // [[id, fields]]: one request, all or none
  const old=list.map(([id,f])=>[id,Object.fromEntries(Object.keys(f).map(k=>[k,MK[id][k]??null]))]);
  const r=await api('/api/marks',{action:'updates',updates:list.map(([id,fields])=>({id,fields}))});if(r.error){toast(esc(r.error));return false}
  for(const m of r.marks)if(MK[m.id])Object.assign(MK[m.id],m);
  for(const c of new Set(list.map(([id])=>MK[id]&&MK[id].clip)))if(c)updateCard(c);
  if(undoable)UNDO.push({label:'change',undo:()=>updateMarks(old,false)});relist();return true}
const CTRLZ=' · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo';
async function setMany(f,msg){  // f(selection) = its new fields; cards are left alone
  const l=many().map(x=>MK[x]).filter(Boolean),nc=many().length-l.length;if(!l.length)return toast('Cards do not have this');
  const k=l.length;if(!await updateMarks(l.map(m=>[m.id,f(m)])))return;
  toast(`${msg}: ${k} selection${k==1?'':'s'}${nc?` <span class="dim">(not the ${nc==1?'card':nc+' cards'})</span>`:''}${CTRLZ}`)}
function rateMany(k){const l=many().map(x=>MK[x]).filter(Boolean),v=k&&l.length&&l.every(m=>(m.rating||0)==k)?0:k;return setMany(()=>({rating:v}),v?'Rated '+'★'.repeat(v):'Rating cleared')}
function capMany(){const auto=capAuto(),v=!many().map(x=>MK[x]).filter(Boolean).every(m=>capOn(m,auto));return setMany(m=>({caption:v===auto.has(m.id)?null:v}),v?'📅 Date shown':'Date hidden')}
function sndMany(){const m=MK[selRow]||many().map(x=>MK[x]).find(Boolean),nx=m&&{feature:'bg',bg:'mute',mute:'feature'}[sndOf(m)];return setMany(()=>({snd:nx}),nx?`${SND_ICON[nx]} Camera sound ${SND_NAMES[nx]}`:'')}
function spdMany(d){return setMany(m=>({spd:spdStep(m,d)}),`⏱ ${d>0?'Faster':'Slower'}`)}
async function offMany(){const l=many().filter(x=>isTop(IT(x)));if(!l.length)return toast('None of them is on top of another one');
  await bulk(async()=>{for(const x of l)await takeOff(x)})&&toast(`${l.length} taken off${CTRLZ}`)}
async function delMany(){
  const l=many(),at=(L.music||[]).map(m=>[m.id,m.at]),i=SELLIST.indexOf(l[l.length-1]),left=SELLIST.filter(x=>!l.includes(x)),next=SELLIST.slice(i+1)[0]??left[left.length-1];
  const ok=await bulk(async()=>{UNDO.push({label:'music',undo:async()=>{for(const [id,a] of at){const m=(L.music||[]).find(x=>x.id===id);if(m&&m.at!==a)await updMusic(id,{at:a},false)}}});  // (undone last: the pieces are back)
    for(const x of l)await deleteSel(x)});
  if(next)selectRow(next,true);if(ok)toast(`${l.length} deleted${CTRLZ}`)}
async function placeMany(l,target,after){  // the pieces l, side by side, before / after piece `target`
  const ids=allOrder().map(m=>m.id).filter(x=>!l.includes(x)),k=ids.indexOf(target);if(k<0)return;
  ids.splice(k+(after?1:0),0,...l);await setOrder(ids);scrollSel(true)}
function moveMany(d){  // one place earlier / later; the ones on top go with the piece below
  const l=many().filter(x=>!isTop(IT(x)));if(!l.length)return bulk(async()=>{for(const x of many())await nudgeTop(x,d*0.5)});
  const f=filmList().map(x=>x.id),free=(d>0?f.slice(f.indexOf(l[l.length-1])+1):f.slice(0,f.indexOf(l[0])).reverse())[0];
  if(free)return placeMany(l,free,d>0);  // (nothing beyond them: gathered at that end)
  const x=d>0?l[l.length-1]:l[0],rest=l.filter(y=>y!==x),g=f.filter(y=>l.includes(y)||f.indexOf(y)>f.indexOf(l[0])&&f.indexOf(y)<f.indexOf(l[l.length-1]));
  if(g.length>l.length){const o=f.filter(y=>!l.includes(y));return placeMany(l,d>0?o[o.length-1]:o[0],d>0)}}
function selectRow(id,scroll){  // scroll: bring it into view: true = in the list and the timeline, 'l' / 't' = only there (what you click does not move)
  SELM.clear();selAnchor=selRow=id;TL.msel=null;if(BULK)return;showMany();scrollSel(scroll)}
function scrollSel(w){
  if(!w||!selRow||VIEW!='film'||!$('player').hidden)return;const e=rowEl(selRow),v=$('selview');
  if(e&&w!='t'){const a=e.getBoundingClientRect(),b=v.getBoundingClientRect(),up=a.top-b.top-4,dn=a.bottom-b.bottom+4;  // the next row: just enough; far away: to the middle
    if(up<-2*a.height||dn>2*a.height)v.scrollTop+=(up+dn)/2;else if(up<0)v.scrollTop+=up;else if(dn>0)v.scrollTop+=dn}
  const t=document.querySelector(`.tlb[data-id="${selRow}"],.tlp[data-top="${selRow}"]`),b=$('tlwrap');
  if(t&&b&&w!='l'){const l=t.offsetLeft,r=l+Math.min(t.offsetWidth,b.clientWidth-40);if(l<b.scrollLeft||r>b.scrollLeft+b.clientWidth)b.scrollLeft=Math.max(0,(l+r-b.clientWidth)/2)}}
function rate(id,k){const m=MK[id];if(!m)return CD[id]&&toast('Cards have no rating');const v=(m.rating||0)==k?0:k;updateMark(id,{rating:v}).then(r=>r&&toast(v?`Rated ${'★'.repeat(v)}`:'Rating cleared'))}
function renameSel(id){
  if(!id||!(MK[id]||CD[id]))return;
  if(VIEW=='film'&&$('player').hidden&&rowEl(id)){const e=rowEl(id).querySelector('.sname');e.focus();e.select();return}
  if(CD[id]){const e=$(CD[id].kind=='title'?'ttext':'ctext');if(PL.card===id&&e){sideTab('card');e.focus();e.select()}return}
  if(!$('player').hidden&&PL.mark===id){sideTab('cut');$('pnm').focus();return $('pnm').select()}
  const v=prompt('Name of this selection:',MK[id].name||'');if(v!=null)updateMark(id,{name:v})}
async function deleteSel(id){
  const m=MK[id],cd=CD[id];if(!m&&!cd)return;const nt=m?topsOf(id).length:0;
  const i=SELLIST.indexOf(id),next=SELLIST[i+1]??SELLIST[i-1],wasOn=playing(),posIn=filmList().findIndex(x=>x.id===id);
  const all=allOrder().map(x=>x.id),k=all.indexOf(id),heir=all[k+1]??all[k-1];  // songs starting at this piece move to the next one
  for(const mu of (L.music||[]).filter(x=>x.at===id))if(heir)await updMusic(mu.id,{at:heir},false);
  const t=m||cd,back=isTop(t)&&followers(id).length?await topsSet(freed(id,leadOf(t))):null;  // the ones after it close up
  if(cd)await delCard(id);else await delMark(m.clip,id);
  if(back){const u=UNDO.pop();UNDO.push({label:'delete',undo:async()=>{await u.undo();await back()}})}
  toast(`${cd?(cd.kind=='title'?'Title card':'Map card'):'Selection'} deleted${nt?` · the ${nt==1?'clip':nt+' clips'} on top of it ${nt==1?'is a normal piece':'are normal pieces'} again`:''} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`);
  if(!$('player').hidden&&trimming()&&(PL.mark===id||!IT(PL.mark))){  // goes on with the next one, playing or not
    const b=PL.back;if(b&&MK[b.id]){openEdit(b.id);seek(b.t)}
    else{const l=filmList();if(!l.length)return closePlayer();const n=l[Math.min(l.length-1,Math.max(0,posIn))];wasOn?playFilmFrom(l.indexOf(n)):openEdit(n.id)}}
  else if(VIEW=='film'&&next)selectRow(next,true)}
function moveTo(id,target,after){
  if(!id||id===target)return;
  const ids=allOrder().map(m=>m.id).filter(x=>x!==id);
  ids.splice(ids.indexOf(target)+(after?1:0),0,id);setOrder(ids).then(()=>selectRow(id,true))}
function moveSel(d){if(isTop(IT(selRow)))return nudgeTop(selRow,d*0.5);
  const l=filmList().map(x=>x.id),i=l.indexOf(selRow),j=i+d;if(i<0||j<0||j>=l.length)return;moveTo(selRow,l[j],d>0)}
const dropAfter=(e,el)=>{const r=el.getBoundingClientRect();return FVIEW=='pics'?e.clientX>r.left+r.width/2:e.clientY>r.top+r.height/2};
function dragOut(el){el.classList.remove('dropb','dropa')}
function dragOver(e){e.preventDefault();const el=e.currentTarget,a=dropAfter(e,el);el.classList.toggle('dropa',a);el.classList.toggle('dropb',!a)}
function dropOn(e,target){
  e.preventDefault();dragOut(e.currentTarget);const after=dropAfter(e,e.currentTarget),t=isTop(IT(target))?IT(target).over.host:target;
  const l=many();if(l.includes(dragId)){const p=l.filter(x=>!isTop(IT(x)));dragId=null;  // one of several selected rows: they all move
    if(!p.length)return toast('They are on top of other selections: move them on the timeline');if(!p.includes(t))placeMany(p,t,after);return}
  if(isTop(IT(dragId)))toast('It is on top of another selection: move it on the timeline, or take it off (<kbd>Shift</kbd>+<kbd>B</kbd>)');else moveTo(dragId,t,after);dragId=null}
// one player for the film: openEdit shows a piece, stopped and ready to trim; playFilmFrom plays from a piece
const inFilm=id=>filmList().some(x=>x.id===id)&&(!MK[id]||!!CL[MK[id].clip].proxy);
const editSeq=id=>{const m=IT(id),l=isTop(m)?topsOf(m.over.host).map(x=>x.id):filmList().map(x=>x.id);return l.includes(id)?l:[id]};
function openEdit(id){
  const m=MK[id],cd=CD[id];if(!m&&!cd)return;const shown=!$('player').hidden&&PL.mode!='browse';
  SELLIST=rowIds();PL.cutA=null;
  if(isTop(IT(id))){if(shown&&PL.mark===IT(id).over.host)PL.back={id:PL.mark,t:PL.card?0:cur()};PL.tsel=null}else PL.back=null;
  if(!shown)PL.go=false;
  if(inFilm(id)){PL.seq=filmSeq();setMode('film');return playFilm(PL.seq.indexOf(id),false,false)}
  setMode('edit');PL.tail=null;PL.mark=id;PL.seq=editSeq(id);PL.si=PL.seq.indexOf(id);PL.stopAt=m?m.out:null;selRow=id;
  if(cd)return openCard(id,false);
  if(PL.id===m.clip&&!$('player').hidden&&!PL.card){pause();seek(m.in);drawPlayer()}else openPlayer(m.clip,m.in,false)}
function playerBack(){  // Esc: from a clip on top to the clip below; else closes the player
  if(tselOf()){PL.tsel=null;return drawPlayer()}
  const b=PL.back;if(b&&MK[b.id]&&PL.mark!==b.id){openEdit(b.id);if(!PL.card)seek(b.t);return}closePlayer()}
function playSelection(){if(PL.card)return cardReplay();const m=MK[PL.mark];if(!m)return;if(PL.strip)return toast('No proxy yet for this clip: it is being made');seek(filmPiece().in);setRate();V().play()}
function playFilmFrom(i){
  const l=filmList();if(!l.length)return;if($('player').hidden)PL.go=true;PL.back=null;
  PL.seq=filmSeq();setMode('film');playFilm(Math.max(0,PL.seq.indexOf((l[i]||l[0]).id)))}
function playFilm(i,natural,play=true){  // play: false = shows it, stopped at its start. Else: play item i of PL.seq (a selection or a card), then the next ones; natural: the one before just ended
  if(i>=PL.seq.length){pause();PL.stopAt=null;filmFx(null);toast('End of the film');return}
  const X=piece,it=X(PL.seq[i]);
  if(!it)return playFilm(i+1,natural);
  if(it.clip&&!CL[it.clip].proxy){api('/api/prioritize',{id:it.clip});toast(`Skipped ${esc(CL[it.clip].name)}: its proxy is not ready yet`);return playFilm(i+1,natural)}
  const prev=X(PL.seq[i-1]),next=X(PL.seq[i+1]);
  PL.trIn=prev?trJoin(prev,it):null;PL.trOut=next?trJoin(it,next):null;PL.filmEdge={start:i==0,end:i==PL.seq.length-1};
  if(natural&&PL.trIn&&OVERLAP(PL.trIn.type))snapshot(PL.trIn);else hideSnap();  // the outgoing picture, crossfaded / wiped / slid away
  const cut=PL.trOut&&OVERLAP(PL.trOut.type)?PL.trOut.d:0;  // an overlapping transition starts before this piece's end
  PL.si=i;PL.tail=it.top?it:null;PL.hand=0;PL.mark=selRow=it.top||it.id;PL.switchAt=performance.now();musPrep();  // (again: trims and edits move the music)
  PL.ended=false;if(!tselOf())PL.tsel=null;
  if(isCard(it)){PL.stopAt=null;PL.cardEnd=cardDur(it)-cut;return openCard(it.top||it.id,play)}
  const c=CL[it.clip];PL.stopAt=it.out-cut*spdOf(it);
  if(PL.id===c.id&&!$('player').hidden&&!PL.strip&&!PL.card){stopShuttle();seek(it.in);setRate();if(play)V().play();else V().pause();drawPlayer()}
  else{openPlayer(c.id,it.in,play);PL.pt=it.in}}

// ---------- transitions (between two pieces of the film) and the film's fades ----------
const TR_NAMES={cut:'Cut',fade:'Crossfade',black:'Fade through black',wipe:'Wipe',slide:'Slide'};
const TR_ICON={cut:'|',fade:'╳',black:'◼',wipe:'◧',slide:'⇤'};
const OVERLAP=t=>t=='fade'||t=='wipe'||t=='slide';  // the two pieces overlap: the film gets shorter
// a selection's speed in the film. In and out, and the times of its text, are in seconds of the clip;
// lengths, transitions, fades and music are in seconds of the film: film = clip / speed
const spdOf=m=>(m&&m.spd)||1;
const SPEEDS=[0.1,0.25,0.5,0.75,1,1.5,2,3,4,8],spdTxt=v=>`${+v.toFixed(2)}×`;
const grTag=m=>m.gr?` · <span title="Its own colours: ${grTxt(m.gr)}">🎚️</span>`:'';
const spdTag=m=>spdOf(m)!=1?` <span title="Speed in the film" style="color:#ffb454">⏱ ${spdTxt(spdOf(m))}</span>`:'';
const itemLen=x=>isCard(x)?cardDur(x):(x.out-x.in)/spdOf(x);
function setRate(){  // how fast the video plays: your viewing speed (L), times the selection's own speed inside it
  const v=V(),m=trimming()?MK[PL.mark]:null,t=v.currentTime,on=m&&!PL.card&&PL.id===m.clip&&t>=m.in-0.05&&t<m.out;
  const r=Math.max(0.0625,Math.min(16,PL.rate*(on?spdOf(m):1)));if(Math.abs(v.playbackRate-r)>1e-6)v.playbackRate=r}
async function setSpd(id,spd){
  const m=MK[id];if(!m)return toast(CD[id]?'A card has a length instead of a speed':'Select a selection first');
  if(!(spd>=0.1&&spd<=8)){toast('The speed goes from 0.1 to 8 times');return $('player').hidden?null:renderTrUI()}
  const r=await updateMark(id,{spd});if(!r)return;
  if(!$('player').hidden){if(PL.mode=='film')musPrep();setRate();renderTrUI();PL.ovsig='';drawCaption()}
  toast(`⏱ Speed ${spdTxt(spd)}${spd==1?' (as recorded)':''} · ${itemLen(m).toFixed(1)} s in the film${spdNote(m)?` · ${spdNote(m)}`:''} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
const spdStep=(m,d)=>{const v=spdOf(m);return d>0?SPEEDS.find(x=>x>v+0.001)??8:[...SPEEDS].reverse().find(x=>x<v-0.001)??0.1};
function stepSpd(id,d){setSpd(id,spdStep(MK[id],d))}  // R / Shift+R
function spdNote(m){  // slow motion only has the frames that were recorded
  const f=(CL[m.clip].fps||24)*spdOf(m);return spdOf(m)<1&&f<filmFps()*0.98?`jerky: only ${f<10?f.toFixed(1):Math.round(f)} different pictures per second`:''}
const spdOpts=m=>{const v=spdOf(m),l=SPEEDS.includes(v)?SPEEDS:[...SPEEDS,v].sort((a,b)=>a-b);return l.map(x=>`<option value="${x}" ${x==v?'selected':''}>${spdTxt(x)}${x==1?' (normal)':''}</option>`).join('')};
const filmFps=()=>(S&&S.project&&S.project.settings.exp_fps)||24;
function trOf(x){const P=L.project;return x&&x.tr?{type:x.tr.type,dur:x.tr.dur,own:true}:{type:P.tr_type||'cut',dur:P.tr_dur||0.5,own:false}}
function trJoin(a,b){  // the transition from piece a into piece b as the film plays it (same rule as the export: tr_frames)
  const t=trOf(b),f=filmFps(),na=Math.round(itemLen(a)*f),nb=Math.round(itemLen(b)*f);
  const n=t.type=='cut'?0:Math.min(Math.round(t.dur*f),Math.floor(na/2.2),Math.floor(nb/2.2));
  return n>=2?{type:t.type,d:n/f,own:t.own}:{type:'cut',d:0,own:t.own,short:t.type!='cut'}}
function filmTimes(list,minR=minRating){  // where each piece starts in the film (overlapping transitions pull the next one in), and the length
  const start=[],joins=[],tails=new Map(),R=tailsOf(minR);let t=0,prev=null;  // tails: host id -> [{x, S}]; joins: the transition into each piece
  for(const x of list){const j=prev?trJoin(prev,x):null;if(j&&OVERLAP(j.type))t-=j.d;joins.push(j);start.push(t);t+=itemLen(x);prev=x;
    for(const r of R.get(x.id)||[]){if(!tails.has(x.id))tails.set(x.id,[]);tails.get(x.id).push({x:r,S:t});t+=itemLen(r);prev=r}}
  return{start,total:t,joins,tails}}
async function setTr(id,f){  // a piece's transition in: f.type '' = the film's default
  const x=MK[id]||CD[id];if(!x)return;const cur=trOf(x);
  const tr=f.type===''?null:{type:f.type??cur.type,dur:+(f.dur??cur.dur)};
  if(MK[id])await updateMark(id,{tr});else await updCard(id,{tr});
  if(!$('player').hidden)drawPlayer();relist()}
function tselOf(){const m=PL.tsel&&IT(PL.tsel);return m&&isTop(m)&&m.over.host===PL.mark?m:null}  // the clip on top you clicked in the row over the strip
function sideTab(t){if(PL.card)PL.ctab=t;else{PL.tab=t;localStorage.setItem('tc-tab',t)}if(t!='top')PL.tsel=null;drawPlayer()}
function drawSide(x){  // the panel on the right: one subject at a time; a blue dot: something is set there
  const n=MK[x.id]&&!isTop(x)?topsOf(x.id).length:0,l=PL.card?[['card',x.kind=='title'?'Title card':'Map card'],...(x.kind=='title'?[]:[['top','On top',isTop(x)]])]
    :[['cut','Cut'],['look','Look',!!(x.gr||x.stab)],['snd','Sound',!!(x.snd||(x.vol??1)!=1)],['txt','Text',!!(x.tx||x.caption)],['top','On top',isTop(x)||n]];
  const w=PL.card?PL.ctab:PL.tab??localStorage.getItem('tc-tab'),t=l.some(y=>y[0]==w)?w:l[0][0];$('pside').dataset.tab=t;
  $('ptabs').innerHTML=l.map(([k,name,set])=>`<button class="${k==t?'on':''}" onclick="sideTab('${k}')">${name}${set?` <i>${typeof set=='number'?set:'●'}</i>`:''}</button>`).join('');
  drawSwitches()}
function topRow(m){  // a clip on top in the panel; the chosen one with what you can do about it
  const on=PL.tsel===m.id;
  return `<div class="ptp ${on?'on':''}" onclick="topClick(${q(m.id)})">${isCard(m)?'🗺 ':''}<b>${esc(nameOf(m))}</b> <span class="dim">${leadOf(m)?'right after the one before':'from '+fmtT(topAt(m))} · ${itemLen(m).toFixed(1)} s</span>
   ${on?`<div onclick="event.stopPropagation()"><div class="pr"><button onclick="openEdit(${q(m.id)})" title="Open it: trim it, its colours, its text (or double-click)">Open</button><button onclick="putOnTop(${q(m.id)},PL.mark,cur())" title="Make it start at the playhead">Starts here</button><button onclick="takeOff(${q(m.id)})" title="A normal piece of the film again (Del)">Take off</button></div>
    <div class="pr">${topPlace(m,true)}</div><label title="Crossfade with the picture below, at its start and end (0 = cuts)">Crossfade <input type="number" min="0" max="5" step="0.1" value="${m.over.fade||0}" style="width:56px" onchange="setFade(${q(m.id)},+this.value)"> s</label></div>`:''}</div>`}
function topClick(id,keep){  // chooses a clip on top (again: lets go of it); a second click right away opens it (the row is drawn anew in between: no dblclick event)
  const t=performance.now(),two=PL.tclick&&PL.tclick.id===id&&t-PL.tclick.t<450;PL.tclick=two?null:{id,t};if(two)return openEdit(id);
  PL.tsel=PL.tsel===id&&!keep?null:id;sideTab('top')}
function deleteHere(){const t=tselOf();return t?takeOff(t.id):deleteSel(PL.mark)}  // Del: a clip on top you clicked is only taken off
function renderTrUI(){  // the controls in the panel on the right
  const x=MK[PL.mark]||CD[PL.mark];if(!x)return;const P=L.project,t=trOf(x),a=document.activeElement;
  const tb=$('pover'),top=isTop(x);$('ptrbox').hidden=top;drawSide(x);
  if(x.kind!='title'&&!(tb.contains(a)&&a.tagName=='INPUT')){const h=top&&MK[x.over.host];
    tb.innerHTML=top?`<p>On top of <b>${esc(nameOf(h))}</b></p><div class="pr">${topPlace(x)}</div><p><label title="Crossfade with the picture below, at its start and end (0 = cuts)">Crossfade <input type="number" min="0" max="5" step="0.1" value="${x.over.fade||0}" style="width:56px" onchange="setFade(PL.mark,+this.value)"> s</label></p><div class="pr"><button onclick="openEdit(${q(h.id)})" title="Open the clip below: there you can drag this one along its strip">Open the clip below</button><button onclick="takeOff(PL.mark)" title="Make it a normal piece of the film again">Take off <kbd>⇧B</kbd></button></div>`
      :isCard(x)?'<p class="dim">The map can show over the clip before it, whose sound goes on.</p><button onclick="topCard(PL.mark)">⬆ Put on top of the clip before it <kbd>B</kbd></button>'
      :`<button onclick="topPick(PL.mark,cur())" title="Show another clip or a map on top from here, while the sound of this one goes on">⬆ Put a clip or a map on top here <kbd>B</kbd></button>${topsOf(x.id).map(topRow).join('')||'<p class="dim">Nothing is on top of this selection. What you put on top covers the picture; the sound of this one goes on.</p>'}<p class="dim">In the row over the strip: click one to choose it, drag it to move it, drag its edges to trim it, double-click to open it.</p>`}
  const ps=(PL.seq||[]).filter(y=>!isTop(IT(y))&&!y.startsWith('tail:')),i=ps.indexOf(x.id),prev=i>0?((tailsOf().get(ps[i-1])||[]).pop()||piece(ps[i-1])):null;
  if(a!==$('ptrtype')){$('ptrtype').innerHTML=[['',`default (${TR_NAMES[P.tr_type||'cut']})`],...Object.entries(TR_NAMES)].map(([v,n])=>`<option value="${v}">${n}</option>`).join('');$('ptrtype').value=x.tr?x.tr.type:''}
  if(a!==$('ptrdur')){$('ptrdur').value=t.dur;$('ptrdur').disabled=t.type=='cut'}
  const j=prev?trJoin(prev,x):null;
  $('ptrnote').textContent=!prev?(i==0?`first piece: the film fades in from black (${P.fade_in||0} s)`:''):j.short?'too short here: it becomes a cut':t.type!='cut'&&j.d<t.dur-0.01?`shortened to ${j.d.toFixed(2)} s to fit`:'';
  if(MK[x.id]){const m=x,tx=m.tx||{};renderGr(m);
    if(a!==$('ptx'))$('ptx').value=tx.text||'';if(a!==$('ptxs'))$('ptxs').value=tx.sub||'';$('ptxpos').value=tx.pos||'bottom';
    const sp=spdOf(m),len=itemLen(m);$('ptxwhen').textContent=!tx.text?'':(!tx.from&&!tx.to)?'whole selection':`${fmtTC((tx.from||0)/sp)} – ${tx.to?fmtTC(Math.min(tx.to/sp,len)):'end'}`;
    if(a!==$('psnd')){$('psnd').innerHTML=[['',`default (${SND_NAMES[isTop(m)?'mute':P.snd_def||'bg']})`],...Object.entries(SND_NAMES)].map(([v,n])=>`<option value="${v}">${v?SND_ICON[v]+' ':''}${n}</option>`).join('');$('psnd').value=m.snd||''}
    if(a!==$('pvol'))$('pvol').value=m.vol??1;$('pvoll').textContent=Math.round((m.vol??1)*100)+'%';
    if(a!==$('pspd'))$('pspd').innerHTML=spdOpts(m);if(a!==$('pspdn'))$('pspdn').value=sp;$('pspdw').textContent=`${len.toFixed(1)} s in the film${spdNote(m)?` · ${spdNote(m)}`:''}`}}
async function setTx(f){
  const m=MK[PL.mark];if(!m)return;const tx={...(m.tx||{text:'',sub:'',pos:'bottom',from:0,to:0}),...f};
  if(!String(tx.text||'').trim()){if(m.tx&&'text' in f){await updateMark(m.id,{tx:null});toast('Text removed · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo')}else if(!('text' in f))toast('Type the text first');return}
  await updateMark(m.id,{tx});PL.ovsig='';drawCaption()}
function txWhen(w){
  const m=MK[PL.mark];if(!m)return;if(!m.tx||!m.tx.text)return toast('Type the text first'),$('ptx').focus();
  const t=Math.max(0,Math.min(m.out-m.in,cur()-m.in));
  if(w=='whole')return setTx({from:0,to:0});
  if(w=='from'){if(m.tx.to&&t>=m.tx.to)return toast('That is after the end of the text');return setTx({from:t})}
  if(t<=(m.tx.from||0)+0.1)return toast('That is before the start of the text');return setTx({to:t})}
function hideSnap(){const c=$('ptrc');c.hidden=true;PL.snap=null;['pv','pgr','pmap','pcap'].forEach(id=>$(id).style.transform='')}
function snapshot(tr){  // the picture showing now, kept on #ptrc while the next piece starts under it
  const pv=$('pview'),c=$('ptrc'),r=pv.getBoundingClientRect(),dpr=window.devicePixelRatio||1;
  c.width=Math.round(r.width*dpr);c.height=Math.round(r.height*dpr);c.style.width=r.width+'px';c.style.height=r.height+'px';
  const ctx=c.getContext('2d');ctx.fillStyle='#000';ctx.fillRect(0,0,c.width,c.height);
  const put=(el,x,y,w,h)=>{try{ctx.drawImage(el,(x-r.left)*dpr,(y-r.top)*dpr,w*dpr,h*dpr)}catch(e){}};
  if(PL.card){const b=$('pmap').getBoundingClientRect();put($('pmap'),b.left,b.top,b.width,b.height)}
  else{const v=V();if(!v.hidden&&v.videoWidth){const b=v.getBoundingClientRect(),s=Math.min(b.width/v.videoWidth,b.height/v.videoHeight),w=v.videoWidth*s,h=v.videoHeight*s;
      put(!$('pgr').hidden?$('pgr'):v,b.left+(b.width-w)/2,b.top+(b.height-h)/2,w,h)}
    if(!$('pcap').hidden){const b=$('pcap').getBoundingClientRect();put($('pcap'),b.left,b.top,b.width,b.height)}}
  c.hidden=false;c.style.opacity=1;c.style.clipPath='';c.style.transform='';PL.snap={type:tr.type,d:tr.d}}
function filmFx(rel){  // the film preview's fades: black over the picture, sound volume, and the outgoing still (rel: s into the piece)
  const v=V();
  if(rel==null||PL.mode!='film'){$('pblack').style.opacity=0;v.volume=1;hideSnap();musStop();topHide(true);return}
  const x=filmPiece();if(!x)return;
  if(!PL.eye||offPiece(x)){$('pblack').style.opacity=0;v.volume=1;return hideSnap()}
  const P=L.project,len=itemLen(x),ti=PL.trIn,to=PL.trOut,E=PL.filmEdge||{},snd=Math.max(0.02,P.snd_fade??0.25);
  const cl=u=>Math.max(0,Math.min(1,u)),end=to&&OVERLAP(to.type)?len-to.d:len;
  let blk=0,thru=0,vol=1;  // thru: a fade through black between two pieces, under a clip on top
  if(E.start&&P.fade_in>0){blk=Math.max(blk,1-rel/P.fade_in);vol=Math.min(vol,rel/P.fade_in)}
  if(E.end&&P.fade_out>0){blk=Math.max(blk,1-(len-rel)/P.fade_out);vol=Math.min(vol,(len-rel)/P.fade_out)}
  if(ti){if(ti.type=='black'){thru=Math.max(thru,1-rel/(ti.d/2));vol=Math.min(vol,rel/(ti.d/2))}else if(OVERLAP(ti.type))vol=Math.min(vol,rel/ti.d);else vol=Math.min(vol,rel/snd)}
  if(to){if(to.type=='black'){thru=Math.max(thru,1-(len-rel)/(to.d/2));vol=Math.min(vol,(len-rel)/(to.d/2))}else if(OVERLAP(to.type))vol=Math.min(vol,(end-rel)/0.12);else vol=Math.min(vol,(len-rel)/snd)}
  if(!playing())blk=thru=0;  // stopped: the picture itself
  $('pblack').style.opacity=Math.max(cl(blk),cl(thru)*(1-(PL.topA||0))).toFixed(3);v.volume=cl(vol)*(x.clip?Math.min(1,camGain(x)):1);  // the selection's sound level (the preview cannot go above 100%)
  const sn=PL.snap;if(sn){const u=cl(rel/sn.d),c=$('ptrc');
    if(u>=1)return hideSnap();
    if(sn.type=='fade')c.style.opacity=1-u;
    else if(sn.type=='wipe')c.style.clipPath=`inset(0 ${u*100}% 0 0)`;
    else{c.style.transform=`translateX(${-u*100}%)`;['pv','pgr','pmap','pcap'].forEach(id=>$(id).style.transform=`translateX(${(1-u)*100}%)`)}}}

// ---------- grading: camera match, then the selection's own colours, then the film look ----------
// One function (gradeFn) does the colour maths. It fills a table (LUT) that the graphics card applies to the video
// here and ffmpeg applies in the export, so both look the same. Bump GRADE_VERSION (server) when it changes.
const GR_LOOKS={none:['No look','the colours as recorded'],natural:['Natural','clean, a little more contrast and colour'],warm:['Warm film','warmer, soft highlights, slightly faded blacks'],
  sea:['Sea & skin','strong contrast, teal sea and sky, warm skin'],pastel:['Soft pastel','light and airy, low contrast, muted colours']};
const GR_NAMES=['Brightness','Warmth','Contrast','Saturation'],LUMA=(r,g,b)=>.2126*r+.7152*g+.0722*b,c01=x=>x<0?0:x>1?1:x;
function fitGamut(o){  // colours that do not exist lose saturation, not brightness
  const y=c01(LUMA(o[0],o[1],o[2]));let k=1;for(let i=0;i<3;i++){const x=o[i];if(x>1)k=Math.min(k,(1-y)/(x-y));else if(x<0)k=Math.min(k,y/(y-x))}
  if(k<1)for(let i=0;i<3;i++)o[i]=c01(y+(o[i]-y)*k);return o}
function saturate(o,f){const y=LUMA(o[0],o[1],o[2]);for(let i=0;i<3;i++)o[i]=y+(o[i]-y)*f}
const sCurve=(()=>{const p=.45,k=6,g=x=>1/(1+Math.exp(-k*(x-p))),a=g(0),b=g(1);return x=>(g(x)-a)/(b-a)})();
function adjustFn([b,w,c,s]){  // each -100..100
  const a=w/100*.16,n=1/LUMA(1+a,1,1-a),R=(1+a)*n,G=n,B=(1-a)*n,e=Math.pow(2,-b/100),t=Math.abs(c)/100;
  const T=new Float32Array(1026);if(b||c)for(let i=0;i<1026;i++){let x=Math.min(1,i/1024);if(b)x=Math.pow(x,e);T[i]=c>0?x+(sCurve(x)-x)*t:c<0?x+(.45-x)*.5*t:x}
  const tone=x=>{x=c01(x)*1024;const i=x|0;return T[i]+(T[i+1]-T[i])*(x-i)};
  return o=>{if(w){o[0]*=R;o[1]*=G;o[2]*=B;fitGamut(o)}
    if(b||c){o[0]=tone(o[0]);o[1]=tone(o[1]);o[2]=tone(o[2])}
    if(s){saturate(o,1+s/100);fitGamut(o)}return o}}
const hueBand=(x,a,b,c,d)=>x<=a||x>=d?0:x<b?(x-a)/(b-a):x>c?(d-x)/(d-c):1;  // 0 outside a..d, 1 from b to c
function hueOf(o){const[r,g,b]=o,M=Math.max(r,g,b),d=M-Math.min(r,g,b);if(d<1e-6)return 0;const h=M==r?(g-b)/d:M==g?2+(b-r)/d:4+(r-g)/d;return(h*60+360)%360}
function splitTone(o,sh,hi){  // tints the shadows / the highlights; black and white stay neutral
  const y=c01(LUMA(o[0],o[1],o[2])),a=(1-y)*(1-y)*Math.min(1,y*6),b=y*y*Math.min(1,(1-y)*5);for(let i=0;i<3;i++)o[i]+=sh[i]*a+hi[i]*b}
const LOOK_FN={
  natural:(()=>{const a=adjustFn([3,0,22,12]);return o=>a(o)})(),
  warm:(()=>{const a=adjustFn([4,26,8,-10]);return o=>{a(o);splitTone(o,[.012,0,-.008],[.02,.006,-.03]);for(let i=0;i<3;i++)o[i]=.045+o[i]*.925;return fitGamut(o)}})(),
  sea:(()=>{const a=adjustFn([0,4,38,0]);return o=>{a(o);
    const h=hueOf(o),blue=hueBand(h,165,200,235,262),skin=hueBand(h,4,16,40,56);
    if(blue){const M=Math.max(o[0],o[1],o[2]),m=Math.min(o[0],o[1],o[2]),d=M-m,y=LUMA(o[0],o[1],o[2]),q=(h-(h-188)*.6*blue)/60;  // blues turn towards teal, as bright as before
      if(q<3){o[0]=m;o[1]=M;o[2]=m+(q-2)*d}else if(q<4){o[0]=m;o[1]=M-(q-3)*d;o[2]=M}else{o[0]=m+(q-4)*d;o[1]=m;o[2]=M}
      const k=y-LUMA(o[0],o[1],o[2]);for(let i=0;i<3;i++)o[i]+=k}
    saturate(o,1+.12*blue+.1*skin);splitTone(o,[-.02,.008,.016],[.016,.004,-.014]);return fitGamut(o)}})(),
  pastel:(()=>{const a=adjustFn([22,5,-34,-26]);return o=>{a(o);splitTone(o,[.01,.004,.014],[.008,0,.002]);for(let i=0;i<3;i++)o[i]=.05+o[i]*.94;return fitGamut(o)}})()};
function gradeFn(g){  // g: what gradeOf gives. Returns f([r,g,b]) that changes the colour in place
  const l=[g.m&&adjustFn(g.m),g.a&&adjustFn(g.a)].filter(Boolean),look=g.k&&LOOK_FN[g.l],k=g.k/100,t=[0,0,0];
  return o=>{for(const f of l)f(o);if(look){t[0]=o[0];t[1]=o[1];t[2]=o[2];look(t);for(let i=0;i<3;i++)o[i]+=(t[i]-o[i])*k}return o}}
const GR_REF=()=>(L.devices.find(d=>/fuji/i.test(d.name))||[...L.devices].sort((a,b)=>b.count-a.count)[0]||{}).name;
const camOf=c=>c.dev+(c.hlg?' (HDR)':'');  // for the match, a phone's HDR clips are a camera of their own: much brighter
function matchOf(dev){const P=L.project,c=P.gr_on&&(P.gr_cams||{})[dev];if(!c||dev==c.ref)return null;const v=c.v.map(x=>Math.round(x*c.k/100));return v.some(Boolean)?v:null}
function gradeOf(m){  // everything that shapes the colours of selection m in the film, or null: as recorded
  const P=L.project,k=P.gr_look&&P.gr_look!='none'?P.gr_str:0,a=GR.live&&GR.live.id==(m.top||m.id)?GR.live.v:m.gr;
  const g={m:matchOf(camOf(CL[m.clip])),a:a&&a.some(Boolean)?a:null,l:k?P.gr_look:'none',k};return g.m||g.a||k?g:null}
const GR={live:null,raw:false,luts:new Map(),clip:null,imgs:new Map(),busy:''};  // live: a slider being dragged; raw: C is held
function lutOf(g,n=33){  // the table, red changing fastest
  const key=n+JSON.stringify(g);let t=GR.luts.get(key);if(t)return t;
  const f=gradeFn(g),o=[0,0,0];t=new Float32Array(n*n*n*3);let i=0;
  for(let b=0;b<n;b++)for(let v=0;v<n;v++)for(let r=0;r<n;r++){o[0]=r/(n-1);o[1]=v/(n-1);o[2]=b/(n-1);f(o);t[i++]=c01(o[0]);t[i++]=c01(o[1]);t[i++]=c01(o[2])}
  t.key=key;GR.luts.set(key,t);if(GR.luts.size>60)GR.luts.delete(GR.luts.keys().next().value);return t}
// ----- preview: a canvas over each video, drawn by the graphics card
function glOf(cv){
  if(cv.G&&!cv.G.gl.isContextLost()||cv.G===null)return cv.G;
  const gl=cv.getContext('webgl2',{alpha:false,antialias:false,preserveDrawingBuffer:true});
  if(!gl){cv.G=null;toast('⚠ This browser cannot show the grading (no WebGL 2). The export has it.');return null}
  if(gl.isContextLost())return null;
  if(!cv.lostCb){cv.lostCb=true;cv.addEventListener('webglcontextlost',e=>{e.preventDefault();cv.G=undefined;cv.ok=false});cv.addEventListener('webglcontextrestored',()=>{cv.G=undefined;cv.sig=''})}
  const sh=(t,s)=>{const x=gl.createShader(t);gl.shaderSource(x,s);gl.compileShader(x);return x},p=gl.createProgram();
  gl.attachShader(p,sh(gl.VERTEX_SHADER,`#version 300 es
out vec2 u;void main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);u=vec2(p.x,1.-p.y);gl_Position=vec4(p*2.-1.,0,1);}`));
  gl.attachShader(p,sh(gl.FRAGMENT_SHADER,`#version 300 es
precision highp float;precision highp sampler3D;in vec2 u;out vec4 o;uniform sampler2D v;uniform sampler3D t;uniform vec4 s;uniform float a;
void main(){vec2 q=(u-.5)*vec2(a,1.);q=vec2(s.x*q.x-s.y*q.y,s.y*q.x+s.x*q.y)+s.zw;vec3 c=texture(v,q/vec2(a,1.)+.5).rgb;float n=float(textureSize(t,0).x);o=vec4(texture(t,(c*(n-1.)+.5)/n).rgb,1);}`));
  gl.linkProgram(p);gl.useProgram(p);gl.uniform1i(gl.getUniformLocation(p,'v'),0);gl.uniform1i(gl.getUniformLocation(p,'t'),1);
  const tex=(u,k)=>{const x=gl.createTexture();gl.activeTexture(gl.TEXTURE0+u);gl.bindTexture(k,x);for(const a of [gl.TEXTURE_MIN_FILTER,gl.TEXTURE_MAG_FILTER])gl.texParameteri(k,a,gl.LINEAR);
    for(const a of [gl.TEXTURE_WRAP_S,gl.TEXTURE_WRAP_T,...(k==gl.TEXTURE_3D?[gl.TEXTURE_WRAP_R]:[])])gl.texParameteri(k,a,gl.CLAMP_TO_EDGE)};
  tex(0,gl.TEXTURE_2D);tex(1,gl.TEXTURE_3D);gl.pixelStorei(gl.UNPACK_ALIGNMENT,1);return cv.G={gl,lut:null,s:gl.getUniformLocation(p,'s'),a:gl.getUniformLocation(p,'a')}}
function drawGraded(v,cv,g,p3,st){  // the picture video v shows now, graded, on canvas cv; false: nothing to show
  const G=v.readyState>=2&&v.videoWidth?glOf(cv):null;if(!G)return false;const gl=G.gl,n=GR.live?17:33,t=lutOf(g,n);  // a coarser table while you drag a slider
  if(cv.width!==v.videoWidth||cv.height!==v.videoHeight){cv.width=v.videoWidth;cv.height=v.videoHeight}
  if(G.lut!==t.key){gl.activeTexture(gl.TEXTURE1);gl.texImage3D(gl.TEXTURE_3D,0,gl.RGB16F,n,n,n,0,gl.RGB,gl.FLOAT,t);G.lut=t.key}
  let src=v;if(p3){src=GR.flat=GR.flat||document.createElement('canvas');if(src.width!==cv.width||src.height!==cv.height){src.width=cv.width;src.height=cv.height}src.getContext('2d').drawImage(v,0,0)}  // phones' P3 colours: only a 2D canvas converts them
  gl.activeTexture(gl.TEXTURE0);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,src);
  gl.uniform4f(G.s,...(st||[1,0,0,0]));gl.uniform1f(G.a,cv.width/cv.height);
  gl.viewport(0,0,cv.width,cv.height);gl.drawArrays(gl.TRIANGLES,0,3);return true}
function gradeVideo(v,cv,m,top){
  const sb=m&&!GR.raw?stabOf(m):null,ft=frameT(v),st=sb&&stabAt(sb,ft),g=m&&!GR.raw?gradeOf(m)||(st?NOGRADE:null):null;
  if(!g){cv.hidden=true;v.style.visibility='';cv.sig='';cv.ok=false;return}
  const sig=[v.currentSrc,v.currentTime,v.readyState,v.seeking,JSON.stringify(g),st?ft+'_'+st:''].join();
  if(sig!==cv.sig){cv.sig=sig;cv.hot=20}  // paused: a few more times, as the new picture can come a moment after its time
  if(cv.hot>0){cv.hot--;if(drawGraded(v,cv,g,CL[m.clip].p3,st)){cv.ok=true;cv.from=v.currentSrc}else if(cv.from!==v.currentSrc)cv.ok=false}
  cv.hidden=!cv.ok;v.style.visibility=cv.G===null?'':'hidden';if(top)cv.style.opacity=v.style.opacity}
function gradeTick(){  // after each turn of the player's loop
  const v=V(),m=PL.mode!='browse'&&!PL.card&&!PL.strip&&!v.hidden?MK[PL.mark]:null;
  gradeVideo(v,$('pgr'),m&&m.clip===PL.id?m:null);
  TV().forEach((t,i)=>gradeVideo(t,$('pgr'+(i+2)),+t.style.opacity>0?MK[t.dataset.id]:null,true))}
// ----- stabilization: the server measures the camera's movement and gives each frame's shift and turn (stab_fix)
const NOGRADE={m:null,a:null,l:'none',k:0},STB={map:new Map(),last:new Map(),live:null,busy:false,next:0,err:''};  // live: the slider being dragged
function frameT(v){  // the time of the frame that shows now
  if(!v.ftOn&&v.requestVideoFrameCallback){v.ftOn=true;const f=(_,x)=>{v.ft=x.mediaTime;v.ftFrom=v.currentSrc;v.requestVideoFrameCallback(f)};v.requestVideoFrameCallback(f)}
  return v.ft!=null&&v.ftFrom===v.currentSrc&&!(v.paused&&!v.seeking&&Math.abs(v.ft-v.currentTime)>.1)?v.ft:v.currentTime}
function stabSrc(m){return MK[m.top||m.id]||m}  // the rest of a clip on top: stabilized as part of the whole selection
function stabK(m){m=stabSrc(m);return STB.live&&STB.live.id==m.id?STB.live.k:m.stab||0}
function stabOf(m){  // the corrections of selection m (null: off, or not known yet; then asks for them)
  m=stabSrc(m);const k=stabK(m);if(!k)return null;
  const key=[m.id,m.in,m.out,k].join(),r=STB.map.get(key);if(r)return r;
  if(!STB.busy&&performance.now()>STB.next){STB.busy=true;
    getJSON(`/api/stab?id=${m.id}&k=${k}`).then(r=>{if(r.t){STB.map.set(key,r);STB.last.set(m.id,r);STB.err='';if(STB.map.size>150)STB.map.delete(STB.map.keys().next().value)}else{STB.err=r.error||'';STB.next=performance.now()+(r.error?5000:500)}})
      .catch(()=>{STB.next=performance.now()+2000}).finally(()=>{STB.busy=false;stabNote()})}
  return STB.live?STB.last.get(m.id)||null:null}
function stabAt(r,t){  // what the shader needs for the frame at t
  let a=0,b=r.t.length-1;if(b<1||t<r.t[0]-.002||t>r.t[b]+.05)return null;
  while(a<b){const c=(a+b+1)>>1;if(r.t[c]<=t+.002)a=c;else b=c-1}
  const[x,y,w]=r.d.slice(a*3,a*3+3);return[Math.cos(w)/r.z,Math.sin(w)/r.z,x,y]}
function stabNote(){const e=$('pstabn'),m=MK[PL.mark];if(!e||!m)return;const k=stabK(m),s=stabSrc(m),r=k&&STB.map.get([s.id,s.in,s.out,k].join()),x=(J&&J.export)||{};
  if($('pstabl'))$('pstabl').textContent=k||'off';
  e.textContent=!k?'':r?`zoomed ${Math.round((r.z-1)*100)}%${r.weak?' · hard to measure (too few details, or everything moves): check the result':''}`:STB.live?'':STB.err?'could not measure this clip: '+STB.err:PL.strip?'needs the proxy first':x.running?'shows after the export':J&&J.paused?'waits: background work is paused':'measuring the movement…'}
function stabSlide(k,done){const m=MK[PL.mark];if(!m)return;STB.live={id:m.id,k};stabNote();
  if(done)updateMark(m.id,{stab:k||null}).then(()=>{STB.live=null;STB.next=0;stabNote()})}
function stabMany(){const on=!many().map(x=>MK[x]).filter(Boolean).every(m=>m.stab);return setMany(m=>({stab:on?m.stab||50:null}),on?'🎯 Stabilized':'Stabilization off')}
const stabPlan=m=>{const s=stabSrc(m);return s.stab?{k:s.stab,a:s.in,b:s.out}:null};
const stabTag=m=>m.stab?` · <span title="Stabilized: ${m.stab}">🎯</span>`:'';
// ----- measuring pictures, from the preview strips (about one frame per second)
async function stripImg(c){  // the last few are kept
  const k=c.id+c.strip.v;let im=GR.imgs.get(k);
  if(!im){im=new Image();im.src=`/strip/${c.id}.jpg?v=${c.strip.v}`;GR.imgs.set(k,im);if(GR.imgs.size>6)GR.imgs.delete(GR.imgs.keys().next().value)}
  await im.decode();return im}
async function pixels(c,a,b,max=10){  // [[r, g, b]…] of up to max frames between seconds a and b of clip c
  const s=c.strip;if(!s)return null;const im=await stripImg(c),tw=im.naturalWidth/s.cols,th=im.naturalHeight/s.rows,w=32,h=18;
  const i0=Math.max(0,Math.min(s.n-1,Math.floor(a/s.interval))),i1=Math.max(i0,Math.min(s.n-1,Math.ceil(b/s.interval)-1)),n=Math.min(max,i1-i0+1);
  const cv=document.createElement('canvas');cv.width=w;cv.height=h*n;const x=cv.getContext('2d',{willReadFrequently:true});x.imageSmoothingQuality='high';
  const k=c.w&&c.h?Math.min(1,c.w/c.h*th/tw):1,kh=c.w&&c.h?Math.min(1,tw/(c.w/c.h*th)):1;  // without the black bars next to vertical clips
  for(let j=0;j<n;j++){const i=n>1?Math.round(i0+j*(i1-i0)/(n-1)):Math.round((i0+i1)/2);
    x.drawImage(im,(i%s.cols+(1-k)/2)*tw+1,(Math.floor(i/s.cols)+(1-kh)/2)*th+1,tw*k-2,th*kh-2,0,j*h,w,h)}
  const d=x.getImageData(0,0,w,h*n).data,out=[];for(let i=0;i<d.length;i+=4)out.push([d[i]/255,d[i+1]/255,d[i+2]/255]);return out}
function measurePx(px){  // mid, low, high: brightness; warm: red against blue; chroma: how colourful
  const ys=[];let warm=0,ch=0;for(const[r,g,b]of px){const y=LUMA(r,g,b),u=(b-y)/1.8556,v=(r-y)/1.5748;ys.push(y);warm+=v-u;ch+=Math.hypot(u,v)}
  ys.sort((a,b)=>a-b);const q=p=>ys[Math.round(p*(ys.length-1))];return{mid:q(.5),low:q(.05),high:q(.95),warm:warm/px.length,chroma:ch/px.length}}
function thinOut(l,n){if(l.length<=n)return l;const k=l.length/n;return Array.from({length:n},(_,i)=>l[Math.floor(i*k)])}
function solveGr(px,v,i,key,want,lo,hi){  // sets v[i] so that the pictures measure `want` (each measure grows with its value)
  for(let k=0;k<7;k++){v[i]=(lo+hi)/2;const f=adjustFn(v);if(measurePx(px.map(p=>f([...p])))[key]<want)lo=v[i];else hi=v[i]}v[i]=Math.round((lo+hi)/2)}
async function autoFor(m){  // Auto: a starting point for selection m, on top of the camera match; null without a preview
  const c=CL[m.clip];let px=await pixels(c,m.in,m.out);if(!px)return null;
  const mt=matchOf(camOf(c));px=thinOut(px,1500);if(mt){const f=adjustFn(mt);px.forEach(p=>f(p))}
  const v=[0,0,0,0],a=measurePx(px),grey=px.filter(p=>{const y=LUMA(...p),u=(p[2]-y)/1.8556,w=(p[0]-y)/1.5748;return y>.2&&y<.9&&Math.hypot(u,w)<.07});
  const w=measurePx(grey.length?grey:px).warm,cast=Math.sign(w)*Math.max(0,Math.abs(w)-.03);
  if(cast&&grey.length>px.length*.08)solveGr(grey,v,1,'warm',w-cast*.6,-35,35);  // a colour cast on what should be grey, if it stands out
  v[2]=Math.round(Math.max(-12,Math.min(35,(.68-(a.high-a.low))*80)));
  solveGr(px,v,0,'mid',a.mid+(.46-a.mid)*.45,-35,35);  // a good part of the way: night stays night
  const f=adjustFn(v),ch=measurePx(px.map(p=>f([...p]))).chroma;if(ch<.032&&ch>.008)solveGr(px,v,3,'chroma',Math.min(.032,ch*1.25),0,20);
  return v.map(x=>Math.abs(x)<3?0:x)}
// ----- camera match: from clips that two cameras filmed close in time. Only brightness, warmth and saturation:
// contrast and tint differ from scene to scene, not from camera to camera.
const grCams=()=>{const n=new Map();for(const c of L.clips)n.set(camOf(c),{name:camOf(c),dev:c.dev,count:(n.get(camOf(c))||{count:0}).count+1});return[...n.values()].sort((a,b)=>a.name<b.name?-1:1)};
const MATCH_WIN=2700,MATCH_MIN=15;  // with fewer pairs, it fits those clips and not the others

async function workMatch(){
  if(GR.busy)return;const ref=GR_REF(),ok=c=>c.strip&&!c.junk&&c.dur>=1&&!c.hdrs,R=L.clips.filter(c=>camOf(c)==ref&&ok(c));
  const old=L.project.gr_cams||{},cams={},med=l=>{const a=[...l].sort((x,y)=>x-y);return a.length%2?a[a.length>>1]:(a[a.length/2-1]+a[a.length/2])/2};
  const M=new Map(),meas=async c=>{if(!M.has(c.id)){const px=await pixels(c,0,c.dur,12);M.set(c.id,{px:thinOut(px,160),m:measurePx(px)})}return M.get(c.id)},notes=[];
  try{for(const d of grCams()){if(d.name==ref)continue;
    const pairs=L.clips.filter(c=>camOf(c)==d.name&&ok(c)).map(c=>({c,r:R.filter(x=>Math.abs(x.t-c.t)<=MATCH_WIN).sort((a,b)=>Math.abs(a.t-c.t)-Math.abs(b.t-c.t)).slice(0,3)})).filter(x=>x.r.length);
    if(pairs.length<MATCH_MIN){if(d.count>1)notes.push(`${d.name}: only ${pairs.length} clip${pairs.length==1?'':'s'} filmed close to a ${ref} clip, too few to match it (${MATCH_MIN} needed)`);continue}
    const use=thinOut(pairs,60),D={mid:[],warm:[],chroma:[]},A=[];let px=[];
    for(const[i,x]of use.entries()){GR.busy=`${d.name}: comparing clip ${i+1} of ${use.length}…`;renderGrade();
      const a=await meas(x.c),r=[];for(const y of x.r)r.push((await meas(y)).m);
      for(const k in D)D[k].push(r.reduce((s,y)=>s+y[k],0)/r.length-a.m[k]);px=px.concat(a.px);A.push({px:a.px,r})}
    px=thinOut(px,2400);const b=measurePx(px),v=[0,0,0,0],mid=med(D.mid),warm=med(D.warm),ch=med(D.chroma);
    for(let k=0;k<2;k++){solveGr(px,v,1,'warm',b.warm+warm,-60,60);solveGr(px,v,0,'mid',b.mid+mid,-80,50);solveGr(px,v,3,'chroma',b.chroma+ch,-40,60)}
    const gap=(v,k)=>{const f=adjustFn(v);return A.reduce((s,x)=>s+Math.abs(measurePx(x.px.map(p=>f([...p])))[k]-x.r.reduce((t,y)=>t+y[k],0)/x.r.length),0)};
    for(const[i,k]of[[3,'chroma'],[1,'warm'],[0,'mid']]){const w=[...v];w[i]=0;if(v[i]&&gap(v,k)>.95*gap(w,k))v[i]=0}  // keeps only what brings these clips closer
    cams[d.name]={v,k:(old[d.name]||{}).k??100,n:use.length,days:new Set(use.map(x=>x.c.day)).size,ref}}
  }catch(e){GR.busy='';renderGrade();return toast('⚠ Could not compare the clips: '+esc(e.message||e))}
  GR.busy='';GR.note=notes.join(' · ');
  if(!Object.keys(cams).length){renderGrade();return toast(`No camera has enough clips filmed within 45 minutes of a ${esc(ref)} clip`)}
  await setGrade({gr_cams:cams,gr_on:true});toast('🎞️ Cameras matched to the '+esc(ref)+CTRLZ)}
// ----- changing it
async function setGrade(f,undoable=true){  // the film's grading settings
  const was=GR.was||{},old=Object.fromEntries(Object.keys(f).map(k=>[k,k in was?was[k]:L.project[k]]));GR.was=null;
  const r=await api('/api/settings',f);if(r.error){Object.assign(L.project,old);renderGrade();return toast(esc(r.error))}
  Object.assign(L.project,f);Object.assign(S.project.settings,f);if(undoable)UNDO.push({label:'grading',undo:()=>setGrade(old,false)});
  if(!$('gradedlg').hidden)renderGrade();if(!$('player').hidden&&MK[PL.mark])renderTrUI()}
function liveGrade(f){GR.was={...Object.fromEntries(Object.keys(f).map(k=>[k,L.project[k]])),...GR.was};Object.assign(L.project,f);drawLooks()}
async function setGr(id,v){GR.live=null;if(MK[id])return updateMark(id,{gr:v&&v.some(Boolean)?v:null})}
const grSel=()=>!$('player').hidden?(MK[PL.mark]&&trimming()?[MK[PL.mark]]:[]):many().length?many().map(x=>MK[x]).filter(Boolean):MK[selRow]?[MK[selRow]]:[];  // what Auto, copy, paste act on
const nSel=n=>`${n} selection${n==1?'':'s'}`,grTxt=v=>v?GR_NAMES.map((n,i)=>v[i]?`${n} ${v[i]>0?'+':''}${v[i]}`:'').filter(Boolean).join(' · ')||'as recorded':'as recorded';
async function grApply(f,msg){  // f(selection) = its new values (undefined: leave it)
  const l=grSel();if(!l.length)return toast('Select a selection first');if(GR.busy)return;
  const up=[];let miss=0;GR.busy='auto';
  try{for(const[i,m]of l.entries()){if(l.length>10&&i%10==0)toast(`${msg}… ${i}/${l.length}`);const v=await f(m);if(v===undefined)miss++;else up.push([m.id,{gr:v&&v.some(Boolean)?v:null}])}}
  catch(e){GR.busy='';return toast('⚠ '+esc(e.message||e))}
  GR.busy='';if(!up.length)return toast('No preview of this clip yet: it is being made');
  const here=up.filter(([id])=>MK[id]);if(!here.length||!await updateMarks(here))return;if(!$('player').hidden)renderTrUI();
  toast(`🎚️ ${msg}: ${here.length==1?grTxt(here[0][1].gr):nSel(here.length)}${miss?` <span class="dim">(${miss} without a preview yet)</span>`:''}${CTRLZ}`)}
const grAuto=()=>grApply(async m=>await autoFor(m)??undefined,'Auto'),grReset=()=>grApply(()=>null,'Colours reset');
function grCopy(){const l=grSel(),m=l.find(x=>x.id==selRow)||l[0];if(!m)return toast('Select a selection first');GR.clip=m.gr?[...m.gr]:[0,0,0,0];
  toast(`🎚️ Colours copied: ${grTxt(m.gr)} · <kbd>Ctrl</kbd>+<kbd>V</kbd> pastes them on one or several selections`);if(!$('player').hidden)renderTrUI()}
const grPaste=()=>GR.clip?grApply(()=>GR.clip,'Colours pasted'):toast('Copy the colours of a selection first (<kbd>Ctrl</kbd>+<kbd>C</kbd>)');
function rawView(on){if(GR.raw===on)return;GR.raw=on;if(PL.strip)return;$('pmsg').hidden=!on;if(on)$('pmsg').textContent='Before: as recorded'}
function renderGr(m){  // the sliders under the player
  const e=$('pgrade'),a=document.activeElement,v=m.gr||[0,0,0,0],P=L.project;
  if(!e.firstChild)e.innerHTML='<span class="sep"></span><label title="Stabilization of this selection: steadier the further right, with a little more zoom to hide the edges (double-click the name: off)" ondblclick="stabSlide(0,true)">🎯 Stabilize <input type="range" min="0" max="100" step="5" style="width:92px;vertical-align:middle" id="pstab" oninput="stabSlide(+this.value)" onchange="this.blur();stabSlide(+this.value,true)"> <span class="dim" id="pstabl" style="display:inline-block;width:24px"></span></label><span class="dim" id="pstabn"></span><span class="sep"></span>'+GR_NAMES.map((n,i)=>`<label title="${n} of this selection (double-click the name: back to 0)" ondblclick="grSlide(${i},0,true)">${n} <input type="range" min="-100" max="100" step="1" style="width:92px;vertical-align:middle" id="pgr_${i}" oninput="grSlide(${i},+this.value)" onchange="this.blur();grSlide(${i},+this.value,true)"> <span class="dim" id="pgrl_${i}" style="display:inline-block;width:28px"></span></label>`).join('')
    +`<button onclick="grAuto()" title="A starting point worked out from the pictures of this selection (Q)">Auto <kbd>Q</kbd></button><button onclick="grReset()" title="Back to the colours as recorded (the camera match and the film look stay)">Reset</button>
    <button onclick="grCopy()" title="Copy these four values (Ctrl+C)">Copy</button><button id="pgrpaste" onclick="grPaste()" title="Paste the copied values (Ctrl+V)">Paste</button>
    <button onmousedown="rawView(true)" onmouseup="rawView(false)" onmouseleave="rawView(false)" title="Hold: the picture without any grading (hold C)">Before <kbd>C</kbd></button>
    <button id="pgrlook" onclick="openGrade()" title="The film's look and the camera match"></button><span class="dim" id="pgrn"></span>`;
  if(a!==$('pstab'))$('pstab').value=stabK(m);stabNote();
  GR_NAMES.forEach((n,i)=>{if(a!==$('pgr_'+i))$('pgr_'+i).value=v[i];$('pgrl_'+i).textContent=(v[i]>0?'+':'')+v[i]});$('pgrpaste').disabled=!GR.clip;
  $('pgrlook').textContent=`🎞️ ${P.gr_look&&P.gr_look!='none'?`${GR_LOOKS[P.gr_look][0]} ${P.gr_str}%`:'Film look…'}`;
  const d=camOf(CL[m.clip]);$('pgrn').textContent=[matchOf(d)?`matched to ${P.gr_cams[d].ref}`:'',CL[m.clip].hdr?'HDR clip: its preview is being made again in normal colours':'',PL.strip?'shows once the proxy is ready':''].filter(Boolean).join(' · ')}
function grSlide(i,x,done){const m=MK[PL.mark];if(!m)return;const v=[...(GR.live&&GR.live.id==m.id?GR.live.v:m.gr||[0,0,0,0])];v[i]=x;$('pgrl_'+i).textContent=(x>0?'+':'')+x;
  if(done)setGr(m.id,v);else GR.live={id:m.id,v}}
// ----- 🎞️ the dialog: film look and camera match
function openGrade(){$('gradedlg').hidden=false;GR.frame=null;renderGrade();gradeFrame()}
function closeGrade(){$('gradedlg').hidden=true}
async function gradeFrame(){  // a picture to try the looks on: the selection you are at, or the first one
  const on=!$('player').hidden,m=MK[on?PL.mark:selRow]||filmList().find(x=>MK[x.id]&&CL[x.clip].strip);if(!m)return;const c=CL[m.clip],s=c.strip;if(!s)return;
  try{const im=await stripImg(c),w=im.naturalWidth/s.cols,h=im.naturalHeight/s.rows,t=on&&PL.id==c.id&&!PL.card?cur():(m.in+m.out)/2,i=Math.max(0,Math.min(s.n-1,Math.floor(t/s.interval)));
    const cv=document.createElement('canvas');cv.width=Math.round(w);cv.height=Math.round(h);const x=cv.getContext('2d');x.drawImage(im,(i%s.cols)*w,Math.floor(i/s.cols)*h,w,h,0,0,cv.width,cv.height);
    GR.frame={m,d:x.getImageData(0,0,cv.width,cv.height)};drawLooks()}catch(e){}}
function drawLooks(){const F=GR.frame;if(!F)return;const P=L.project,g0=gradeOf(F.m)||{m:null,a:null};
  document.querySelectorAll('canvas[data-look]').forEach(cv=>{const l=cv.dataset.look,f=gradeFn({m:g0.m,a:g0.a,l,k:l=='none'?0:P.gr_str}),o=new ImageData(F.d.width,F.d.height),d=F.d.data,p=[0,0,0];
    for(let i=0;i<d.length;i+=4){p[0]=d[i]/255;p[1]=d[i+1]/255;p[2]=d[i+2]/255;f(p);o.data[i]=p[0]*255+.5;o.data[i+1]=p[1]*255+.5;o.data[i+2]=p[2]*255+.5;o.data[i+3]=255}
    cv.width=F.d.width;cv.height=F.d.height;cv.getContext('2d').putImageData(o,0,0)})}
function renderGrade(){
  const P=L.project,ref=GR_REF(),cams=P.gr_cams||{},hdr=L.clips.filter(c=>c.hdrs).length,l=grCams().filter(d=>cams[d.name]);
  $('gradebox').innerHTML=`<div style="display:flex;align-items:center"><h2 style="flex:1;margin:4px 0 10px">🎞️ Film look and camera match</h2><button onclick="closeGrade()">Close <kbd>Esc</kbd></button></div>
  <b>Film look</b> <span class="dim">· one for the whole film; cards and text keep their own colours</span>
  <div style="display:flex;gap:10px;flex-wrap:wrap;margin:8px 0">${Object.entries(GR_LOOKS).map(([k,[n,t]])=>`<div class="lookc ${(P.gr_look||'none')==k?'on':''}" onclick="setGrade({gr_look:'${k}'})"><canvas data-look="${k}" width="192" height="108"></canvas><b>${esc(n)}</b><div class="dim">${t}</div></div>`).join('')}</div>
  <label>Strength <input type="range" min="0" max="100" step="5" value="${P.gr_str}" style="width:220px;vertical-align:middle" oninput="this.nextElementSibling.textContent=this.value+'%';liveGrade({gr_str:+this.value})" onchange="this.blur();setGrade({gr_str:+this.value})"> <span class="dim">${P.gr_str}%</span></label>
  <p style="margin:18px 0 6px"><b>Camera match</b> <span class="dim">· brings the other cameras closer to the ${esc(ref)}, in brightness, warmth and saturation</span></p>
  ${l.length?`<label><input type="checkbox" ${P.gr_on?'checked':''} onchange="setGrade({gr_on:this.checked})"> match the cameras</label>
  <table style="margin:6px 0">${l.map(d=>{const c=cams[d.name];return `<tr><td><span class="badge" style="background:${col(d.dev)}">${esc(d.name)}</span></td><td style="padding:3px 12px">${c.v.some(Boolean)?grTxt(c.v):'close enough already'}</td>
    <td><input type="range" min="0" max="100" step="5" value="${c.k}" title="How much of it" ${P.gr_on?'':'disabled'} style="width:120px;vertical-align:middle" oninput="this.nextElementSibling.textContent=this.value+'%';liveCam(${q(d.name)},+this.value)" onchange="this.blur();liveCam(${q(d.name)},+this.value);setGrade({gr_cams:L.project.gr_cams})"> <span class="dim">${c.k}%</span></td><td class="dim" style="padding-left:12px">from ${c.n} clips on ${c.days} day${c.days==1?'':'s'}</td></tr>`}).join('')}</table>`:''}
  <p><button onclick="workMatch()" ${GR.busy||hdr?'disabled':''}>${l.length?'Work it out again':'Work it out from my clips'}</button> <span class="dim">${GR.busy?esc(GR.busy):hdr?`first the previews of ${hdr} HDR clip${hdr==1?'':'s'} are made again in normal colours (see the progress at the top)`:GR.note?esc(GR.note):`compares clips filmed within 45 minutes of a ${esc(ref)} clip`}</span></p>
  <p class="dim">Each selection has its own sliders while you trim it: brightness, warmth, contrast, saturation, <kbd>Q</kbd> Auto. A change here renders every clip again at the next export.</p>`;
  drawLooks()}
function liveCam(dev,k){const c=L.project.gr_cams;liveGrade({gr_cams:{...c,[dev]:{...c[dev],k}}})}

// ---------- sound: camera sound per selection, music, ducking (the same rules as the export: sound_mix, music_plan) ----------
const SND_NAMES={feature:'Feature',bg:'Background',mute:'Mute'},SND_ICON={feature:'🔊',bg:'🔉',mute:'🔇'};
const sndOf=m=>m.snd||(isTop(m)?'mute':L.project.snd_def||'bg');  // clips on top are silent unless you choose a level
function camGain(m){const P=L.project,l=sndOf(m);return (m.vol??1)*(l=='feature'?1:l=='mute'?0:(P.snd_bg??0.35))}
async function setSnd(id,f){const m=MK[id];if(!m)return;await updateMark(id,f);if(!$('player').hidden)renderTrUI();if(PL.mode=='film')musPrep()}
function cycleSnd(id){  // F: Feature → Background → Mute → Feature
  const m=MK[id];if(!m)return toast(CD[id]?'Cards have no camera sound':'Select a selection first');
  const nx={feature:'bg',bg:'mute',mute:'feature'}[sndOf(m)];
  setSnd(id,{snd:nx}).then(()=>toast(`${SND_ICON[nx]} Camera sound: <b>${SND_NAMES[nx]}</b>${nx=='feature'?' (the music goes down under it)':''} · <kbd>F</kbd> again to change · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`))}
const MUS={files:null,peaks:{},loading:null};
function loadMusic(force){if(MUS.files&&!force)return Promise.resolve(MUS.files);
  return MUS.loading||(MUS.loading=getJSON('/api/music').then(r=>{MUS.files=r.files||[];MUS.dir=r.dir;MUS.loading=null;return MUS.files}))}
const musFile=f=>(MUS.files||[]).find(y=>y.name==f);
function musAnchor(list,mu){  // index of the piece a song starts at (its piece hidden by the rating filter: the next one shown)
  let i=list.findIndex(x=>x.id===mu.at);if(i>=0)return i;
  const all=allOrder().map(x=>x.id),k=all.indexOf(mu.at);if(k<0)return 0;
  const shown=new Map(list.map((x,j)=>[x.id,j]));for(let j=k;j<all.length;j++)if(shown.has(all[j]))return shown.get(all[j]);
  return list.length-1}
function musicPlan(list,T){  // where each song plays in this film, with its fades: [{mu, T, L, skip, vol, fi, fo}]
  const P=L.project,xf=P.mus_fade??1.5,total=T.total,out=[];
  for(const mu of (L.music||[])){const f=musFile(mu.file);if(!f||!f.dur||!list.length)continue;
    let t=T.start[musAnchor(list,mu)]+(mu.shift||0),skip=mu.skip||0;if(t<0){skip-=t;t=0}
    const avail=f.dur-skip;if(avail<=0.1||t>=total-0.05)continue;
    out.push({mu,T:t,L:mu.len>0?Math.min(avail,mu.len):avail,trim:mu.len>0&&mu.len<avail,skip,vol:mu.vol??1})}
  out.sort((a,b)=>a.T-b.T);
  out.forEach((p,k)=>{const n=out[k+1];let end=p.T+p.L;p.fo=p.trim?Math.min(xf,p.L/2):0.05;
    if(n&&n.T<end){end=Math.min(end,n.T+xf);p.fo=Math.max(0.05,end-n.T)}
    if(end>total){end=total;p.fo=Math.max(0.05,Math.min(P.fade_out||0.05,end-p.T))}
    p.L=end-p.T;const pr=out[k-1];
    p.fi=pr&&pr.T+pr.L>p.T?Math.max(0.05,pr.T+pr.L-p.T):p.skip>0?Math.min(xf,p.L/2):0.05;
    if(p.T<0.05)p.fi=Math.max(p.fi,P.fade_in||0)});
  return out.filter(p=>p.L>=0.1)}
function duckZones(list,T,tops=[]){const z=[];list.forEach((x,i)=>{if(!isCard(x)&&sndOf(x)=='feature'&&camGain(x)>0)z.push([T.start[i],T.start[i]+itemLen(x)])});
  for(const {x,S} of [...T.tails.values()].flat())if(!isCard(x)&&sndOf(x)=='feature'&&camGain(x)>0)z.push([S,S+itemLen(x)]);
  for(const p of tops)if(p.L>=0.1&&sndOf(p.m)=='feature'&&camGain(p.m)>0)z.push([p.S,p.S+p.on]);return z}
function musGainAt(t,zones){  // the music bus: its volume, down under Feature selections
  const P=L.project,R=P.mus_ramp??0.6;let s=0;
  for(const [a,e] of zones){s+=Math.max(0,Math.min(1,(t-(a-R))/R,((e+R)-t)/R));if(s>=1)break}
  return (P.mus_vol??0.8)*(1-(1-(P.mus_duck??0.25))*Math.min(1,s))}
const fadeAt=(p,t)=>{const u=t-p.T;return Math.max(0,Math.min(1,u/p.fi,(p.L-u)/p.fo))};
const MA=new Map();  // song id -> its <audio> in the film preview
function musStop(){for(const a of MA.values())if(!a.paused)a.pause()}
function musPrep(){  // the film preview's music: where each song plays in the list being played
  const list=(PL.seq||[]).map(id=>MK[id]||CD[id]).filter(Boolean),T=filmTimes(list);  // (without the tails: T has them)
  if(PL.tail)PL.tail=piece(PL.tail.id)||PL.tail;
  PL.mstart=Object.fromEntries([...list.map((x,i)=>[x.id,T.start[i]]),...[...T.tails.values()].flat().map(t=>[t.x.id,t.S])]);
  PL.tops=topPlan(list,T).filter(p=>p.on>=(p.tail?0.02:0.1)).map(p=>({...p,L:p.on}));PL.zones=duckZones(list,T,PL.tops);
  PL.mplan=(L.music||[]).length?musicPlan(list,T):[];
  if((L.music||[]).length&&!MUS.files)loadMusic().then(()=>{if(PL.mode=='film')musPrep()})}
function musTick(){  // keeps the songs in step with the film preview
  if(PL.mode!='film'||!PL.mplan||!PL.mplan.length)return musStop();
  const x=filmPiece();if(!x||!PL.eye||PL.mstart[x.id]==null||offPiece(x))return musStop();
  const v=V(),playing=PL.card?PL.cplay:!v.paused,loading=!PL.card&&(v.seeking||v.readyState<3||performance.now()-(PL.switchAt||0)<400);
  if(!playing&&!(loading&&performance.now()-(PL.switchAt||0)<1500))return musStop();
  if(loading)return;  // the next piece is starting: the music runs on meanwhile
  const ft=PL.mstart[x.id]+Math.max(0,PL.card?PL.cel:(cur()-x.in)/spdOf(x)),act=new Set();
  for(const p of PL.mplan){if(ft<p.T||ft>=p.T+p.L)continue;act.add(p.mu.id);
    let a=MA.get(p.mu.id);
    if(!a||a.dataset.f!==p.mu.file){if(a)a.pause();a=new Audio('/music/'+encodeURIComponent(p.mu.file));a.dataset.f=p.mu.file;a.preload='auto';MA.set(p.mu.id,a)}
    const want=p.skip+(ft-p.T);if(a.playbackRate!==PL.rate)a.playbackRate=PL.rate;
    if(Math.abs(a.currentTime-want)>0.35&&!a.seeking)a.currentTime=want;
    a.volume=Math.max(0,Math.min(1,p.vol*fadeAt(p,ft)*musGainAt(ft,PL.zones)));
    if(a.paused)a.play().catch(()=>{})}
  for(const [id,a] of MA)if(!act.has(id)&&!a.paused)a.pause()}

// ---------- GPS track and map cards ----------
// GPS: the imported track as typed arrays: t (UTC s), x / y (Web Mercator, 0..1), D (distance along it,
// in map units, so the travel animation moves at an even pace on screen); i0..i1 = the trip's part of it.
let GPS=null,CD={};
const TILES=new Map(),TILE_BUSY={n:0};let TILE_GEN=0;  // TILE_GEN: bumped when a map image arrives (the GPS tab redraws)
const merc=(lat,lon)=>{const s=Math.sin(Math.max(-85,Math.min(85,lat))*Math.PI/180);return[(lon+180)/360,0.5-Math.log((1+s)/(1-s))/(4*Math.PI)]};
const unmerc=(x,y)=>[Math.atan(Math.sinh(Math.PI*(1-2*y)))*180/Math.PI,x*360-180];
const lb=(a,v)=>{let i=0,j=a.length;while(i<j){const m=(i+j)>>1;if(a[m]<v)i=m+1;else j=m}return i};  // first index with a[i] >= v
const fmtLocal=t=>t==null?'?':new Date((t+L.project.tz*3600)*1000).toISOString().slice(0,16).replace('T',' ');
const fmtLL=p=>{const [la,lo]=unmerc(p.x,p.y);return `${Math.abs(la).toFixed(3)}° ${la<0?'S':'N'} ${Math.abs(lo).toFixed(3)}° ${lo<0?'W':'E'}`};
const cardDur=cd=>cd.dur||L.project.map_dur||4;
const mapOpts=cd=>{const P=L.project,o={anim:cd.anim||P.map_anim||'travel',zoom:cd.zoom||P.map_zoom||'zoomin'};
  if(o.zoom=='view'||o.zoom=='frame'){const v=cd.zoom&&cd.view||P.map_view||cd.view;if(v)o.view=v;else o.zoom=o.zoom=='view'?'zoomin':'trip'}return o};  // view: where the zoom starts, or the picture all along (frame)
// GPSF: the whole imported GPX (all years); GPS: the trip track built from it (your dates, minus the days left out).
let GPSF=null;const DAY_START=4;  // a day starts at 04:00, as DAY_STARTS_AT on the server
const dayStr=dn=>new Date(dn*86400000).toISOString().slice(0,10),dnOf=s=>Math.round(Date.parse(s+'T00:00:00Z')/86400000);
async function loadGPS(){
  if(!L.gps){GPS=GPSF=null;return}
  if(GPSF&&GPSF.key===L.gps.imported){gpsRange();return}
  const r=await getJSON('/api/gps');if(!r||!r.points)return;
  const n=r.points.length,F={key:L.gps.imported,n,t:new Float64Array(n),x:new Float64Array(n),y:new Float64Array(n),D:new Float64Array(n),
    lat:new Float32Array(n),lon:new Float32Array(n),dn:new Int32Array(n)};
  r.points.forEach((p,i)=>{F.t[i]=p[0];F.lat[i]=p[1];F.lon[i]=p[2];const m=merc(p[1],p[2]);F.x[i]=m[0];F.y[i]=m[1];if(i)F.D[i]=F.D[i-1]+Math.hypot(F.x[i]-F.x[i-1],F.y[i]-F.y[i-1])});
  GPSF=F;gpsRange()}
function gpsDays(){  // per tracked day (local, starting at 04:00 like clip days): distance and times
  const F=GPSF,tz=L.project.tz,days=new Map(),R=Math.PI/180;
  for(let i=0;i<F.n;i++){const dn=F.dn[i]=Math.floor((F.t[i]+tz*3600-DAY_START*3600)/86400);
    let d=days.get(dn);if(!d)days.set(dn,d={dn,km:0,t0:F.t[i],t1:F.t[i],a:i,b:i});
    if(i>d.a&&F.t[i]-F.t[i-1]<6*3600){const la=F.lat[i-1]*R,lb2=F.lat[i]*R;
      d.km+=12742*Math.asin(Math.min(1,Math.sqrt(Math.sin((lb2-la)/2)**2+Math.cos(la)*Math.cos(lb2)*Math.sin((F.lon[i]-F.lon[i-1])*R/2)**2)))}
    d.t1=F.t[i];d.b=i}
  F.days=[...days.values()].sort((a,b)=>a.dn-b.dn);F.tz=tz}
function gpsRange(){  // build the trip track: your days (or automatic: the clips' span, stretched to the whole voyage) minus the days left out
  const F=GPSF,P=L.project;if(!F||!F.n){GPS=null;return}
  if(!F.days||F.tz!==P.tz)gpsDays();
  const GAP=14*86400;
  let a=Infinity,b=-Infinity;const sure=L.clips.filter(c=>!c.junk&&!c.flags.length);  // a clip with a wrong date must not add another trip
  for(const c of sure.length?sure:L.clips){if(c.t<a)a=c.t;if(c.t+c.dur>b)b=c.t+c.dur}
  if(!isFinite(a)){a=F.t[0];b=F.t[F.n-1]}
  let i0,i1;  // automatic first, then your dates replace either end
  i0=Math.min(lb(F.t,a),F.n-1);while(i0>0&&F.t[i0]-F.t[i0-1]<GAP)i0--;
  i1=Math.max(lb(F.t,b)-1,0);while(i1<F.n-1&&F.t[i1+1]-F.t[i1]<GAP)i1++;
  const autoFrom=F.dn[i0],autoTo=F.dn[i1],from=P.map_from?dnOf(P.map_from):autoFrom,to=P.map_to?dnOf(P.map_to):autoTo;
  const off=new Set((P.map_off||[]).map(dnOf)),idx=[];
  for(let i=0;i<F.n;i++){const d=F.dn[i];if(d>=from&&d<=to&&!off.has(d))idx.push(i)}
  const n=idx.length,G={key:F.key,n,from,to,autoFrom,autoTo,off,t:new Float64Array(n),x:new Float64Array(n),y:new Float64Array(n),D:new Float64Array(n),brk:new Uint8Array(n),i0:0,i1:Math.max(0,n-1)};
  let x0=1,y0=1,x1=0,y1=0;
  idx.forEach((j,k)=>{G.t[k]=F.t[j];const x=G.x[k]=F.x[j],y=G.y[k]=F.y[j];
    if(k){G.D[k]=G.D[k-1]+Math.hypot(x-G.x[k-1],y-G.y[k-1]);G.brk[k]=j-idx[k-1]>1?1:0}
    if(x<x0)x0=x;if(x>x1)x1=x;if(y<y0)y0=y;if(y>y1)y1=y});
  G.bb=[x0,y0,x1,y1];GPS=G;
  const e=$('gpsrange');if(e&&n&&!P.map_from&&!P.map_to)e.textContent=`(empty = worked out from your clips: now ${dayStr(from)} → ${dayStr(to)})`}
function posAt(t,G=GPS){  // where the track puts you at time t; off > 0: no track near that moment (s to the nearest point)
  const i=lb(G.t,t);
  if(i<=0)return{x:G.x[0],y:G.y[0],d:G.D[0],i:0,off:G.t[0]-t>3600?G.t[0]-t:0};
  if(i>=G.n){const k=G.n-1;return{x:G.x[k],y:G.y[k],d:G.D[k],i:k,off:t-G.t[k]>3600?t-G.t[k]:0}}
  const a=i-1,gap=G.t[i]-G.t[a],f=(t-G.t[a])/(gap||1);
  // a long gap is only "no track" if the boat moved during it; moored (same place before and after), the position is known
  const moved=gap>6*3600&&Math.hypot(G.x[i]-G.x[a],G.y[i]-G.y[a])*40075*Math.cos(unmerc(0,G.y[a])[0]*Math.PI/180)>3;
  return{x:G.x[a]+(G.x[i]-G.x[a])*f,y:G.y[a]+(G.y[i]-G.y[a])*f,d:G.D[a]+(G.D[i]-G.D[a])*f,i:a,off:moved?Math.min(t-G.t[a],G.t[i]-t):0}}
function posAtDist(d){
  const G=GPS,i=lb(G.D,d);if(i<=0)return{x:G.x[0],y:G.y[0],d,i:0};if(i>=G.n){const k=G.n-1;return{x:G.x[k],y:G.y[k],d,i:k}}
  const a=i-1,f=(d-G.D[a])/((G.D[i]-G.D[a])||1);return{x:G.x[a]+(G.x[i]-G.x[a])*f,y:G.y[a]+(G.y[i]-G.y[a])*f,d,i:a}}
function cardTimes_(list,minR=minRating){  // the moment of each map card: its own time, or the end of the selection before it ('clips': the start of the one after it)
  const T={},N=cardEnds(list,minR);let last=null,next=null;
  for(const x of list){if(x.kind=='map'){if(!x.auto)T[x.id]=x.t;else if(x.t1!=null)T[x.id]=x.t1;else if(N[x.id]){const {a,b}=N[x.id];T[x.id]=b?b.t:a?a.t:x.t}else if(last!=null)T[x.id]=last}else if(!isCard(x))last=CL[x.clip].t+x.out}
  for(let i=list.length-1;i>=0;i--){const x=list[i];if(x.kind=='map'){if(T[x.id]==null)T[x.id]=next??x.t}else if(!isCard(x))next=CL[x.clip].t+x.in}
  return T}
function cardEnds_(list,minR){  // cards that show the way from the clip before (its end) to the clip after (its start): {a, b} = {clip, t} or null
  const N={},on=x=>!isCard(x)&&(x.rating||0)>=minR;let a=null,b=null;
  for(const x of list){if(on(x))a={clip:x.clip,t:CL[x.clip].t+x.out};else if(x.kind=='map'&&['clips','last'].includes(mapOpts(x).anim))N[x.id]={a,b:null}}
  for(let i=list.length-1;i>=0;i--){const x=list[i];if(on(x))b={clip:x.clip,t:CL[x.clip].t+x.in};else if(N[x.id])N[x.id].b=b}
  return N}
function endPos(e){  // where a clip was at that moment: the track; without one near, the position the camera saved in the clip
  const p=posAt(e.t),g=CL[e.clip].gps;if(!(p.off>0)||!g)return p;
  const [x,y]=merc(g[0],g[1]);return{x,y,d:p.d,i:p.i,off:0,manual:true,own:true}}
const hasStart=cd=>cd.t0!=null||cd.lat0!=null,hasEnd=cd=>cd.t1!=null||cd.lat!=null;  // picked on the map: t0 / t1 = a moment of the track, lat / lon = a place away from it
function cardPos(cd,T){  // where a map card puts you: the place you picked, else the GPS track at its moment
  if(!GPS||!GPS.n)return null;if(cd&&cd.t1!=null)return{...posAt(cd.t1),tag:cd.t1};const p=posAt(T);
  if(cd&&cd.lat!=null){const [x,y]=merc(cd.lat,cd.lon);return{x,y,d:p.d,i:p.i,off:0,manual:true}}
  return p}
function cardInfo(id,minR=minRating,list=cardList()){  // go: it shows a way, from PP to P; a start you picked replaces PP
  const I=cardMove(id,minR,list),cd=CD[id];I.go=!!I.way;if(cd.t1!=null)I.E=cd.t1;
  if(cd.t0!=null&&mapOpts(cd).anim!='static'&&GPS&&GPS.n){I.PP={...posAt(cd.t0),tag:cd.t0};I.prevT=cd.t0;I.go=true}
  else if(cd.lat0!=null&&mapOpts(cd).anim!='static'&&GPS&&GPS.n){const [x,y]=merc(cd.lat0,cd.lon0),p=posAt(I.prevT);I.PP={x,y,d:p.d,i:p.i,off:0,manual:true};I.go=true}
  return I}
function lastEnd(id,minR=minRating,list=cardList()){  // where and when the map card before this one ended: {t, p}; null: there is none
  let c=null;for(const x of list){if(x.id===id)break;if(x.kind=='map')c=CD[x.id]}
  if(!c||!GPS||!GPS.n)return null;const N=cardEnds(list,minR)[c.id],b=N&&(N.b||N.a),t=b?b.t:cardTimes(list,minR)[c.id];
  return{t:c.t1??t,p:b&&!hasEnd(c)?endPos(b):cardPos(c,t)}}
function cardMove(id,minR,list){  // T: the card's moment; P: its position; prevT / PP: the previous map card's (start of the travel)
  const T=cardTimes(list,minR),N=cardEnds(list,minR)[id];let prev=null,pid=null;
  if(N){  // from the clip before to the clip after; a position you picked replaces the end. E: the moment of the end
    const a=N.a||N.b,b=N.b||N.a,G=GPS&&GPS.n;if(!a)return{T:T[id],prevT:T[id],P:cardPos(CD[id],T[id]),PP:cardPos(CD[id],T[id])};
    const P=!G?null:hasEnd(CD[id])?cardPos(CD[id],b.t):endPos(b);
    const l=mapOpts(CD[id]).anim=='last'&&lastEnd(id,minR,list);if(l)return{T:T[id],E:b.t,prevT:l.t,P,PP:l.p,way:true,last:true};
    return{T:T[id],E:b.t,prevT:a.t,P,PP:!G?null:N.a?endPos(a):P,way:true}}
  for(const x of list){if(x.id===id)break;if(x.kind=='map'){prev=T[x.id];pid=x.id}}
  const prevT=prev??(GPS&&GPS.n?GPS.t[GPS.i0]:T[id]);
  return{T:T[id],prevT,P:cardPos(CD[id],T[id]),PP:cardPos(pid?CD[pid]:null,prevT)}}
function mapTile(layer,z,x,y,load){  // a map image (ImageBitmap) or null; starts loading it when asked
  const k=`${layer}/${z}/${x}/${y}`,e=TILES.get(k);
  if(e&&e.bm)return e.bm;
  if(load&&!(e&&e.none))TILE_MISS=true;  // this frame is missing a map image (the export waits for it)
  if(!load||(e&&(e.none||e.busy||Date.now()<e.retry))||TILE_BUSY.n>=6)return null;
  TILE_BUSY.n++;TILES.set(k,{busy:true});
  fetch('/tile/'+k+'.png').then(async r=>{
      if(r.status==200){TILES.set(k,{bm:await createImageBitmap(await r.blob())});TILE_GEN++}else if(r.status==404)TILES.set(k,{none:true});else TILES.set(k,{retry:Date.now()+15000})})
    .catch(()=>TILES.set(k,{retry:Date.now()+15000})).finally(()=>{TILE_BUSY.n--;
      if(TILES.size>900)for(const [kk,v] of TILES){if(TILES.size<=700)break;if(v.bm){v.bm.close();TILES.delete(kk)}}});
  return null}
function drawTiles(ctx,v,W,H){  // the map (OpenStreetMap) and the sea marks (OpenSeaMap) for view v = {cx, cy, z}
  const tz=Math.max(0,Math.min(17,Math.round(v.z))),n=2**tz,ts=256*2**(v.z-tz);
  const ox=v.cx*n*ts-W/2,oy=v.cy*n*ts-H/2;
  const x0=Math.floor(ox/ts),x1=Math.floor((ox+W)/ts),y0=Math.max(0,Math.floor(oy/ts)),y1=Math.min(n-1,Math.floor((oy+H)/ts));
  for(const layer of tz>=7?['osm','sea']:['osm'])
    for(let ty=y0;ty<=y1;ty++)for(let tx=x0;tx<=x1;tx++){
      const X=((tx%n)+n)%n,dx=Math.floor(tx*ts-ox),dy=Math.floor(ty*ts-oy),sz=Math.ceil(ts)+1,bm=mapTile(layer,tz,X,ty,true);
      if(bm){ctx.drawImage(bm,dx,dy,sz,sz);continue}
      if(layer=='sea')continue;
      for(let k=1;k<=6&&tz-k>=0;k++){const pb=mapTile(layer,tz-k,X>>k,ty>>k,false);  // meanwhile: a blurry piece of a coarser one
        if(pb){const s=256/2**k;ctx.drawImage(pb,(X%2**k)*s,(ty%2**k)*s,s,s,dx,dy,sz,sz);break}}}}
function fitView(x0,y0,x1,y1,W,H,pad,zmax){
  const dx=Math.max(x1-x0,1e-9),dy=Math.max(y1-y0,1e-9),z=Math.log2(Math.min(W*(1-2*pad)/(dx*256),H*(1-2*pad)/(dy*256)));
  return{cx:(x0+x1)/2,cy:(y0+y1)/2,z:Math.max(1,Math.min(zmax||16,z))}}
function holding(a,b,W,H){  // view a, made wider if it does not hold view b (or b it): then both fit in it
  const box=v=>{const s=256*2**v.z;return[v.cx-W/2/s,v.cy-H/2/s,v.cx+W/2/s,v.cy+H/2/s]},p=box(a),q=box(b),e=1e-9;
  const has=(p,q)=>p[0]<=q[0]+e&&p[1]<=q[1]+e&&p[2]>=q[2]-e&&p[3]>=q[3]-e;if(has(p,q)||has(q,p))return a;
  return fitView(Math.min(p[0],q[0]),Math.min(p[1],q[1]),Math.max(p[2],q[2]),Math.max(p[3],q[3]),W,H,0)}
function zoomBetween(a,b,e){  // from view a to view b; the picture's edges go straight from one to the other, so if a holds b, every view on the way does
  const z=a.z+(b.z-a.z)*e,dz=b.z-a.z,f=Math.abs(dz)<1e-6?e:(1-2**(a.z-z))/(1-2**-dz);
  return{cx:a.cx+(b.cx-a.cx)*f,cy:a.cy+(b.cy-a.cy)*f,z}}
function trackPath(ctx,v,W,H,i0,i1,end){
  const G=GPS,s=256*2**v.z;ctx.beginPath();let lx=0,ly=0;
  for(let i=i0;i<=i1;i++){const x=(G.x[i]-v.cx)*s+W/2,y=(G.y[i]-v.cy)*s+H/2;
    if(i===i0||G.brk[i]){ctx.moveTo(x,y);lx=x;ly=y;continue}  // brk: a left-out day was here
    if(Math.abs(x-lx)+Math.abs(y-ly)<1.5)continue;ctx.lineTo(x,y);lx=x;ly=y}
  if(end)ctx.lineTo((end.x-v.cx)*s+W/2,(end.y-v.cy)*s+H/2)}
function drawTrack(ctx,v,W,H,dot,k,thumb){  // the whole trip faintly, the sailed part brighter, and the dot
  const G=GPS;ctx.lineJoin=ctx.lineCap='round';
  trackPath(ctx,v,W,H,G.i0,G.i1);ctx.strokeStyle=thumb?'rgba(255,255,255,.3)':'rgba(20,40,90,.5)';ctx.lineWidth=2*k;
  ctx.setLineDash(thumb?[]:[7*k,6*k]);ctx.stroke();ctx.setLineDash([]);
  const j=Math.min(G.i1,dot.i);
  if(j>=G.i0){trackPath(ctx,v,W,H,G.i0,j,dot.manual?null:dot);  // a picked position is not joined to the track
    if(!thumb){ctx.strokeStyle='rgba(255,255,255,.85)';ctx.lineWidth=7*k;ctx.stroke()}
    ctx.strokeStyle='#ff5a1f';ctx.lineWidth=3.5*k;ctx.stroke()}
  const s=256*2**v.z,x=(dot.x-v.cx)*s+W/2,y=(dot.y-v.cy)*s+H/2;
  ctx.beginPath();ctx.arc(x,y,9*k,0,2*Math.PI);ctx.fillStyle='#ff5a1f';ctx.fill();ctx.lineWidth=3*k;ctx.strokeStyle='#fff';ctx.stroke()}
function drawMapCard(cv,cd,info,p,opt={}){  // one frame of a map card; p = 0..1 through the card
  const ctx=cv.getContext('2d'),W=cv.width,H=cv.height,G=GPS,thumb=!!opt.thumb,k=thumb?1:W/1280;
  ctx.fillStyle=thumb?'#1b2634':'#aad3df';ctx.fillRect(0,0,W,H);
  if(!cd||!G||!G.n||info.T==null){ctx.fillStyle=thumb?'#98a0ad':'#123';ctx.font=`${(thumb?22:28*k)|0}px system-ui,sans-serif`;ctx.textAlign='center';
    ctx.fillText(G&&G.n?'':'No GPS track: import one in Project & folders',W/2,H/2);ctx.textAlign='left';return}
  const o=mapOpts(cd),cur=info.P||posAt(info.T),prv=info.PP||posAt(info.prevT),manual=!!(cur.manual||prv.manual);
  // travel: along the track between two track positions; in a straight line when either end is a position you picked
  const ease=u=>u<=0?0:u>=1?1:u*u*(3-2*u),gone=manual?Math.hypot(cur.x-prv.x,cur.y-prv.y)>1e-9:info.go?Math.abs(cur.d-prv.d)>1e-9:cur.d-prv.d>1e-9,
    travel=gone&&(info.go||o.anim=='travel'&&info.prevT<info.T);  // (the way between two clips may go back in time)
  const [a0,a1]=['zoomin','region','view'].includes(o.zoom)?[0.45,0.9]:[0.1,0.85],e=ease((p-a0)/(a1-a0));
  const dot=!travel?cur:manual?{x:prv.x+(cur.x-prv.x)*e,y:prv.y+(cur.y-prv.y)*e,i:posAt(info.prevT+((info.E??info.T)-info.prevT)*e).i,manual:true}
    :posAtDist(prv.d+(cur.d-prv.d)*e);
  const trip=fitView(...G.bb,W,H,thumb?0.06:0.08);
  let area;
  if(travel){let x0=Math.min(cur.x,prv.x),x1=Math.max(cur.x,prv.x),y0=Math.min(cur.y,prv.y),y1=Math.max(cur.y,prv.y);
    if(!manual)for(let i=Math.min(prv.i,cur.i);i<=Math.max(prv.i,cur.i);i++){const x=G.x[i],y=G.y[i];if(x<x0)x0=x;if(x>x1)x1=x;if(y<y0)y0=y;if(y>y1)y1=y}
    area=fitView(x0,y0,x1,y1,W,H,0.15,10+Math.log2(W/1280))}
  else area={cx:cur.x,cy:cur.y,z:9+Math.log2(W/1280)};
  area.z=Math.max(area.z,trip.z);
  let from=trip;if(o.zoom=='region')from={...area,z:Math.max(trip.z,area.z-2.5)};  // where the zoom starts
  else if(o.view){const [x,y]=merc(o.view.lat,o.view.lon);from={cx:x,cy:y,z:o.view.z+Math.log2(W/1280)}}
  if(o.zoom!='frame')from=holding(from,area,W,H);if(opt.views)return{from,area};
  const v=thumb||o.zoom=='trip'?trip:o.zoom=='area'?area:o.zoom=='frame'?from:zoomBetween(from,area,ease(p/0.45));
  if(!thumb){drawTiles(ctx,v,W,H)}
  if(travel&&manual){const s=256*2**v.z,X=x=>(x-v.cx)*s+W/2,Y=y=>(y-v.cy)*s+H/2;  // the straight way from the previous card
    ctx.beginPath();ctx.moveTo(X(prv.x),Y(prv.y));ctx.lineTo(X(dot.x),Y(dot.y));ctx.setLineDash([10*k,7*k]);ctx.lineCap='round';
    if(!thumb){ctx.strokeStyle='rgba(255,255,255,.85)';ctx.lineWidth=6*k;ctx.stroke()}ctx.strokeStyle='#ff5a1f';ctx.lineWidth=3*k;ctx.stroke();ctx.setLineDash([])}
  drawTrack(ctx,v,W,H,dot,k,thumb);
  if(thumb)return;
  drawLabel(ctx,W,H,k,longDate(info.T),cd.text);
  ctx.font=`${12*k}px system-ui,sans-serif`;ctx.textAlign='right';ctx.fillStyle='rgba(0,0,0,.6)';
  ctx.fillText('© OpenStreetMap contributors · OpenSeaMap',W-8*k,H-8*k);ctx.textAlign='left'}
const longDate=t=>new Date((t+L.project.tz*3600)*1000).toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'long',year:'numeric',timeZone:'UTC'});
// ---------- one style for every text in the film (🎨 Style) ----------
const STY_KEYS=['st_font','st_size','st_color','st_sub','st_box','st_boxa'];
function STY(){const P=L.project;return{font:!P.st_font||P.st_font=='system'?"system-ui,'Segoe UI',sans-serif":`'${P.st_font}',system-ui,sans-serif`,
  size:P.st_size||1,color:P.st_color||'#ffffff',sub:P.st_sub||'#dfe6f0',box:P.st_box||'#0a1423',boxa:P.st_boxa??0.72}}
const styKey=()=>STY_KEYS.map(k=>L.project[k]);  // goes into export keys: a new style re-renders what shows text
const hexA=(h,a)=>`rgba(${parseInt(h.slice(1,3),16)},${parseInt(h.slice(3,5),16)},${parseInt(h.slice(5,7),16)},${a})`;
const boxH=l2=>{const z=STY().size;return 44*z*1.35+(l2?28*z*1.4:0)+30*z*0.6};  // a text box's height (k units)
function drawBox(ctx,W,H,k,l1,l2,o={}){  // a text box (k = W/1280); pos: bottom (left) / center / top (left); lift: raised by that many k units
  const S=STY(),z=k*S.size,pad=30*z,m=30*k;let f1=44*z,f2=28*z;
  const fit=()=>{ctx.font=`600 ${f1}px ${S.font}`;let w=ctx.measureText(l1).width;if(l2){ctx.font=`${f2}px ${S.font}`;w=Math.max(w,ctx.measureText(l2).width)}return w};
  let w=fit();if(w+pad*1.2>W-2*m){const r=(W-2*m-pad*1.2)/w;f1*=r;f2*=r;w=fit()}  // too long: smaller, never cut off
  const bw=w+pad*1.2,bh=f1*1.35+(l2?f2*1.4:0)+pad*0.6,pos=o.pos||'bottom';
  const bx=pos=='center'?(W-bw)/2:m,by=pos=='center'?(H-bh)/2:pos=='top'?m:H-m-bh-(o.lift||0)*k;
  if(S.boxa>0){ctx.fillStyle=hexA(S.box,S.boxa);ctx.beginPath();ctx.roundRect(bx,by,bw,bh,10*z);ctx.fill()}
  else{ctx.shadowColor='rgba(0,0,0,.8)';ctx.shadowBlur=10*z;ctx.shadowOffsetY=2*z}  // no box: a soft shadow keeps it readable
  ctx.textBaseline='top';ctx.fillStyle=S.color;ctx.font=`600 ${f1}px ${S.font}`;ctx.fillText(l1,bx+pad*0.6,by+pad*0.4);
  if(l2){ctx.font=`${f2}px ${S.font}`;ctx.fillStyle=S.sub;ctx.fillText(l2,bx+pad*0.6,by+pad*0.4+f1*1.35)}
  ctx.shadowColor='transparent';ctx.shadowBlur=0;ctx.shadowOffsetY=0;ctx.textBaseline='alphabetic'}
function drawLabel(ctx,W,H,k,l1,l2){drawBox(ctx,W,H,k,l1,l2)}  // the date box, bottom left (map cards, date captions)
function drawTitleCard(cv,cd,p){  // a title card: black, the title and subtitle in the middle, fading in and out
  const ctx=cv.getContext('2d'),W=cv.width,H=cv.height,k=W/1280,S=STY(),z=k*S.size,D=cardDur(cd),t=p*D,fd=Math.min(0.8,D/4);
  ctx.fillStyle='#000';ctx.fillRect(0,0,W,H);
  const a=Math.max(0,Math.min(1,t/fd,(D-t)/fd)),title=cd.text||'',sub=cd.sub||'';if(a<=0||!(title||sub))return;
  ctx.globalAlpha=a;ctx.textAlign='center';ctx.textBaseline='middle';
  let f1=76*z,f2=36*z;ctx.font=`600 ${f1}px ${S.font}`;const w1=ctx.measureText(title).width;if(w1>W*0.9)f1*=W*0.9/w1;
  ctx.font=`${f2}px ${S.font}`;const w2=ctx.measureText(sub).width;if(w2>W*0.9)f2*=W*0.9/w2;
  const y=H/2-(title&&sub?f2*0.7:0);
  if(title){ctx.fillStyle=S.color;ctx.font=`600 ${f1}px ${S.font}`;ctx.fillText(title,W/2,y)}
  if(sub){ctx.fillStyle=S.sub;ctx.font=`${f2}px ${S.font}`;ctx.fillText(sub,W/2,title?y+f1*0.55+f2*0.8:H/2)}
  ctx.globalAlpha=1;ctx.textAlign='left';ctx.textBaseline='alphabetic'}
// ---------- text over a selection: the date caption and your text ----------
const FADE_OVL=0.3;  // s, as the export (OVERLAY_FADE)
function overlaysOf(m,auto){  // what shows over a selection: [{l1, l2, pos, lift, from, to}] (s from its in point)
  const sp=spdOf(m),len=itemLen(m),o=[],cap=capOn(m,auto);
  if(cap)o.push({l1:capText(m),l2:m.ctext||'',pos:'bottom',lift:0,from:0,to:len});
  const x=m.tx;if(x&&x.text){const a=Math.min((x.from||0)/sp,len),b=x.to&&x.to/sp>a?Math.min(x.to/sp,len):len,pos=x.pos||'bottom';
    o.push({l1:x.text,l2:x.sub||'',pos,lift:pos=='bottom'&&cap?Math.round(boxH(m.ctext)+12):0,from:a,to:b})}
  return o}
function ovAlpha(o,t,len){if(t<o.from||t>o.to)return 0;return Math.max(0,Math.min(o.from>0?(t-o.from)/FADE_OVL:1,o.to<len-0.01?(o.to-t)/FADE_OVL:1))}
// ---------- date captions on selections ----------
function capAuto(){  // ids of the selections that open a new day in the film (caption on by default)
  const s=new Set();let day=null;
  for(const x of filmList()){if(isCard(x))continue;const d=CL[x.clip].day;if(d!==day)s.add(x.id);day=d}
  return s}
const capOn=(m,auto)=>m.caption!=null?m.caption:(auto||capAuto()).has(m.id);
const capText=m=>{const t=CL[m.clip].t+(m.in0??m.in);return `${longDate(t)} · ${fmtLocal(t).slice(11)}`};
function toggleCaption(id){
  const m=MK[id];if(!m)return CD[id]&&toast(CD[id].kind=='map'?'Map cards always show the date':'Title cards show no date');
  const auto=capAuto().has(id),v=!capOn(m);
  updateMark(id,{caption:v===auto?null:v}).then(r=>r&&toast(v?`📅 Date shown on this selection${v===auto?' (automatic: first of the day)':''}`:'Date hidden on this selection'))}
function drawCaption(){  // date caption and text over the video, in the film's 16:9 frame, as they will be in the film
  const cv=$('pcap'),v=V(),m=MK[PL.mark];
  const show=m&&PL.mode!='browse'&&!PL.card&&!PL.strip&&v.videoWidth;
  $('pcapb').classList.toggle('on',!!(m&&capOn(m)));
  if(!show){cv.hidden=true;PL.ovsig='';return}
  drawOv(cv,v,m,(cur()-m.in)/spdOf(m))}
function drawOv(cv,v,m,t){  // the texts of selection m, t s after its start, on canvas cv over video v
  const len=itemLen(m),ov=overlaysOf(m),al=ov.map(o=>ovAlpha(o,t,len));
  const bw=v.clientWidth,bh=v.clientHeight,W=Math.min(bw,bh*16/9),H=W*9/16;
  const sig=JSON.stringify([m.id,ov,al.map(a=>a.toFixed(2)),W,H,styKey()]);if(sig===cv.ovsig&&PL.ovsig!==''&&!cv.hidden)return;cv.ovsig=PL.ovsig=sig;
  cv.hidden=false;cv.style.width=W+'px';cv.style.height=H+'px';cv.style.left=(v.offsetLeft+(bw-W)/2)+'px';cv.style.top=(v.offsetTop+(bh-H)/2)+'px';
  const r=window.devicePixelRatio||1;cv.width=Math.round(W*r);cv.height=Math.round(H*r);
  const ctx=cv.getContext('2d');ctx.clearRect(0,0,cv.width,cv.height);
  ov.forEach((o,i)=>{if(al[i]<=0)return;ctx.globalAlpha=al[i];drawBox(ctx,cv.width,cv.height,cv.width/1280,o.l1,o.l2,o)});ctx.globalAlpha=1}
V().addEventListener('loadedmetadata',()=>{if(!$('player').hidden)drawCaption()});
function sizeMap(c=$('pmap')){
  const pv=$('pview'),W=Math.min(pv.clientWidth,pv.clientHeight*16/9),H=W*9/16,r=window.devicePixelRatio||1;
  c.style.width=W+'px';c.style.height=H+'px';const w=Math.round(W*r),h=Math.round(H*r);if(c.width!==w||c.height!==h){c.width=w;c.height=h}}
function drawCardFrame(){const cd=CD[PL.card];if(cd)drawAnyCard($('pmap'),cd,PL.cinfo,Math.min(1,((PL.mode=='film'&&PL.tail?PL.tail.cut:0)+PL.cel)/cardDur(cd)))}  // (a tail goes on where the card on top was)
function drawAnyCard(cv,cd,info,p){if(cd.kind=='title')drawTitleCard(cv,cd,p);else drawMapCard(cv,cd,info,p)}
function openCard(id,autoplay){  // show map card `id` in the player
  stopShuttle();const v=V();v.onloadedmetadata=null;v.pause();v.hidden=true;$('pstrip').hidden=true;$('pmsg').hidden=true;$('pcap').hidden=true;
  PL.card=id;PL.cel=0;PL.cplay=!!autoplay;PL.cinfo=CD[id].kind=='map'?cardInfo(id):null;PL.last=performance.now();
  document.body.classList.add('cardmode','playing');$('player').hidden=false;$('keys').hidden=true;$('pmap').hidden=false;
  drawPlayer();cancelAnimationFrame(PL.raf);PL.raf=requestAnimationFrame(tick)}
function leaveCard(){if(!PL.card)return;PL.card=null;PL.cplay=false;document.body.classList.remove('cardmode','cardtitle');$('pmap').hidden=true}
function cardReplay(){PL.cel=0;PL.cplay=true;PL.last=performance.now()}
function drawCardPlayer(){
  const cd=CD[PL.card];if(!cd)return;
  document.body.classList.toggle('cardtitle',cd.kind=='title');
  if(cd.kind=='title'){  // a title card
    $('pmode').textContent=`Film ${seqPos()}`;
    $('pdev').innerHTML='<span class="badge" style="background:#c9a0ff">Title</span>';renderHint();
    $('pinfo').innerHTML=cd.text||cd.sub?`<b>${esc(cd.text)}</b>${cd.sub?` · ${esc(cd.sub)}`:''}`:'<span class="dim">Type the title on the right</span>';
    const a=document.activeElement;if(a!==$('ttext'))$('ttext').value=cd.text||'';if(a!==$('tsub'))$('tsub').value=cd.sub||'';if(a!==$('tdur'))$('tdur').value=cardDur(cd);
    sizeMap();drawCardFrame();drawHead();renderTrUI();return}
  PL.cinfo=cardInfo(PL.card);const o=mapOpts(cd),P=L.project;
  $('pmode').innerHTML=isTop(cd)?`${PL.back?`<button onclick="playerBack()" title="Back to the clip below (Esc)">◀ Back to ${esc(nameOf(MK[cd.over.host]))}</button> `:''}⬆ On top`:`Film ${seqPos()}`;
  $('pdev').innerHTML='<span class="badge" style="background:#4fb3ff">Map</span>';renderHint();
  const T=PL.cinfo.T,pos=PL.cinfo.P,ll=p=>`${p.tag!=null||p.manual&&!p.own?'📍 ':''}${fmtLL(p)}${p.tag!=null?` (track, ${fmtLocal(p.tag)})`:p.own?' (saved by the camera)':p.manual?' (set by you, not on the track)':''}`;
  $('pinfo').innerHTML=`<b>${fmtLocal(T)}</b>${cd.text?` · ${esc(cd.text)}`:''}${pos?` · ${PL.cinfo.go&&PL.cinfo.PP&&PL.cinfo.PP!==pos?`from ${ll(PL.cinfo.PP)} to `:''}${ll(pos)}`:''}${PL.cinfo.way&&PL.cinfo.PP&&PL.cinfo.PP!==pos&&PL.cinfo.PP.off>0?` · <span class="flag">⚠ no GPS track at the ${PL.cinfo.last?'end of the last map':'clip before'} (nearest point ${fmt(PL.cinfo.PP.off)} away)</span>`:''}${pos&&pos.off>0?` · <span class="flag">⚠ no GPS track at this time (nearest point ${fmt(pos.off)} away)</span>`:''}${L.gps?'':' · <span class="flag">no GPS track imported (Project &amp; folders)</span>'}`;
  const a=document.activeElement,set=(id,f)=>{if(a!==$(id))f($(id))};
  set('ctext',e=>e.value=cd.text||'');set('cauto',e=>e.checked=!!cd.auto);$('cautol').textContent=cd.t1!=null?'time at the end you picked':`time of the ${PL.cinfo.way?'next':'previous'} selection`;set('ctime',e=>{e.value=fmtLocal(T).replace(' ','T');e.disabled=!!cd.auto});
  set('cdur',e=>e.value=cardDur(cd));
  const end=(what,v,label,off)=>`<button onclick="pickCardPos(PL.card,'${what}')" title="Click the place on the track: the card takes the time you were there">📍 ${label}${v?' ✓':''}…</button>${v?` <button onclick="updCard(PL.card,${off})" title="Forget the place you picked: worked out from the film and the GPS track again">✕</button>`:''}`;
  $('cpos').innerHTML=`<button onclick="pickCardPos(PL.card,'both')" title="Two clicks on the map: where the way starts, then where it ends">📍 Start and end on the map…</button> `+(o.anim=='static'?end('end',hasEnd(cd),'Position','{t1:null,lat:null,lon:null}')
    :end('start',hasStart(cd),'Start','{t0:null,lat0:null,lon0:null}')+' '+end('end',hasEnd(cd),'End','{t1:null,lat:null,lon:null}'));
  $('cpos').innerHTML+=` <button onclick="pickView(PL.card)" title="Frame on the map what this card shows: the zoom starts there, or it stays there">🔭 Frame the view…${o.view?' ✓':''}</button>`;
  set('canim',e=>{e.innerHTML=Object.entries(MAP_MOVE).map(([v,t])=>`<option value="${v}">${t}</option>`).join('');e.value=o.anim});
  set('czoom',e=>{e.innerHTML=[['',`default (${MAP_ZOOM[P.map_zoom]})`],...Object.entries(MAP_ZOOM)].map(([v,t])=>`<option value="${v}">${t}</option>`).join('');e.value=cd.zoom||''});
  sizeMap();drawCardFrame();drawHead();renderTrUI()}
async function addCard(afterId,pick){  // pick: then choose its start and end on the map
   // a new map card after afterId in the film (or at the end)
  if(!L.gps)return toast('Import your GPS track first: <b>Project &amp; folders</b> → GPS track');
  if(isTop(IT(afterId)))afterId=IT(afterId).over.host;
  const list=allOrder(),ids=list.map(x=>x.id),pos=afterId&&ids.includes(afterId)?ids.indexOf(afterId)+1:ids.length;
  let t=null;for(let i=pos-1;i>=0&&t==null;i--)if(!isCard(list[i]))t=CL[list[i].clip].t+list[i].out;
  if(t==null)t=list[pos]?chrono(list[pos]):GPS&&GPS.n?GPS.t[GPS.i0]:Date.now()/1000;
  const old=(L.order||[]).slice(),r=await api('/api/cards',{action:'add',card:{t,auto:true,anim:L.project.map_new||'clips'}});if(r.error)return toast(esc(r.error));
  const cd={...r.card,kind:'map'};CD[cd.id]=cd;ids.splice(pos,0,cd.id);await setOrder(ids,false);
  UNDO.push({label:'map card',undo:async()=>{await delCard(cd.id,false);await setOrder(old,false)}});
  if(!$('player').hidden&&PL.mode!='browse'){const k=PL.seq.indexOf(afterId);PL.seq=PL.seq.slice();PL.seq.splice(k<0?PL.seq.length:k+1,0,cd.id);resync()}
  else if(VIEW=='film'){relist();selectRow(cd.id,true)}
  toast(`🗺 Map card added (${fmtLocal(cardInfo(cd.id).T)}) · <kbd>Enter</kbd> edits it, also its start and end · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`);if(pick)pickCardPos(cd.id,'both');return cd.id}
async function delCard(id,undoable=true){
  const cd=CD[id],old=(L.order||[]).slice();if(!cd)return;
  const r=await api('/api/cards',{action:'delete',id});if(r.error)return toast(esc(r.error));
  delete CD[id];L.order=(L.order||[]).filter(x=>x!==id);
  if(undoable)UNDO.push({label:'delete',undo:async()=>{const r2=await api('/api/cards',{action:'add',card:cd});if(!r2.error)CD[id]={...r2.card,kind:cd.kind};if(old.length)await setOrder(old,false);relist()}});
  relist()}
async function updCard(id,fields,undoable=true){
  const cd=CD[id];if(!cd)return;const old={};for(const k in fields)old[k]=cd[k]??null;
  const r=await api('/api/cards',{action:'update',id,fields});if(r.error){toast(esc(r.error));if(PL.card===id)drawPlayer();return}
  Object.assign(cd,r.card);if(undoable)UNDO.push({label:'change',undo:()=>updCard(id,old,false)});
  if('over' in fields||'dur' in fields&&isTop(cd))resync();else if(PL.mode=='film'&&!$('player').hidden)musPrep();
  if(PL.card===id&&!$('player').hidden)drawPlayer();relist();return cd}
function cardField(k,v){const a=document.activeElement;if(a&&a.blur&&a.tagName!='INPUT')a.blur();updCard(PL.card,{[k]:v})}
function cardTimeSet(v){if(!v)return;updCard(PL.card,{t:Date.parse(v+':00Z')/1000-L.project.tz*3600,auto:false})}
// ---------- Map (the GPS track): choose the trip's days on a map ----------
const GV={v:null,day:null,dirty:true,gen:-1,drag:null,raf:0,hits:[]};  // map view, selected day, redraw state
function renderGps(){
  (GV.clip&&CL[GV.clip.id]&&$('gpsclip').contains(document.activeElement)?dateInfo():renderDate());
  const F=GPSF,P=L.project;
  if(!L.gps||!F){$('gpsbar').innerHTML=`<span class="dim">No GPS track yet.</span> <button onclick="importGPX()">Import GPX file…</button>`;
    $('gpsmapbox').hidden=true;$('gpsday').innerHTML='';$('gpsdays').innerHTML='';return}
  $('gpsmapbox').hidden=false;const G=GPS,inTrip=d=>G&&d.dn>=G.from&&d.dn<=G.to;
  const kept=F.days.filter(d=>inTrip(d)&&!G.off.has(d.dn)),km=kept.reduce((s,d)=>s+d.km,0);
  const clipDays=new Set(L.clips.filter(c=>!c.junk).map(c=>dnOf(c.day)));
  let noTrack=0;if(G&&G.n)for(const c of L.clips)if(!c.junk&&posAt(c.t+c.dur/2).off>0)noTrack++;
  $('gpsbar').innerHTML=(GV.pick&&GV.what=='view'?viewBar():GV.pick?`<div style="flex-basis:100%;background:#2f5a3f;border:1px solid #3fbf7f;border-radius:6px;padding:6px 10px">📍 <b>Map card ${filmList().findIndex(x=>x.id===GV.pick)+1||''}: ${GV.ask?`you were there ${GV.ask.ps.length} times. Choose when`:'click the track where'} ${GV.what=='both'?(GV.from?'the way <u>ends</u> (2 of 2)':'the way <u>starts</u> (1 of 2)'):GV.what=='start'?'the way <u>starts</u>':mapOpts(CD[GV.pick]).anim=='static'?'it should put you':'the way <u>ends</u>'}</b> ${GV.ask?'':'(drag and wheel to find the place first) '}${pickSide()=='start'&&lastEnd(GV.pick)?`<button onclick="pickLast()" title="${fmtLocal(lastEnd(GV.pick).t)}">Start where the last map ended</button> `:''}· <a href="#" onclick="pickEnd();return false">cancel</a> <kbd>Esc</kbd>${GV.ask?`<div id="gpick" style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;max-height:130px;overflow:auto">${GV.ask.ps.map((p,i)=>`<button onmouseenter="GV.ask.ix=${i};GV.dirty=true" onclick="pickPass(${i})">${passLabel(p)}${i==GV.ask.def?' <kbd>Enter</kbd>':''}</button>`).join('')}</div><span class="dim">${GV.ask.ps.length>12?'zoom in and click again for fewer · ':''}or click another place</span>`:''}</div>`:'')+`<b>Trip track</b> <label>from <input type="date" value="${dayStr(G.from)}" onchange="setGpsRange({map_from:this.value})"></label>
    <label>to <input type="date" value="${dayStr(G.to)}" onchange="setGpsRange({map_to:this.value})"></label>
    ${P.map_from||P.map_to?`<button onclick="setGpsRange({map_from:'',map_to:''})" title="Back to the dates worked out from your clips (${dayStr(G.autoFrom)} → ${dayStr(G.autoTo)})">Automatic dates</button>`:'<span class="dim">(automatic, from your clips)</span>'}
    <span>${kept.length} days · <b>${Math.round(km).toLocaleString('en')} km</b>${G.off.size?` · ${G.off.size} day${G.off.size>1?'s':''} left out <button onclick="setGpsRange({map_off:[]})">Bring all back</button>`:''}</span>
    <span class="dim">${noTrack?`${noTrack} clip${noTrack>1?'s have':' has'} no track at ${noTrack>1?'their':'its'} time (before or after the trip, or while sailing without recording) · `:''}${esc(L.gps.name)}: ${F.days.length} tracked days, ${L.gps.first} → ${L.gps.last}</span>`;
  $('gpslegend').innerHTML=`<span><i style="background:#ff5a1f"></i>trip</span><span><i style="background:#6b7280"></i>left out / other trips</span><span><i style="background:#ffd04f"></i>selected day</span>
    <span>● clips (by camera)</span><span><b style="color:#4fb3ff">■</b> map cards</span><span class="dim">drag to move · wheel to zoom · click a track or a day below</span>`;
  let h='',lastM='';
  for(const d of F.days){const m=dayStr(d.dn).slice(0,7);if(m!==lastM){h+=`<span class="gm">${new Date(d.dn*86400000).toLocaleDateString('en-GB',{month:'short',year:'numeric',timeZone:'UTC'})}</span>`;lastM=m}
    const st=!inTrip(d)?'out':G.off.has(d.dn)?'off':'';
    h+=`<div class="gd ${st} ${GV.day===d.dn?'sel':''}" onclick="gpsSelectDay(${d.dn},true)" title="${dayStr(d.dn)}: ${d.km.toFixed(0)} km${st=='out'?' · not in the trip':st=='off'?' · left out':''}${clipDays.has(d.dn)?' · has clips':''}"><b style="height:${Math.max(3,Math.min(44,Math.sqrt(d.km)*3.2))}px"></b><s class="${clipDays.has(d.dn)?'':'no'}"></s></div>`}
  $('gpsdays').innerHTML=h;renderGpsDay();
  if(!GV.v)gpsFit(G&&G.n?G.bb:null);GV.dirty=true;cancelAnimationFrame(GV.raf);GV.raf=requestAnimationFrame(gpsLoop)}
function renderGpsDay(){
  const F=GPSF,G=GPS,d=F&&F.days.find(x=>x.dn===GV.day);
  if(!d){$('gpsday').innerHTML='<span class="dim">Click a track on the map, or a day below, to see it and choose whether it belongs to the trip.</span>';return}
  const inTrip=G&&d.dn>=G.from&&d.dn<=G.to,off=G&&G.off.has(d.dn),n=L.clips.filter(c=>dnOf(c.day)===d.dn&&!c.junk).length;
  $('gpsday').innerHTML=`<b>${nice(dayStr(d.dn))}</b><span>${d.km.toFixed(0)} km · ${fmtLocal(d.t0).slice(11)}–${fmtLocal(d.t1).slice(11)}${n?` · ${n} clip${n>1?'s':''}`:' · no clips'}</span>
    <span class="dim">${!inTrip?'not in the trip dates':off?'left out of the trip':'part of the trip'}</span>
    ${inTrip?`<button onclick="gpsToggleDay(${d.dn})">${off?'Bring back into the trip':'Leave this day out'} <kbd>X</kbd></button>`:''}
    <button onclick="setGpsRange({map_from:'${dayStr(d.dn)}'})" title="The trip track starts on this day">Trip starts here</button>
    <button onclick="setGpsRange({map_to:'${dayStr(d.dn)}'})" title="The trip track ends on this day">Trip ends here</button>
    <button onclick="gpsZoomDay(${d.dn})">Zoom to this day</button>`}
// ---------- a clip's date and place: click where it was filmed, the track tells when ----------
// GV.clip: {id, t: the clip's new start (UTC s), at: the picture being dated (s into the clip), scope: clip / after (clip `from` and later) / device, ret: where to go back, ps: the times the boat was
// at the clicked place, ix: the chosen one, click: the clicked point, far: km from it to the track (0 = on it)}
function startDate(id){
  const c=CL[id];if(!c)return;
  const open=!$('player').hidden,at=open?Math.max(0,Math.min(c.dur,cur())):0;
  const ret=open?{view:VIEW,player:true,mode:PL.mode,mark:PL.mode!='browse'?PL.mark:null,t:at,playing:!PL.strip&&!V().paused,go:PL.go,pend:PL.pendingIn,pick:PL.pick}:{view:VIEW};
  if(open)closePlayer();
  if(document.activeElement)document.activeElement.blur();
  GV.pick=GV.ask=null;GV.clip={id,at,from:id,t:c.t,scope:'clip',ret,ps:null,ix:-1,click:null,far:0};
  if(GPS&&GPS.n){const p=trackAt(c.t+at);if(!p)GV.v=fitView(...GPS.bb,$('gpsmap').clientWidth||1000,$('gpsmap').clientHeight||600,0.06,12);else GV.v={cx:p.x,cy:p.y,z:Math.max(GV.v?GV.v.z:0,9)}}
  setView('gps')}
function endDate(){  // back to where you were: same mode, same picture
  const g=GV.clip;GV.clip=null;if(!g)return;const r=g.ret;setView(r.view);
  if(r.player&&CL[g.id]){
    if(r.mark&&MK[r.mark]){openEdit(r.mark);PL.go=r.go;seek(r.t);if(r.mode=='film'&&r.playing)PL.auto=true;drawSwitches()}
    else{openClip(g.id,r.t);PL.pendingIn=r.pend;if(MK[r.pick])PL.pick=r.pick;drawPlayer()}}
  else if(r.view=='browse')select(g.id,true)}
async function saveDate(){
  if($('gct')&&$('gct').validity.badInput)return toast('The date is not complete');
  const g=GV.clip,c=g&&CL[g.id];if(!c||g.busy)return;const d=g.t-(g.scope=='clip'?c.t:c.cam),n=dateMoves().length;if(Math.abs(d)<1){toast('The date has not changed');return endDate()}
  g.busy=true;const r=await api('/api/fix',{id:g.id,t:g.t,scope:g.scope,from:g.from});g.busy=false;if(r.error)return toast(esc(r.error));
  dateUndo(c.dev,r.undo);await load();endDate();
  toast(`📅 ${g.scope!='clip'?`${n} clip${n==1?'':'s'} from ${esc(c.dev)} moved by ${fmtOff(d)}`:`${esc(c.name)} is now ${fmtLocal(g.t)}`} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
function dateMoves(){  // the clips this change moves, in the order the camera recorded them
  const g=GV.clip,c=CL[g.id];if(g.scope=='clip')return[c];
  const f=CL[g.from]||c;return L.clips.filter(x=>x.dev===c.dev&&(g.scope=='device'||x===c||isAfter(x,f)&&x.src!='set by you')).sort((a,b)=>a===b?0:isAfter(a,b)?1:-1)}
async function resetDate(){
  const g=GV.clip,c=CL[g.id],r=await api('/api/reset',{clip:g.id});if(r.error)return toast(esc(r.error));
  dateUndo(c.dev,r.undo);await load();endDate();toast('Back to the date from the camera · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo')}
function tripDay(dn){  // does this day of the track belong to the trip? (the trip track, the trip dates in ⚙ Menu, the days left out)
  const G=GPS,P=L.project;return !!G&&dn>=G.from&&dn<=G.to&&!G.off.has(dn)&&!(P.trip_start&&dn<dnOf(P.trip_start))&&!(P.trip_end&&dn>dnOf(P.trip_end))}
const trackAt=t=>{  // where the trip's track puts you at time t; null: no track then, or not in the trip
  if(!GPS||!GPS.n||!tripDay(Math.floor((t+L.project.tz*3600-DAY_START*3600)/86400)))return null;const p=posAt(t);return p.off>0?null:p};
function passagesAt(x,y,px){  // when the trip's track was near map point (x, y): [{t0, t1, tb: closest, near}]; px: map units of a screen pixel
  const F=GPSF,km=40075*Math.cos(unmerc(x,y)[0]*Math.PI/180),n=F.n,D=new Float64Array(n).fill(Infinity),B=new Float64Array(n),st=new Uint8Array(n);let min=Infinity,was=false;
  for(let i=0;i<n;i++){const ok=tripDay(F.dn[i]),join=ok&&was;was=ok;if(!ok)continue;  // other trips and left-out days do not count
    const ax=join?F.x[i-1]:F.x[i],ay=join?F.y[i-1]:F.y[i],dx=F.x[i]-ax,dy=F.y[i]-ay,l2=dx*dx+dy*dy;
    let f=l2?Math.max(0,Math.min(1,((x-ax)*dx+(y-ay)*dy)/l2)):1;
    const jump=join&&F.t[i]-F.t[i-1]>6*3600&&Math.sqrt(l2)*km>3;if(jump)f=1;  // sailed here without recording: only its end is known
    st[i]=join&&!jump?1:0;
    D[i]=Math.hypot(ax+dx*f-x,ay+dy*f-y);B[i]=st[i]?F.t[i-1]+(F.t[i]-F.t[i-1])*f:F.t[i];if(D[i]<min)min=D[i]}
  if(!isFinite(min))return{ps:[],far:0};
  const r0=Math.max(14*px,0.15/km),far=min>r0,r=far?min*1.02:r0,ps=[];let p=null;
  for(let i=0;i<n;i++){if(D[i]>r)continue;const a=st[i]?F.t[i-1]:F.t[i];
    if(p&&a-p.t1<1800)p.t1=F.t[i];else ps.push(p={t0:a,t1:F.t[i],d:Infinity,tb:a});  // swinging in and out of the circle is one stay
    p.ix=p.ix||[];p.ix.push(i);if(D[i]<p.d){p.d=D[i];p.tb=B[i]}}
  for(const p of ps){const lim=p.d+Math.max(3*px,0.05/km);p.near=p.ix.filter(i=>D[i]<=lim).map(i=>B[i]);delete p.ix}  // near: the moments right at that point
  return{ps,far:far?min*km:0}}
function dateAt(x,y){  // you clicked the place where the clip was filmed
  const g=GV.clip,r=passagesAt(x,y,1/(256*2**GV.v.z)),t=CL[g.id].t+g.at;Object.assign(g,r,{click:{x,y}});
  let best=-1,bd=Infinity;g.ps.forEach((p,i)=>{const d=t<p.t0?p.t0-t:t>p.t1?t-p.t1:0;if(d<bd){bd=d;best=i}});  // nearest to the date it has now
  datePass(best)}
function datePass(i){
  const g=GV.clip,p=g.ps[i],c=CL[g.id];g.ix=i;if(!p)return renderDate();
  const now=c.t+g.at;let t=Math.round(p.tb);if(now>=p.t0&&now<=p.t1)t=now;
  else if(p.t1-p.t0>1800){const u=now<p.t0?now+Math.ceil((p.t0-now)/86400)*86400:now-Math.ceil((now-p.t1)/86400)*86400;if(u>=p.t0&&u<=p.t1)t=u}  // a stay: keep the time of day
  g.t=t-g.at;renderDate()}
function dateTime(t){  // a new moment, typed or from the slider
  const g=GV.clip;if(!g||!isFinite(t))return;g.t=t-g.at;const p=g.ps&&g.ps[g.ix];if(p&&(t<p.t0-60||t>p.t1+60)){g.ix=-1;document.querySelectorAll('#gcps .on').forEach(e=>e.classList.remove('on'));const r=$('gcr');if(r)r.parentNode.hidden=true}dateInfo()}  // (not redrawn: you may be typing)
const passLabel=p=>{const a=fmtLocal(p.t0),b=fmtLocal(p.t1),sh=t=>new Date((t+L.project.tz*3600)*1000).toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric',timeZone:'UTC'});
  return p.t1-p.t0<=1800?`${sh(p.tb)} ${fmtLocal(p.tb).slice(11)}`:a.slice(0,10)==b.slice(0,10)?`${sh(p.t0)} ${a.slice(11)}–${b.slice(11)}`:`${sh(p.t0)} ${a.slice(11)} → ${sh(p.t1)} ${b.slice(11)}`};
function tripSpan(){const G=GPS,P=L.project;if(!G)return'';const a=P.trip_start?Math.max(G.from,dnOf(P.trip_start)):G.from,b=P.trip_end?Math.min(G.to,dnOf(P.trip_end)):G.to;return a<=b?`${dayStr(a)} → ${dayStr(b)}`:`${P.trip_start||'…'} → ${P.trip_end||'…'}`}
function renderDate(){  // the green panel above the map
  const g=GV.clip,box=$('gpsclip'),c=g&&CL[g.id];box.hidden=!c;GV.dirty=true;if(!c){GV.clip=null;box.innerHTML='';return}
  const dev=L.devices.find(d=>d.name===c.dev),p=g.ps&&g.ps[g.ix],map=GPSF&&GPSF.n;
  const T=tripSpan();
  box.innerHTML=`${g.at>0.5&&c.strip?`<div class="gct" style="${tile(c,g.at,176,99)}"></div>`:`<img src="/thumb/${c.id}.jpg" alt="">`}<div class="gcm">
   <div><b>📅 When and where was ${esc(c.name)} filmed?</b> <span class="dim">${esc(c.dev)} · now ${fmtLocal(c.t+g.at)} (${esc(c.src)})${g.at>0.5?` · for the picture you were at, ${fmtT(g.at)} into the clip`:''}</span></div>
   <div>${!map?'<span class="dim">No GPS track in this project: type the date. With a track you can also click the place on the map.</span>'
     :!g.ps?`📍 <b>Click the place on the map</b> <span class="dim">(drag and wheel to find it): the track tells when you were there. Or type the date.</span>`
     :`${g.far?`<span class="flag">⚠ The trip's track does not pass there: its nearest point is ${g.far<10?g.far.toFixed(1):Math.round(g.far)} km away.</span> `:''}${!g.ps.length?`<span class="flag">No track in the trip dates (${T}).</span> Type the date.`:`You were there ${g.ps.length==1?'once':`${g.ps.length} times: choose one`}${g.ps.length>12?' <span class="dim">(zoom in and click again for fewer)</span>':''} <span class="dim" title="Set in the Map screen (from / to, days left out) and by the trip dates in ⚙ Menu">· trip dates only: ${T}</span>`}`}
     ${map&&c.gps?`<button onclick="const [x,y]=merc(${c.gps[0]},${c.gps[1]});GV.v={cx:x,cy:y,z:Math.max(GV.v.z,11)};dateAt(x,y)" title="The position saved in the clip by the camera">Use the clip's own GPS position</button>`:''}</div>
   ${g.ps?`<div id="gcps">${g.ps.map((q,i)=>`<button class="${i==g.ix?'on':''}" onclick="datePass(${i})">${passLabel(q)}</button>`).join('')}</div>`:''}
   ${p&&p.t1-p.t0>120?`<div>During this ${p.t1-p.t0>1800?'stay':'passage'} <input type="range" id="gcr" min="${p.t0}" max="${p.t1}" step="1" value="${g.t+g.at}" style="width:min(420px,50%);vertical-align:middle" oninput="dateTime(+this.value)"></div>`:''}
   <div><input type="datetime-local" id="gct" onchange="if(this.value)dateTime(Date.parse(this.value.slice(0,16)+':00Z')/1000-L.project.tz*3600)"> <span class="dim">local time</span> <span id="gci"></span></div>
   <div style="margin:0"><button onclick="saveDate()" style="background:#2f5a3f;border-color:#3fbf7f">Save <kbd>Enter</kbd></button> <button onclick="endDate()">Cancel <kbd>Esc</kbd></button>
    <label style="margin-left:8px">Apply to <select id="gcs" onchange="GV.clip.scope=this.value;dateInfo()"><option value="clip">only this clip</option><option value="after">this camera from a clip on (its clock changed there)</option><option value="device">all ${dev.count} clips from ${esc(c.dev)} (its clock was wrong)</option></select></label>
    <label id="gcfl" title="The first clip with the wrong time. Clips before it keep their date">starting at <select id="gcf" style="max-width:300px" onchange="GV.clip.from=this.value;dateInfo()">${L.clips.filter(x=>x.dev===c.dev&&(x===c||isAfter(c,x))).sort((a,b)=>a===b?0:isAfter(a,b)?-1:1).map(x=>`<option value="${x.id}">${esc(x.name)} · ${x.local}${x===c?' (this clip)':''}</option>`).join('')}</select></label>
    ${c.src=='set by you'?`<button onclick="resetDate()" title="Forget the date you set for this clip">Back to the camera's date</button>`:''}<div id="gcm" class="dim" style="margin-top:6px"></div></div></div><div id="gcnear"></div>`;
  $('gcs').value=g.scope;$('gcf').value=g.from;dateInfo()}
function dateInfo(){  // what follows from the chosen moment: place, shift, the clips around it
  const g=GV.clip,c=CL[g.id];GV.dirty=true;
  if(document.activeElement!==$('gct'))$('gct').value=fmtLocal(g.t+g.at).replace(' ','T');if($('gcr')&&document.activeElement!==$('gcr'))$('gcr').value=g.t+g.at;
  const mv=dateMoves(),mid=new Set(mv.map(x=>x.id)),d=g.t-(g.scope=='clip'?c.t:c.cam),map=GPSF&&GPSF.n,pos=map?trackAt(g.t+g.at):null;
  $('gci').innerHTML=(Math.abs(d)<1?'<span class="dim">unchanged</span>':`<b>${fmtOff(d)}</b>`)+(pos?` · ${fmtLL(pos)}`:map?' · <span class="flag">no track of the trip at this time</span>':'');
  $('gcfl').hidden=g.scope!='after';
  const kept=g.scope=='after'?L.clips.filter(x=>x.dev===c.dev&&!mid.has(x.id)&&x.src=='set by you'&&isAfter(x,CL[g.from]||c)).length:0;
  $('gcm').innerHTML=g.scope=='clip'?'':`Moves ${mv.length} clip${mv.length==1?'':'s'}${mv.length>1?`, ${esc(mv[0].name)} to ${esc(mv[mv.length-1].name)}`:''}, by ${fmtOff(d)}${kept?` · ${kept} later clip${kept==1?'':'s'} you dated one by one will not move`:''}`;
  let a=null,b=null;for(const x of L.clips){if(x.junk||mid.has(x.id))continue;if(x.t<=g.t){if(!a||x.t>a.t)a=x}else if(!b||x.t<b.t)b=x}
  const one=(x,w)=>x?`<div title="${esc(x.name)}"><img src="/thumb/${x.id}.jpg" alt="">${w}: ${fmt(Math.abs(x.t-g.t))}<br>${esc(x.dev)} · ${x.local.slice(5)}</div>`:'',key=[a&&a.id,b&&b.id,g.t,g.scope].join();
  if(g.near!==key||!$('gcnear').innerHTML){g.near=key;$('gcnear').innerHTML=one(a,'clip before')+one(b,'clip after')}}
$('gpsclip').addEventListener('keydown',e=>{if(e.key=='Escape'){e.stopPropagation();endDate()}
  else if(e.key=='Enter'&&e.target.tagName=='BUTTON')e.stopPropagation();  // presses that button
  else if(e.key=='Enter'){e.preventDefault();e.stopPropagation();if(e.target.id=='gct')e.target.blur();saveDate()}});

function pickCardPos(id,what='end'){  // choose a map card's end, start or both by clicking the track in the Map screen
  const cd=CD[id];if(!cd)return;GV.pickRet=VIEW;closePlayer();GV.clip=null;GV.pick=id;GV.what=what;GV.from=GV.ask=null;setView('gps');
  const I=cardInfo(id),p=what=='end'?I.P:I.PP;if(p){GV.v={cx:p.x,cy:p.y,z:Math.max(GV.v?GV.v.z:0,7)};GV.dirty=true}
  const a=document.activeElement;if(a&&a.blur)a.blur();
  if(what!='view')toast(`📍 Click the track where ${what=='end'?'this map card should put you':'the way starts'} · <kbd>Esc</kbd> cancels`)}
// the view a map card starts from: you frame it on the map of the Map screen
const viewW=()=>{const c=$('gpsmap');return Math.min(c.clientWidth*0.94,c.clientHeight*0.9*16/9)||800};  // the frame: 16:9, as wide as it fits
function pickView(id,how){  // how: view = the zoom starts there, frame = it stays there
  const cd=CD[id];if(!cd||!GPS||!GPS.n)return toast('Import your GPS track first: <b>Project &amp; folders</b> → GPS track');
  const o=mapOpts(cd);GV.how=how||(o.zoom=='frame'?'frame':'view');pickCardPos(id,'view');const v=cd.view||o.view,w=viewW();
  if(v){const [x,y]=merc(v.lat,v.lon);GV.v={cx:x,cy:y,z:v.z+Math.log2(w/1280)}}else GV.v=fitView(...GPS.bb,w,w*9/16,0.08);
  GV.dirty=true;toast('🔭 Drag and zoom the map until the frame shows what you want to see · <kbd>Enter</kbd> uses it')}
const viewBar=()=>`<div style="flex-basis:100%;background:#2f5a3f;border:1px solid #3fbf7f;border-radius:6px;padding:6px 10px">🔭 <b>Map card ${filmList().findIndex(x=>x.id===GV.pick)+1||''}: frame the view</b> (drag and wheel), then <select onchange="GV.how=this.value;GV.dirty=true;this.blur();renderGps()"><option value="view" ${GV.how=='view'?'selected':''}>zoom in from it</option><option value="frame" ${GV.how=='frame'?'selected':''}>stay on it, no zoom</option></select> <button onclick="useView()">Use for this card <kbd>Enter</kbd></button> <button onclick="useView(true)" title="Also for the cards you add later. Cards with a zoom of their own keep it">Use for all map cards</button> · <a href="#" onclick="pickEnd();return false">cancel</a> <kbd>Esc</kbd> <span class="dim">${GV.how=='view'?'Dashed: where the zoom ends. If your frame does not hold it all, the card starts a bit wider':'The card shows exactly this frame, all along'}</span></div>`;
async function setMapView(f){const r=await api('/api/settings',f);if(r.error){toast(esc(r.error));return false}
  Object.assign(L.project,f);if(S&&S.project)Object.assign(S.project.settings,f);if(PL.card&&!$('player').hidden)drawPlayer();relist();return true}
async function useView(all){
  const id=GV.pick,[lat,lon]=unmerc(GV.v.cx,GV.v.cy),view={lat,lon,z:Math.max(0,Math.min(20,GV.v.z+Math.log2(1280/viewW())))},n=UNDO.length;
  if(all){const P=L.project,old={map_zoom:P.map_zoom,map_view:P.map_view??null};if(!await setMapView({map_zoom:GV.how,map_view:view}))return;
    UNDO.push({label:'start view',undo:()=>setMapView(old)});await updCard(id,{zoom:'',view:null});
    const l=UNDO.splice(n);UNDO.push({label:'start view',undo:async()=>{for(const u of l.reverse())await u.undo()}})}
  else if(!await updCard(id,{zoom:GV.how,view}))return;
  const own=all?Object.values(CD).filter(c=>c.kind=='map'&&c.zoom).length:0;pickEnd();
  toast(`🔭 ${all?'Every map card':'This map card'} now ${GV.how=='frame'?'stays on':'zooms in from'} this view${own?` · ${own} with a zoom of ${own==1?'its':'their'} own keep${own==1?'s':''} it`:''} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
function pickEnd(){const id=GV.pick;GV.pick=GV.from=GV.ask=null;setView(GV.pickRet||'gps');openEdit(id)}
const pickSide=()=>GV.what=='start'||GV.what=='both'&&!GV.from?'start':'end';  // what the next click chooses
const pickAfter=()=>GV.what=='both'?GV.from&&GV.from.t:CD[GV.pick].t0;  // the start's moment, when choosing the end
function passTime(p,side){  // the moment a passage stands for; a long stay: leaving it (start), arriving (end)
  if(p.t1-p.t0<=1800)return p.tb;if(side=='start')return p.near[p.near.length-1];
  const st=pickAfter();return p.near.find(t=>st==null||t>st)??p.near[0]}
function placeCard(x,y){  // you clicked the map: on the track, the card takes the time you were there; away from it, only the place
  const px=1/(256*2**GV.v.z),{ps,far}=passagesAt(x,y,px),off=far/(40075*Math.cos(unmerc(x,y)[0]*Math.PI/180))/px;  // off: screen pixels to the track
  GV.ask=null;
  if(!ps.length||off>30){const [lat,lon]=unmerc(x,y);return pickDone({x,y,t:null,lat,lon,far})}
  const side=pickSide(),I=cardInfo(GV.pick),st=side=='end'?pickAfter():null,ref=side=='start'?I.prevT:GV.what=='both'&&st!=null?st:I.E??I.T;
  let ix=0,bd=Infinity;ps.forEach((p,i)=>{const t=passTime(p,side),d=Math.abs(t-ref)+(st!=null&&t<=st?1e9:0);if(d<bd){bd=d;ix=i}});  // the likely one: near the card's clips, the end after the start
  GV.ask={x,y,ps,ix,def:ix};if(ps.length==1)return pickPass(0);
  renderGps()}
function pickPass(i){const p=GV.ask&&GV.ask.ps[i];if(!p)return;const t=Math.round(passTime(p,pickSide())),q=posAt(t);GV.ask=null;pickDone({x:q.x,y:q.y,t,lat:null,lon:null})}
function pickLast(){const l=lastEnd(GV.pick);if(!l)return;GV.ask=null;pickDone({x:l.p.x,y:l.p.y,t:l.t,lat:null,lon:null,last:true})}  // the start: where the map card before ended, also when that one changes later
async function pickDone(q){
  const id=GV.pick,w=GV.what,say=q=>q.last?`where the last map ended (${fmtLocal(q.t)})`:q.t!=null?fmtLocal(q.t):`${fmtLL(q)}, not on the track${q.far?` (${q.far<10?q.far.toFixed(1):Math.round(q.far)} km away)`:''}: straight line`;
  if(w=='both'&&!GV.from){GV.from=q;renderGps();return toast(`Start: ${say(q)}. Now click where the way ends · <kbd>Esc</kbd> cancels`)}
  const a=w=='both'?GV.from:q,f={...(w!='end'?{t0:a.last?null:a.t,lat0:a.lat,lon0:a.lon,...(a.last?{anim:'last'}:{})}:{}),...(w!='start'?{t1:q.t,lat:q.lat,lon:q.lon}:{})};
  if(w!='end'&&!a.last&&mapOpts(CD[id]).anim=='static')f.anim='clips';  // a card that only shows a position now shows a way
  GV.pick=GV.from=null;
  await updCard(id,f);setView(GV.pickRet||'gps');const I=cardInfo(id),back=I.go&&I.PP&&I.P&&!I.PP.manual&&!I.P.manual&&I.P.d<I.PP.d;
  toast(`📍 ${w=='both'?`From ${say(a)} to ${say(q)}`:`${w=='start'?'Start':mapOpts(CD[id]).anim=='static'?'Position':'End'}: ${say(q)}`}${back?' · ⚠ the end is before the start: the way runs backwards':''} · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`);openEdit(id)}
function gpsSelectDay(dn,zoom){GV.day=dn;renderGps();if(zoom)gpsZoomDay(dn)}
function gpsZoomDay(dn){
  const F=GPSF,d=F.days.find(x=>x.dn===dn);if(!d)return;let x0=1,y0=1,x1=0,y1=0;
  for(let i=d.a;i<=d.b;i++){const x=F.x[i],y=F.y[i];if(x<x0)x0=x;if(x>x1)x1=x;if(y<y0)y0=y;if(y>y1)y1=y}
  gpsFit([x0,y0,x1,y1],11)}
function gpsFit(bb,zmax){
  const cv=$('gpsmap'),W=cv.clientWidth||1000,H=cv.clientHeight||600,F=GPSF;
  if(!bb){bb=[1,1,0,0];for(let i=0;i<F.n;i++){bb[0]=Math.min(bb[0],F.x[i]);bb[1]=Math.min(bb[1],F.y[i]);bb[2]=Math.max(bb[2],F.x[i]);bb[3]=Math.max(bb[3],F.y[i])}}
  GV.v=fitView(...bb,W,H,0.06,zmax||12);GV.dirty=true}
async function setGpsRange(f){  // change the trip's days (saved in the project; Ctrl+Z undoes)
  const P=L.project,old={};for(const k in f)old[k]=P[k];
  const r=await api('/api/settings',f);if(r.error)return toast(esc(r.error));
  Object.assign(P,f);UNDO.push({label:'trip days',undo:()=>setGpsRange(old).then(()=>UNDO.pop())});
  gpsRange();renderGps();refreshState();relist()}
function gpsToggleDay(dn){
  const s=dayStr(dn),off=new Set(L.project.map_off||[]);const was=off.has(s);was?off.delete(s):off.add(s);
  setGpsRange({map_off:[...off]}).then(()=>toast(was?`${s} is part of the trip again`:`${s} left out of the trip · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`))}
function gpsLoop(){  // redraws the map when something changed or map images arrived
  if(VIEW!='gps'||!GPSF)return;GV.raf=requestAnimationFrame(gpsLoop);
  if(!GV.dirty&&GV.gen===TILE_GEN)return;GV.dirty=false;GV.gen=TILE_GEN;drawGpsMap()}
function drawGpsMap(){
  const cv=$('gpsmap'),r=window.devicePixelRatio||1,W=Math.round(cv.clientWidth*r),H=Math.round(cv.clientHeight*r);
  if(!W||!H)return;if(cv.width!==W||cv.height!==H){cv.width=W;cv.height=H}
  const ctx=cv.getContext('2d'),F=GPSF,G=GPS,v={cx:GV.v.cx,cy:GV.v.cy,z:GV.v.z+Math.log2(r)},s=256*2**v.z,k=r;
  const X=x=>(x-v.cx)*s+W/2,Y=y=>(y-v.cy)*s+H/2;
  ctx.fillStyle='#aad3df';ctx.fillRect(0,0,W,H);drawTiles(ctx,v,W,H);
  const inTrip=dn=>G&&dn>=G.from&&dn<=G.to&&!G.off.has(dn);
  const stroke=(test,col,w)=>{ctx.beginPath();let on=false,lx=0,ly=0;
    for(let i=0;i<F.n;i++){if(!test(i)||(i&&F.t[i]-F.t[i-1]>6*3600)){on=false;if(!test(i))continue}
      const x=X(F.x[i]),y=Y(F.y[i]);if(!on){ctx.moveTo(x,y);on=true;lx=x;ly=y;continue}
      if(Math.abs(x-lx)+Math.abs(y-ly)<1.2)continue;ctx.lineTo(x,y);lx=x;ly=y}
    ctx.strokeStyle=col;ctx.lineWidth=w;ctx.lineJoin=ctx.lineCap='round';ctx.stroke()};
  stroke(i=>!inTrip(F.dn[i]),'rgba(80,88,100,.75)',2*k);
  stroke(i=>inTrip(F.dn[i]),'rgba(255,255,255,.8)',5*k);stroke(i=>inTrip(F.dn[i]),'#ff5a1f',2.5*k);
  if(GV.day!=null)stroke(i=>F.dn[i]===GV.day,'#ffd04f',4*k);
  GV.hits=[];  // clickable things, in canvas pixels
  for(const c of L.clips){if(c.junk)continue;const p=posAt(c.t+c.dur/2,F);if(p.off>0)continue;
    const x=X(p.x),y=Y(p.y);if(x<-10||y<-10||x>W+10||y>H+10)continue;
    ctx.beginPath();ctx.arc(x,y,4.5*k,0,2*Math.PI);ctx.fillStyle=col(c.dev);ctx.fill();ctx.lineWidth=1.2*k;ctx.strokeStyle='#000a';ctx.stroke();
    GV.hits.push({x,y,r:7*k,clip:c.id,tip:`${c.dev} · ${c.local} · ${c.name}`})}
  if(G&&G.n){const list=filmList(),T=cardTimes(cardList());
    cardList().forEach(m=>{if(m.kind!='map')return;const p=cardInfo(m.id).P,x=X(p.x),y=Y(p.y),t=isTop(m)?'⬆':String(list.indexOf(m)+1);
      ctx.font=`600 ${11*k}px system-ui,sans-serif`;const w=Math.max(16*k,ctx.measureText(t).width+8*k);
      ctx.fillStyle='#4fb3ff';ctx.beginPath();ctx.roundRect(x-w/2,y-20*k,w,15*k,3*k);ctx.fill();ctx.fillStyle='#fff';ctx.textAlign='center';ctx.fillText(t,x,y-9*k);ctx.textAlign='left';
      GV.hits.push({x,y:y-12*k,r:10*k,card:m.id,tip:`Map card ${t} · ${fmtLocal(T[m.id])}${m.text?' · '+m.text:''}`})})}
  if(GV.pick&&CD[GV.pick]&&G&&G.n){const I=cardInfo(GV.pick),both=GV.what=='both';  // choosing a card's start or end: where they are now
    for(const [p,l,c] of [[both?GV.from:I.go?I.PP:null,'start','#3fbf7f'],[both?null:I.P,I.go?'end':'now','#ff5a1f']]){if(!p)continue;const x=X(p.x),y=Y(p.y);
      ctx.beginPath();ctx.arc(x,y,8*k,0,2*Math.PI);ctx.fillStyle=c;ctx.fill();ctx.strokeStyle='#fff';ctx.lineWidth=3*k;ctx.stroke();
      ctx.font=`600 ${13*k}px system-ui,sans-serif`;ctx.strokeText(l,x+13*k,y+5*k);ctx.fillStyle='#111';ctx.fillText(l,x+13*k,y+5*k)}}
  if(GV.pick&&GV.what=='view'){const w=viewW()*k,h=w*9/16,x=(W-w)/2,y=(H-h)/2;  // the frame of the film
    ctx.fillStyle='rgba(0,0,0,.45)';ctx.beginPath();ctx.rect(0,0,W,H);ctx.rect(x,y,w,h);ctx.fill('evenodd');ctx.strokeStyle='#fff';ctx.lineWidth=2*k;ctx.strokeRect(x,y,w,h);
    const cv0=document.createElement('canvas');cv0.width=1280;cv0.height=720;const vw=GV.how=='view'&&G&&G.n&&drawMapCard(cv0,CD[GV.pick],cardInfo(GV.pick),1,{views:true});
    if(vw){const b=vw.area,q=s/(256*2**b.z);ctx.setLineDash([8*k,5*k]);for(const [c,l] of [['#fff',4],['#ff5a1f',2]]){ctx.strokeStyle=c;ctx.lineWidth=l*k;ctx.strokeRect(X(b.cx)-640*q,Y(b.cy)-360*q,1280*q,720*q)}ctx.setLineDash([])}}
  if(GV.ask){const a=GV.ask,p=a.ps[a.ix];stroke(i=>F.t[i]>=p.t0&&F.t[i]<=p.t1,'#ffd04f',5*k);
    ctx.beginPath();ctx.arc(X(a.x),Y(a.y),14*k,0,2*Math.PI);ctx.strokeStyle='#fff';ctx.lineWidth=3*k;ctx.stroke();ctx.strokeStyle='#111';ctx.lineWidth=1.2*k;ctx.stroke()}
  if(GV.clip){const g=GV.clip,ps=g.ps&&g.ps[g.ix],p=trackAt(g.t+g.at);  // dating a clip: the chosen passage, your click, and where it puts the clip
    if(ps)stroke(i=>F.t[i]>=ps.t0&&F.t[i]<=ps.t1,'#ffd04f',5*k);
    if(g.click){ctx.beginPath();ctx.arc(X(g.click.x),Y(g.click.y),14*k,0,2*Math.PI);ctx.strokeStyle='#fff';ctx.lineWidth=3*k;ctx.stroke();ctx.strokeStyle='#111';ctx.lineWidth=1.2*k;ctx.stroke()}
    if(p){const x=X(p.x),y=Y(p.y);ctx.beginPath();ctx.arc(x,y,9*k,0,2*Math.PI);ctx.fillStyle='#3fbf7f';ctx.fill();ctx.strokeStyle='#fff';ctx.lineWidth=3*k;ctx.stroke()}}
  ctx.font=`${11*k}px system-ui,sans-serif`;ctx.textAlign='right';ctx.fillStyle='rgba(0,0,0,.6)';ctx.fillText('© OpenStreetMap contributors · OpenSeaMap',W-6*k,H-6*k);ctx.textAlign='left'}
(()=>{const cv=$('gpsmap'),r=()=>window.devicePixelRatio||1;
  const at=e=>{const b=cv.getBoundingClientRect();return[(e.clientX-b.left)*r(),(e.clientY-b.top)*r()]};
  cv.addEventListener('mousedown',e=>{GV.drag={x:e.clientX,y:e.clientY,cx:GV.v.cx,cy:GV.v.cy,moved:false};cv.classList.add('drag')});
  window.addEventListener('mousemove',e=>{
    if(GV.drag){const d=GV.drag,s=256*2**GV.v.z;if(Math.abs(e.clientX-d.x)+Math.abs(e.clientY-d.y)>3)d.moved=true;
      GV.v.cx=d.cx-(e.clientX-d.x)/s;GV.v.cy=d.cy-(e.clientY-d.y)/s;GV.dirty=true;return}
    if(VIEW!='gps'||e.target!==cv)return;const [x,y]=at(e),h=GV.hits.find(h=>Math.hypot(h.x-x,h.y-y)<h.r);
    cv.title=GV.clip?(h?h.tip:'Click where the clip was filmed'):GV.pick&&GV.what=='view'?'Drag to move, wheel to zoom':GV.pick?(GV.what=='start'||GV.what=='both'&&!GV.from?'Click where the way starts':'Click where the way ends'):h?h.tip+' (click to open)':'';cv.style.cursor=GV.pick&&GV.what=='view'?'':GV.pick||GV.clip?'crosshair':h?'pointer':''});
  window.addEventListener('mouseup',e=>{const d=GV.drag;if(!d)return;GV.drag=null;cv.classList.remove('drag');if(d.moved)return;
    const [x,y]=at(e),h=GV.hits.find(h=>Math.hypot(h.x-x,h.y-y)<h.r);
    if(GV.pick&&GV.what=='view')return;
    if(GV.pick||GV.clip){const v=GV.v,s=256*2**v.z*r();return(GV.clip?dateAt:placeCard)(v.cx+(x-cv.width/2)/s,v.cy+(y-cv.height/2)/s)}
    if(h&&h.clip)return openClip(h.clip,0);if(h&&h.card)return openEdit(h.card);
    const F=GPSF,v=GV.v,s=256*2**v.z*r(),W=cv.width,H=cv.height;let best=12*r(),dn=null;  // nearest track point → its day
    for(let i=0;i<F.n;i++){const dd=Math.abs((F.x[i]-v.cx)*s+W/2-x)+Math.abs((F.y[i]-v.cy)*s+H/2-y);if(dd<best){best=dd;dn=F.dn[i]}}
    if(dn!=null)gpsSelectDay(dn,false)});
  cv.addEventListener('wheel',e=>{e.preventDefault();const b=cv.getBoundingClientRect(),mx=e.clientX-b.left-b.width/2,my=e.clientY-b.top-b.height/2;
    const v=GV.v,s0=256*2**v.z,z=Math.max(1,Math.min(16,v.z-Math.sign(e.deltaY)*0.5)),s1=256*2**z;
    v.cx+=mx/s0-mx/s1;v.cy+=my/s0-my/s1;v.z=z;GV.dirty=true},{passive:false})})();
window.addEventListener('resize',()=>{GV.dirty=true});

// the small map in the player: where the GPS track puts you at this moment of the clip
function toggleMini(){if(localStorage.getItem('tc-mini-off'))localStorage.removeItem('tc-mini-off');else localStorage.setItem('tc-mini-off','1');
  drawMini();toast(localStorage.getItem('tc-mini-off')?'Small map hidden (<kbd>G</kbd> shows it)':'Small map shown')}
function drawMini(){
  const box=$('pmini');
  if(!GPS||!GPS.n||PL.card||!PL.id||!CL[PL.id]||localStorage.getItem('tc-mini-off')){box.hidden=true;return}
  const c=CL[PL.id],pos=posAt(c.t+cur()),cv=box.querySelector('canvas'),ctx=cv.getContext('2d'),W=cv.width,H=cv.height;
  box.hidden=false;ctx.fillStyle='#aad3df';ctx.fillRect(0,0,W,H);
  const v={cx:pos.x,cy:pos.y,z:9};drawTiles(ctx,v,W,H);drawTrack(ctx,v,W,H,pos,1.4,false);
  let h=`GPS track: ${fmtLL(pos)}`;
  if(pos.off>0)h+=`<br><span class="flag">no track at this time (nearest point ${fmt(pos.off)} away)</span>`;
  if(c.gps){const [la,lo]=unmerc(pos.x,pos.y),r=Math.PI/180,d=12742*Math.asin(Math.sqrt(Math.sin((c.gps[0]-la)*r/2)**2+Math.cos(la*r)*Math.cos(c.gps[0]*r)*Math.sin((c.gps[1]-lo)*r/2)**2));
    h+=d>5?`<br><span class="flag">⚠ ${d.toFixed(0)} km from the position the ${esc(c.dev)} saved: its clock is off, or it kept an old position (common offshore)</span>`:`<br>matches the ${esc(c.dev)}'s own GPS (${d<1?'under 1':d.toFixed(0)} km)`}
  $('pminil').innerHTML=h}

// ---------- timeline tab: the film as a strip of pieces ----------
// Pieces are as wide as they play; text sits above them, transitions between them. Drag a piece to move it,
// its edges to trim it; wheel zooms. Same order and rating filter as the list.
const TL={pps:null,drag:null,list:[],T:null};
function tlStep(pps){for(const s of [1,2,5,10,15,30,60,120,300,600,1200])if(s*pps>=70)return s;return 1800}
const onCls=id=>many().length?SELM.has(id)?'on many':'':id===selRow?'on':'';
const fitPps=T=>Math.max(0.3,(($('tlview').clientWidth||1200)-44)/Math.max(5,T.total));
function tlFit(){TL.pps=fitPps(TL.T);renderTl()}
function renderTl(){
  const list=filmList(),T=filmTimes(list),box=$('tlview');TL.list=list;TL.T=T;
  if(TL.pps==null)TL.pps=Math.min(80,Math.max(12,fitPps(T)));
  const pps=TL.pps,wrap=$('tlwrap'),sl=wrap?wrap.scrollLeft:0,auto=capAuto(),fps=filmFps();
  if(!list.length){box.innerHTML='';return}
  const W=Math.ceil(T.total*pps)+40,step=tlStep(pps);let r='';
  for(let t=0;t<=T.total;t+=step)r+=`<div class="tlr" style="left:${t*pps}px">${fmtT(t)}</div>`;
  let o='',b='',tr='';
  list.forEach((x,i)=>{const x0=T.start[i]*pps,w=Math.max(3,itemLen(x)*pps),on=onCls(x.id);
    const j=T.joins[i],ov=j&&OVERLAP(j.type)?j.d*pps:0;
    if(i&&(x.tr||Math.min(itemLen(list[i-1]),itemLen(x))*pps>=20)){const t=trOf(x),cx=x0+(ov?ov/2:0);  // zoomed far out: only the ones you set
      tr+=`<div class="tlt ${x.tr?'own':''}" style="left:${cx}px" onclick="event.stopPropagation();trMenu(${q(x.id)},this)" title="${TR_NAMES[j.type]}${j.d?` ${j.d.toFixed(2)} s`:''}${x.tr?' (set here)':' (the film\'s default)'}${j.short?' — too short for '+TR_NAMES[t.type]:''}">${TR_ICON[j.type]}</div>`}
    let inner='';
    if(x.kind=='map')inner=`<div class="big">🗺 ${esc(x.text||'Map card')}</div>`;
    else if(x.kind=='title')inner=`<div class="big" style="text-align:center;top:20px;color:#fff">${esc(x.text||'Title')}${x.sub?`<br><span class="dim">${esc(x.sub)}</span>`:''}</div>`;
    else{const c=CL[x.clip],tw=114,n=Math.min(40,Math.ceil(w/tw));let th='';
      for(let k=0;k<n;k++)th+=`<div style="width:${tw}px;${tile(c,x.in+Math.min(itemLen(x),(k+0.5)*tw/pps)*spdOf(x),tw,64)}"></div>`;
      inner=`<div class="th">${th}</div>`;
      overlaysOf(x,auto).forEach((v,k)=>{o+=`<div class="tlo ${k||v.pos!='bottom'||!capOn(x,auto)?'tx':'cap'}" style="left:${x0+v.from*pps}px;width:${Math.max(4,(v.to-v.from)*pps-2)}px" onclick="openEdit(${q(x.id)})" title="${esc(v.l1)}${v.l2?' · '+esc(v.l2):''}">${k||!capOn(x,auto)?'💬':'📅'} ${esc(v.l1)}</div>`})}
    const lab=x.kind=='map'?'':x.kind=='title'?'':`${esc(x.name||CL[x.clip].name)} · ${itemLen(x).toFixed(1)} s${spdTag(x)}`;
    const sn=isCard(x)?'':sndOf(x),snd=sn&&w>=40?`<div class="snd" title="Camera sound: ${SND_NAMES[sn]}">${SND_ICON[sn]}</div>`:'';
    b+=`<div class="tlb ${x.kind=='map'?'map':x.kind=='title'?'title':''} ${sn=='feature'?'feat':''} ${on}" data-id="${x.id}" style="left:${x0}px;width:${w}px;z-index:${i+1}" title="${esc(isCard(x)?(x.kind=='map'?'Map card':'Title card'):(x.name||CL[x.clip].name))} · ${itemLen(x).toFixed(1)} s · double-click to edit">
      ${inner}${ov?`<div class="ov" style="width:${ov}px"></div>`:''}${lab?`<div class="lb">${lab}</div>`:''}${snd}
      ${x.kind=='clip'||!isCard(x)?'<div class="tle l" data-e="l"></div>':''}<div class="tle r" data-e="r"></div></div>`});
  // the row of clips on top
  const TOPS=TL.tops=topPlan(list,T);let tp=`<div id="tltop">${TOPS.length?'':'⬆ On top: drag a piece up here to show it over another one, whose sound goes on (or select that one and press B)'}</div>`;
  TOPS.forEach((p,k)=>{const x=p.m,c=CL[x.clip],hid=p.L<0.1,w=Math.max(hid?10:4,p.L*pps),tw=68,n=Math.min(40,Math.ceil(w/tw)),full=itemLen(x);let th='';
    if(c)for(let i=0;i<n;i++)th+=`<div style="width:${tw}px;${tile(c,x.in+Math.min(full,(i+0.5)*tw/pps)*spdOf(x),tw,38)}"></div>`;
    tp+=`<div class="tlp ${isCard(x)?'map':''} ${hid?'hid':''} ${onCls(x.id)}" data-top="${x.id}" style="left:${p.S*pps}px;width:${w}px;z-index:${k+1}" title="${esc(nameOf(x))} · on top for ${p.L.toFixed(1)} s${hid?' · hidden: another one starts at the same moment':p.L<full-0.05?` · cut short (it is ${full.toFixed(1)} s long)`:''} · drag to move, edges to trim, down to take off">
      <div class="th">${th}</div><div class="lb">${isCard(x)?'🗺 ':sndOf(x)!='mute'?SND_ICON[sndOf(x)]+' ':''}${leadOf(x)?'⇥ ':''}${esc(nameOf(x))}${spdTag(x)}</div><div class="tle l" data-e="l"></div><div class="tle r" data-e="r"></div></div>`});
  // the music row: each song where it plays, its waveform shaped by its fades and the ducking
  if((L.music||[]).length&&!MUS.files)loadMusic().then(()=>{if(VIEW=='film')renderTl()});
  const MP=MUS.files?musicPlan(list,T):[];TL.mplan=MP;TL.zones=duckZones(list,T,TOPS);
  if(TL.msel&&!(L.music||[]).some(x=>x.id===TL.msel))TL.msel=null;
  for(const {x,S} of [...T.tails.values()].flat())b+=`<div class="tltail" style="left:${S*pps}px;width:${Math.max(3,itemLen(x)*pps)}px" title="${esc(nameOf(x))} goes on here until its end${isCard(x)?'':', with its own sound'}; the next piece starts after it">${isCard(x)?'🗺':SND_ICON[sndOf(x)]} ⬆ goes on ${itemLen(x).toFixed(1)} s</div>`;
  let mu=MP.length?'':`<div class="tlmx">🎵 No music yet: <b>+ Music</b> adds a song from the project's music folder.</div>`;
  MP.forEach((p,k)=>{mu+=`<div class="tlm ${p.mu.id===TL.msel?'on':''}" data-mu="${p.mu.id}" style="left:${p.T*pps}px;width:${Math.max(4,p.L*pps)}px;z-index:${k+1};top:${200+(k%2)*28}px" title="${esc(p.mu.file)} · plays ${fmtT(p.L)} from ${fmtT(p.skip)} into the song · drag to move, edges to trim">
    <canvas data-mw="${p.mu.id}"></canvas><div class="lb">🎵 ${esc(p.mu.file.replace(/\.[^.]+$/,''))}</div><div class="tle l" data-e="l"></div><div class="tle r" data-e="r"></div></div>`});
  box.innerHTML=`<div id="tlwrap"><div id="tlin" style="width:${W}px">${r}${o}${tp}${b}${tr}${mu}<div id="tldrop"></div></div></div>`;$('tlwrap').scrollLeft=sl;tlInfo();
  document.querySelectorAll('canvas[data-mw]').forEach(cv=>drawMusWave(cv,MP.find(p=>p.mu.id===cv.dataset.mw)))}
function drawMusWave(cv,p){  // a song's waveform on the timeline, times its volume: fades, crossfades, ducking
  if(!p)return;const pk=MUS.peaks[p.mu.file],f=musFile(p.mu.file);
  if(!pk){if(f&&!MUS.peaks[p.mu.file+'?']){MUS.peaks[p.mu.file+'?']=1;getJSON(`/api/music/peaks?name=${encodeURIComponent(p.mu.file)}&s=${f.size}`).then(r=>{if(r.peaks){MUS.peaks[p.mu.file]=r;if(VIEW=='film')renderTl()}})}return}
  const w=Math.max(1,Math.min(8000,Math.round(cv.parentNode.clientWidth))),H=23;cv.width=w;cv.height=H;
  const ctx=cv.getContext('2d'),top=(L.project.mus_vol??0.8)*Math.max(1,p.vol);ctx.fillStyle='#3fd0c0aa';
  for(let x=0;x<w;x++){const t=p.T+(x+0.5)/w*p.L,i=Math.floor((p.skip+t-p.T)*pk.rate),a=pk.peaks[Math.min(pk.peaks.length-1,i)]||0;
    const g=p.vol*fadeAt(p,t)*musGainAt(t,TL.zones)/top,hh=Math.max(1,a*g*(H-4));ctx.fillRect(x,(H-hh)/2,1,hh)}}
function tlInfo(){
  const e=$('tlinfo');if(!e)return;const x=MK[selRow]||CD[selRow],i=x?filmIdx(selRow):-1;
  const lost=(L.music||[]).filter(m=>MUS.files&&!musFile(m.file)),warn=lost.length?`<p class="flag">🎵 Not in the music folder any more (left out of the film): ${lost.map(m=>`${esc(m.file)} <button onclick="delMusic(${q(m.id)})">Remove</button>`).join(' ')}</p>`:'';
  const p=TL.msel&&(TL.mplan||[]).find(y=>y.mu.id===TL.msel);
  if(p){const m=p.mu,k=musAnchor(TL.list,m),f=musFile(m.file);
    e.innerHTML=`<b title="Drag the song to move it (it stays with the piece it starts at), its left edge to start later in the song, its right edge to stop it earlier. Under 🔊 Feature selections it goes down to ${Math.round((L.project.mus_duck??0.25)*100)}% (🎨 Style → Sound)">🎵 ${esc(m.file)}</b> <span class="dim">(${fmt(f?f.dur:0)})</span> · starts at ${fmtT(p.T)} <span class="dim">(piece ${k+1}${m.shift?` + ${m.shift.toFixed(1)} s`:''})</span> · plays ${fmtT(p.L)}${p.skip?` from ${fmtT(p.skip)} into the song`:''}
      · <label>Volume <input type="range" min="0" max="2" step="0.05" value="${m.vol??1}" style="width:100px;vertical-align:middle" oninput="this.nextElementSibling.textContent=Math.round(this.value*100)+'%'" onchange="updMusic(${q(m.id)},{vol:+this.value})"> <span class="dim">${Math.round((m.vol??1)*100)}%</span></label>
      ${m.len?`<button onclick="updMusic(${q(m.id)},{len:0})" title="Play until the song ends or the next one takes over">Play to the end</button>`:''}${m.skip?`<button onclick="updMusic(${q(m.id)},{skip:0})" title="Start at the beginning of the song">From its start</button>`:''}
      <button onclick="playFilmFrom(${k})">▶ Play from here</button> <button onclick="delMusic(${q(m.id)})">Remove <kbd>Del</kbd></button>
      ${warn}`;return}
  if(!x){e.innerHTML='<span class="dim">Click a piece to select it.</span>'+warn;return}
  if(isTop(x)){const p=(TL.tops||[]).find(y=>y.m.id===x.id),h=MK[x.over.host];if(!p){e.innerHTML=warn;return}
    e.innerHTML=`⬆ <b>${isCard(x)?'🗺 ':''}${esc(nameOf(x))}</b>${isCard(x)?'':` <span class="dim">(${esc(CL[x.clip].name)}, ${nice(CL[x.clip].day)})</span>`} · on top of ${esc(nameOf(h))} · from ${fmtT(p.S)} for ${p.L.toFixed(1)} s ${topPlace(x,true)}${p.L<0.1?' <span class="flag">hidden: another one starts at the same moment</span>':p.L<itemLen(x)-0.05?` <span class="flag">cut short (${itemLen(x).toFixed(1)} s long): the next one starts</span>`:p.tail?` <span class="dim">(${p.tail.toFixed(1)} s of it after the end of ${esc(nameOf(h))}; the next piece waits for it)</span>`:''}
    <label title="Crossfade with the picture below, at its start and end (0 = cuts)">Crossfade <input type="number" min="0" max="5" step="0.1" value="${x.over.fade||0}" style="width:56px" onchange="setFade(${q(x.id)},+this.value)"> s</label>
    ${isCard(x)?'':`<button class="capb ${sndOf(x)=='feature'?'on':''}" onclick="cycleSnd(${q(x.id)})" title="Its own sound (F): Feature → Background → Mute. The sound below goes on">${SND_ICON[sndOf(x)]} ${SND_NAMES[sndOf(x)]}${x.snd?'':' (default)'} <kbd>F</kbd></button>
    <label title="Speed in the film (R faster, Shift+R slower)">⏱ Speed <select onchange="setSpd(${q(x.id)},+this.value)">${spdOpts(x)}</select></label>`}
    <button onclick="openEdit(${q(x.id)})">Edit <kbd>Enter</kbd></button> <button onclick="playFilmFrom(${i})">▶ Play from the piece below <kbd>P</kbd></button> <button onclick="takeOff(${q(x.id)})">Take off <kbd>⇧B</kbd></button> <button onclick="deleteSel(${q(x.id)})">Delete <kbd>Del</kbd></button>${warn}`;return}
  const what=x.kind=='map'?'🗺 Map card':x.kind=='title'?`Title card “${esc(x.text||'')}”`:`${esc(x.name||CL[x.clip].name)} <span class="dim">(${esc(CL[x.clip].name)}, ${nice(CL[x.clip].day)})</span>`;
  e.innerHTML=`<b>${i+1}.</b> ${what} · starts at ${fmtT(TL.T.start[i])} · ${itemLen(x).toFixed(1)} s${x.tx&&x.tx.text?` · 💬 ${esc(x.tx.text)}`:''}
    ${MK[x.id]?`<button class="capb ${sndOf(x)=='feature'?'on':''}" onclick="cycleSnd(${q(x.id)})" title="Camera sound (F): Feature → Background → Mute">${SND_ICON[sndOf(x)]} ${SND_NAMES[sndOf(x)]}${x.snd?'':' (default)'}${(x.vol??1)!=1?` ${Math.round(x.vol*100)}%`:''} <kbd>F</kbd></button>
    <label title="Speed in the film (R faster, Shift+R slower)">⏱ Speed <select onchange="setSpd(${q(x.id)},+this.value)">${spdOpts(x)}</select></label>`:''}
    ${MK[x.id]?`<button onclick="topPick(${q(x.id)},MK[${q(x.id)}].in)" title="Show another selection on top of this one, whose sound goes on">⬆ On top… <kbd>B</kbd></button>`:x.kind=='map'?`<button onclick="topCard(${q(x.id)})" title="Show this map over the clip before it, whose sound goes on">⬆ Put on top of the clip before it <kbd>B</kbd></button>`:''} <button onclick="openEdit(${q(x.id)})">Edit <kbd>Enter</kbd></button> <button onclick="playFilmFrom(${i})">▶ Play from here <kbd>P</kbd></button> <button onclick="deleteSel(${q(x.id)})">Delete <kbd>Del</kbd></button>${warn}`}
function tlZoom(f,mx){const w=$('tlwrap');if(!w)return;  // around the mouse, else around the selected piece if it is in sight
  if(mx==null){const e=document.querySelector(`.tlb[data-id="${selRow}"],.tlp[data-top="${selRow}"]`),x=e?e.offsetLeft-w.scrollLeft:-1;mx=x>=0&&x<w.clientWidth?x:w.clientWidth/2}
  const t=(w.scrollLeft+mx)/TL.pps;
  TL.pps=Math.max(0.3,Math.min(400,TL.pps*f));renderTl();$('tlwrap').scrollLeft=t*TL.pps-mx}
function trMenu(id,el){  // choose the transition into piece id
  const x=MK[id]||CD[id],m=$('tlmenu'),P=L.project,t=trOf(x),r=el.getBoundingClientRect();
  m.innerHTML=[['',`Film default (${TR_NAMES[P.tr_type||'cut']})`],...Object.entries(TR_NAMES)].map(([v,n])=>`<div class="${(x.tr?x.tr.type:'')===v?'on':''}" onclick="setTr(${q(id)},{type:'${v}'});trMenuClose()">${v?TR_ICON[v]+' ':''}${n}</div>`).join('')
    +`<div style="cursor:default">Length <input type="number" min="0.1" max="5" step="0.1" value="${t.dur}" style="width:60px" onchange="setTr(${q(id)},{type:${q(x.tr?x.tr.type:t.type)},dur:+this.value})"> s</div>`;
  m.hidden=false;m.style.left=Math.min(window.innerWidth-260,r.left-20)+'px';m.style.top=Math.max(8,r.top-m.offsetHeight-6)+'px';
  setTimeout(()=>document.addEventListener('mousedown',trMenuOut),0)}
function trMenuOut(e){if(!$('tlmenu').contains(e.target))trMenuClose()}
function trMenuClose(){$('tlmenu').hidden=true;document.removeEventListener('mousedown',trMenuOut)}
async function musMenu(el){  // + Music: the songs in the project's music folder
  const m=$('tlmenu'),r=el.getBoundingClientRect(),files=await loadMusic(true),at=SELLIST.includes(selRow)?filmIdx(selRow)+1:1;
  m.innerHTML=`<div style="cursor:default" class="dim">Add a song, starting at piece ${at}${SELLIST.includes(selRow)?' (the selected one)':' (select a piece to start it there)'}:</div>`
    +(files.length?files.map(f=>`<div class="mf" onclick="trMenuClose();addMusic(${q(f.name)})"><b>🎵 ${esc(f.name)}</b><span>${f.dur?fmtT(f.dur):'unreadable'}</span></div>`).join('')
      :`<div style="cursor:default" class="dim">No songs yet: put mp3, m4a, wav, flac or ogg files in<br><b>${esc(MUS.dir||'the music folder')}</b></div>`)
    +`<div onclick="api('/api/music/reveal',{});trMenuClose()">📂 Open the music folder</div><div onclick="trMenuClose();musMenu(document.querySelector('[onclick^=musMenu]'))">↻ Look again</div>`;
  m.hidden=false;m.style.left=Math.min(window.innerWidth-360,r.left)+'px';m.style.top=(r.bottom+6)+'px';
  setTimeout(()=>document.addEventListener('mousedown',trMenuOut),0)}
async function musApi(body){const r=await api('/api/music',body);if(r.error){toast(esc(r.error));return null}return r}
async function addMusic(file){
  const list=filmList(),at=SELLIST.includes(selRow)?(isTop(IT(selRow))?IT(selRow).over.host:selRow):list[0]&&list[0].id;if(!at)return toast('The film is empty: add selections first');
  const r=await musApi({action:'add',music:{file,at,shift:0}});if(!r)return;
  L.music=(L.music||[]).concat([r.music]);UNDO.push({label:'music',undo:()=>delMusic(r.music.id,false)});
  TL.msel=r.music.id;relist();toast(`🎵 ${esc(file)} added · drag it on the music row to move it · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
async function updMusic(id,fields,undoable=true){
  const mu=(L.music||[]).find(x=>x.id===id);if(!mu)return;const old={};for(const k in fields)old[k]=mu[k];
  const r=await musApi({action:'update',id,fields});if(!r){relist();return}
  Object.assign(mu,r.music);if(undoable)UNDO.push({label:'music',undo:()=>updMusic(id,old,false)});relist()}
async function delMusic(id,undoable=true){
  const mu=(L.music||[]).find(x=>x.id===id);if(!mu)return;
  const r=await musApi({action:'delete',id});if(!r)return;
  L.music=L.music.filter(x=>x.id!==id);if(TL.msel===id)TL.msel=null;
  if(undoable){UNDO.push({label:'music',undo:async()=>{const r2=await musApi({action:'add',music:mu});if(r2){L.music.push(r2.music);relist()}}});toast(`🎵 ${esc(mu.file)} removed from the film · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
  relist()}
function musSelect(id){TL.msel=id;selRow=selAnchor=null;SELM.clear();showMany()}
(()=>{  // drag pieces (reorder) and their edges (trim) in the timeline
  const view=$('tlview');
  view.addEventListener('mousedown',e=>{
    const mb=e.target.closest('.tlm');
    if(mb&&!e.button){const id=mb.dataset.mu,p=(TL.mplan||[]).find(y=>y.mu.id===id);if(!p)return;e.preventDefault();musSelect(id);
      TL.mdrag={id,x0:e.clientX,edge:e.target.dataset.e||null,p,el:mb,moved:false};return}
    const tb=e.target.closest('.tlp');
    if(tb&&!e.button){const id=tb.dataset.top,p=(TL.tops||[]).find(y=>y.m.id===id);if(!p)return;e.preventDefault();if(e.ctrlKey||e.metaKey||e.shiftKey)return rowClick(e,id,'l');selectRow(id,'l');
      TL.tdrag={id,x0:e.clientX,edge:e.target.dataset.e||null,p,orig:isCard(p.m)?{dur:cardDur(p.m),over:p.m.over}:{in:p.m.in,out:p.m.out,over:p.m.over},moved:false};return}
    const blk=e.target.closest('.tlb');if(!blk||e.button)return;const id=blk.dataset.id,x=MK[id]||CD[id];if(!x)return;
    e.preventDefault();if(BULK)return;if(e.ctrlKey||e.metaKey||e.shiftKey)return rowClick(e,id,'l');
    const many_=!e.target.dataset.e&&many().includes(id);if(!many_)selectRow(id,'l');  // one of several selected: dragging moves them all
    TL.drag={id,many:many_,x0:e.clientX,y0:e.clientY,edge:e.target.dataset.e||null,orig:{in:x.in,out:x.out,dur:x.dur},moved:false,blk}});
  view.addEventListener('dblclick',e=>{if(e.ctrlKey||e.metaKey||e.shiftKey)return;const blk=e.target.closest('.tlb,.tlp');if(blk)openEdit(blk.dataset.id||blk.dataset.top)});
  const laneY=()=>$('tlin').getBoundingClientRect().top+104;  // above it: the row of clips on top
  const dropAt=mx=>{let k=TL.list.length;for(let i=0;i<TL.list.length;i++){const c=(TL.T.start[i]+itemLen(TL.list[i])/2)*TL.pps;if(mx<c){k=i;break}}
    const dp=$('tldrop'),X=k<TL.list.length?TL.T.start[k]*TL.pps:TL.T.total*TL.pps;dp.style.display='block';dp.style.left=X+'px';return k};
  window.addEventListener('mousemove',e=>{
    const md=TL.mdrag;
    if(md){const dx=e.clientX-md.x0;if(!md.moved&&Math.abs(dx)<4)return;md.moved=true;
      const dt=dx/TL.pps,p=md.p,f=musFile(p.mu.file),pps=TL.pps;
      if(md.edge=='l'){const d=Math.max(-p.skip,-p.T,Math.min(p.L-1,dt));md.d=d;md.el.style.left=(p.T+d)*pps+'px';md.el.style.width=Math.max(4,(p.L-d)*pps)+'px'}
      else if(md.edge=='r'){const nl=Math.max(1,Math.min(f?f.dur-p.skip:p.L,p.L+dt));md.d=nl;md.el.style.width=nl*pps+'px'}
      else{const nt=Math.max(0,Math.min(TL.T.total-1,p.T+dt));md.d=nt;md.el.classList.add('drag');md.el.style.left=nt*pps+'px'}
      return}
    const td=TL.tdrag;
    if(td){const dx=e.clientX-td.x0,x=IT(td.id),h=MK[td.orig.over.host],dt=dx/TL.pps;if(!td.moved&&Math.abs(dx)<4&&e.clientY<laneY())return;td.moved=true;
      if(td.edge){topEdge(x,h,td.orig,td.edge,dt);renderTl();return}
      const el=document.querySelector(`.tlp[data-top="${td.id}"]`);td.down=e.clientY>laneY()+14;const raw=Math.max(0,Math.min(TL.T.total-0.2,td.p.S+dt)),sn=topSnap(raw,td.id,TL.tops,10/TL.pps,hostEnd(raw,TL.list,TL.T));td.S=sn?sn.S:raw;td.after=sn&&sn.after;
      el.classList.add('drag');el.style.left=td.S*TL.pps+'px';el.style.transform=td.down?'translateY(52px)':'';
      if(td.down)td.k=dropAt(e.clientX-$('tlin').getBoundingClientRect().left);else $('tldrop').style.display='none';return}
    const d=TL.drag;if(!d)return;const dx=e.clientX-d.x0;if(!d.moved&&Math.abs(dx)<4&&(d.edge||Math.abs(e.clientY-d.y0)<8))return;d.moved=true;
    const x=MK[d.id]||CD[d.id],dt=dx/TL.pps;
    if(d.edge){
      if(MK[d.id]){const c=CL[x.clip],ds=dt*spdOf(x);if(d.edge=='l')x.in=snap(c,Math.max(0,Math.min(d.orig.out-0.2,d.orig.in+ds)));else x.out=snap(c,Math.max(d.orig.in+0.2,Math.min(c.dur,d.orig.out+ds)))}
      else x.dur=Math.round(Math.max(1,Math.min(30,cardDur({...x,dur:d.orig.dur})+dt))*10)/10;
      renderTl();return}
    d.up=canTop(IT(d.id))&&e.clientY<laneY();$('tltop').classList.toggle('hot',d.up);
    const s0=TL.T.start[TL.list.findIndex(y=>y.id===d.id)];d.S=s0+dt;
    const sn=d.up&&d.S>=0?topSnap(d.S,d.id,TL.tops,10/TL.pps,hostEnd(d.S,TL.list,TL.T)):null;d.after=sn&&sn.after;if(sn)d.S=sn.S;
    d.blk.classList.add('drag');d.blk.style.transform=`translate(${(d.S-s0)*TL.pps}px,${d.up?-46:0}px)`;
    if(d.up){$('tldrop').style.display='none';return}
    d.k=dropAt(e.clientX-$('tlin').getBoundingClientRect().left)});
  window.addEventListener('mouseup',async()=>{
    const md=TL.mdrag;
    if(md){TL.mdrag=null;if(!md.moved||md.d==null)return;const p=md.p,mu=p.mu,f=musFile(mu.file);
      const S=TL.T.start[musAnchor(TL.list,mu)];
      if(md.edge=='l')return updMusic(mu.id,{shift:p.T+md.d-S,skip:p.skip+md.d,...(mu.len>0?{len:Math.max(1,mu.len-md.d)}:{})});
      if(md.edge=='r')return updMusic(mu.id,{len:f&&md.d>=f.dur-p.skip-0.05?0:md.d});
      let i=0;for(let k=0;k<TL.list.length;k++)if(TL.T.start[k]<=md.d+1e-6)i=k;  // the song now starts at the piece under its start
      return updMusic(mu.id,{at:TL.list[i].id,shift:md.d-TL.T.start[i]})}
    const td=TL.tdrag;
    if(td){TL.tdrag=null;if(!td.moved)return;const x=IT(td.id);
      if(td.edge)return saveTop(td.id,td.orig);
      if(td.down){const l=TL.list,k=td.k??l.length,old=(L.order||[]).slice(),ids=allOrder().map(y=>y.id).filter(y=>y!==td.id);  // back into the film, where you dropped it
        ids.splice(k<l.length?ids.indexOf(l[k].id):ids.length,0,td.id);
        const back=await topsSet([...freed(td.id,leadOf(x)),[td.id,null]]);if(!back)return;await setOrder(ids,false);
        UNDO.push({label:'take off',undo:async()=>{await setOrder(old,false);await back()}});
        selectRow(td.id);return toast(`<b>${esc(nameOf(x))}</b> is a normal piece of the film again · <kbd>Ctrl</kbd>+<kbd>Z</kbd> to undo`)}
      if(td.after)return putOnTop(td.id,IT(td.after).over.host,0,td.after);
      const an=anchorAt(td.S);if(!an){renderTl();return toast('A clip on top needs a selection under it')}
      return putOnTop(td.id,an.host,an.at)}
    const d=TL.drag;if(!d)return;TL.drag=null;if(!d.moved){if(d.many)selectRow(d.id);return}
    if(d.many&&d.up)selectRow(d.id);
    const x=MK[d.id]||CD[d.id];
    if(d.edge){if(MK[d.id])await updateMark(d.id,{in:x.in,out:x.out},true,{in:d.orig.in,out:d.orig.out});else{const v=x.dur;x.dur=d.orig.dur;await updCard(d.id,{dur:v})}
      return renderTl()}
    if(d.up){const an=d.S<0?null:anchorAt(d.S,d.id);renderTl();
      if(d.after&&IT(d.after).over.host!==d.id)return putOnTop(d.id,IT(d.after).over.host,0,d.after);
      if(an&&isCard(x)&&an.at>=MK[an.host].out-0.01)an.at=endFit(MK[an.host],x);  // a map dropped right above its own place: over the end of the clip before
      if(!an)return toast('Drop it so that its left edge is over the selection you want it to cover');
      return putOnTop(d.id,an.host,an.at)}
    const k=d.k??-1,L2=TL.list;renderTl();if(k<0)return;
    if(d.many){const l=many().filter(y=>!isTop(IT(y))),free=y=>!l.includes(y.id),t=L2.slice(k).find(free);if(t)return placeMany(l,t.id,false);const z=L2.filter(free).pop();return z&&placeMany(l,z.id,true)}
    if(k<L2.length){if(L2[k].id!==d.id&&!(k>0&&L2[k-1].id===d.id))moveTo(d.id,L2[k].id,false)}else if(L2[L2.length-1].id!==d.id)moveTo(d.id,L2[L2.length-1].id,true)});
  view.addEventListener('wheel',e=>{const w=$('tlwrap');if(!w||!w.contains(e.target))return;
    if(e.shiftKey||Math.abs(e.deltaX)>Math.abs(e.deltaY))return;e.preventDefault();tlZoom(Math.exp(-e.deltaY*0.0015),e.clientX-w.getBoundingClientRect().left)},{passive:false})})();

// ---------- 💾 Versions: backups of your work ----------
async function openVer(){$('verdlg').hidden=false;$('verbox').innerHTML='<p class="dim">Loading…</p>';await renderVer()}
function closeVer(){$('verdlg').hidden=true}
async function renderVer(){
  const r=VER.r=await getJSON('/api/versions');if(r.error&&!r.list){$('verbox').innerHTML=`<p class="flag">${esc(r.error)}</p><button onclick="closeVer()">Close</button>`;return}
  const n=(v,w)=>v?`${v} ${w}${v==1?'':'s'}`:'';
  $('verbox').innerHTML=`<div style="display:flex;align-items:center"><h2 style="flex:1;margin:4px 0">💾 Versions of your work</h2><button onclick="closeVer()">Close <kbd>Esc</kbd></button></div>
   <p class="dim" style="margin:4px 0 10px">A version holds your selections with everything set on them, their order, cards, clips on top, the list of songs, seen and junk, your date corrections and the style. Not the footage, the music files or the GPS track.</p>
   ${r.error?`<p class="flag">⚠ The last automatic version could not be saved: ${esc(r.error)}</p>`:''}
   <p><input id="vname" maxlength="80" placeholder="name (optional), e.g. before shortening" style="width:280px" onkeydown="if(event.key=='Enter')saveVer()"> <button onclick="saveVer()">Save a version now</button>
    <button onclick="exportVer()" title="Downloads a file with your work as it is now: keep it on another disk">⬇ Export a copy…</button> <button onclick="importVer()" title="Go back to a file you exported">Import a file…</button></p>
   ${r.list.length?`<table>${r.list.map((v,i)=>`<tr><td><b>${esc(v.saved||v.file)}</b></td><td>${v.bad?'<span class="flag">damaged file</span>':v.name?esc(v.name):v.auto?'<span class="dim">automatic</span>':''}${v.sig&&v.sig==r.now?' <span class="badge" style="background:#3fbf7f">same as now</span>':''}</td>
     <td class="dim">${v.bad?'':[n(v.marks,'selection'),n(v.cards,'card'),n(v.music,'song')].filter(Boolean).join(' · ')||'no selections'}</td>
     <td>${v.bad?'':`${v.sig==r.now?'':`<button onclick="restoreVer(${i})">Go back to this</button> `}<button onclick="downVer(VER.r.list[${i}].file)" title="Download this version as a file">⬇ Export</button> `}<button onclick="delVer(${i})" title="Delete this version">✕</button></td></tr>`).join('')}</table>`:'<p class="dim">No version yet.</p>'}
   <p class="dim">tripcut saves a version by itself when you open the project and every 15 minutes while you change things. After two days it keeps the last automatic one of each day; the ones you save stay. They are in ${esc(r.dir)} <a href="#" onclick="api('/api/versions/reveal',{});return false">open</a>: the same disk as the project, so export a copy to another disk now and then.</p>`}
const VER={};
async function verApi(b){const r=await api('/api/versions',b);if(r.error){alert(r.error);return null}return r}
async function saveVer(){const r=await verApi({action:'save',name:$('vname').value});if(r){toast('💾 Version saved');renderVer()}}
function downVer(file){const a=document.createElement('a');a.href='/api/versions/file?file='+encodeURIComponent(file);a.download=`tripcut ${S.project.name} ${file}`;document.body.append(a);a.click();a.remove()}
async function exportVer(){  // what you have now: saved as a version, then downloaded
  const r=await verApi({action:'save',name:$('vname').value||'exported'});if(r){downVer(r.file);toast('⬇ Your work is in the download folder of your browser');renderVer()}}
async function verBack(b){
  const r=await verApi(b);if(!r)return null;
  if(!$('player').hidden)closePlayer();UNDO.length=0;selRow=null;await refreshState();await load();renderVer();return r}
async function verGo(b,what){
  if(!confirm(`Go back to ${what}? What you have now is saved as a version first, so you can return to it.`))return;
  const r=await verBack(b);if(!r)return;
  UNDO.push({label:'version',undo:()=>verBack({action:'restore',file:r.back})});
  toast(`Back to ${esc(what)}: ${r.marks} selections, ${r.cards} cards`);
  if(r.lost)alert(`${r.lost} of these selections belong to clips that are not in this project's footage folders now. They are kept, and show again when the folder is back under the same short name.`)}
function restoreVer(i){const v=VER.r.list[i];return verGo({action:'restore',file:v.file},`the version of ${v.saved}${v.name?` (${v.name})`:''}`)}
async function importVer(){const f=await pickFolder({title:'Import a version: open its folder, then click the file',ext:'.json'});if(f)verGo({action:'import',path:f},f.split(/[\\/]/).pop())}
async function delVer(i){const v=VER.r.list[i];if(confirm(`Delete the version of ${v.saved||v.file}${v.name?` (${v.name})`:''}? This cannot be undone.`)&&await verApi({action:'delete',file:v.file}))renderVer()}

// ---------- 🎨 Style: one look for all text; the film's transitions and fades ----------
function openStyle(){$('styledlg').hidden=false;renderStyle()}
function closeStyle(){$('styledlg').hidden=true}
function renderStyle(){
  const P=L.project,num=(k,mn,mx,st,w=64)=>`<input type="number" min="${mn}" max="${mx}" step="${st}" value="${P[k]}" style="width:${w}px" onchange="saveStyle('${k}',+this.value)">`;
  const pct=(k,mn,mx)=>`<input type="range" min="${mn}" max="${mx}" step="0.05" value="${P[k]}" style="width:110px;vertical-align:middle" oninput="this.nextElementSibling.textContent=Math.round(this.value*100)+'%';saveStyle('${k}',+this.value,true)" onchange="saveStyle('${k}',+this.value)"> <span class="dim">${Math.round(P[k]*100)}%</span>`;
  const fonts=['system','Segoe UI','Bahnschrift','Calibri','Trebuchet MS','Georgia','Palatino Linotype','Cambria'];
  $('stylebox').innerHTML=`<div style="display:flex;align-items:center"><h2 style="flex:1;margin:4px 0 10px">🎨 Style of the film</h2><button onclick="closeStyle()">Close <kbd>Esc</kbd></button></div>
  <div style="display:flex;gap:24px;flex-wrap:wrap"><div><table>
   <tr><td colspan="2"><b>Text</b> <span class="dim">· date captions, text over clips, title cards, map cards</span></td></tr>
   <tr><td>Font</td><td><select onchange="saveStyle('st_font',this.value)">${fonts.map(f=>`<option value="${f}" ${P.st_font==f?'selected':''} style="font-family:'${f}'">${f=='system'?'System (Segoe UI)':f}</option>`).join('')}</select></td></tr>
   <tr><td>Size</td><td><input type="range" min="0.6" max="1.6" step="0.05" value="${P.st_size}" oninput="saveStyle('st_size',+this.value,true)" onchange="saveStyle('st_size',+this.value)"> <span class="dim">${Math.round(P.st_size*100)}%</span></td></tr>
   <tr><td>Colours</td><td><input type="color" value="${P.st_color}" onchange="saveStyle('st_color',this.value)" title="Text"> text <input type="color" value="${P.st_sub}" onchange="saveStyle('st_sub',this.value)" title="Second line"> second line</td></tr>
   <tr><td>Box</td><td><input type="color" value="${P.st_box}" onchange="saveStyle('st_box',this.value)"> <input type="range" min="0" max="1" step="0.02" value="${P.st_boxa}" oninput="saveStyle('st_boxa',+this.value,true)" onchange="saveStyle('st_boxa',+this.value)"> <span class="dim">${P.st_boxa>0?Math.round(P.st_boxa*100)+'% opaque':'no box: a soft shadow'}</span></td></tr>
   <tr><td colspan="2" style="padding-top:14px"><b>Transitions</b> <span class="dim">· for pieces where you did not choose one</span></td></tr>
   <tr><td>Default</td><td><select onchange="saveStyle('tr_type',this.value)">${Object.entries(TR_NAMES).map(([v,n])=>`<option value="${v}" ${P.tr_type==v?'selected':''}>${n}</option>`).join('')}</select> ${num('tr_dur',0.1,5,0.1)} s</td></tr>
   <tr><td>Film</td><td>fades in from black ${num('fade_in',0,10,0.5)} s · out to black ${num('fade_out',0,10,0.5)} s</td></tr>
   <tr><td>Sound at cuts</td><td>fades out and in over ${num('snd_fade',0,2,0.05)} s <span class="dim">(no clicks or jumps; crossfades and fades blend the sound with the picture)</span></td></tr>
   <tr><td colspan="2" style="padding-top:14px"><b>Sound</b> <span class="dim">· camera sound per selection (<kbd>F</kbd>), music on the timeline</span></td></tr>
   <tr><td>Selections</td><td>by default <select onchange="saveStyle('snd_def',this.value)">${['bg','feature'].map(v=>`<option value="${v}" ${(P.snd_def||'bg')==v?'selected':''}>${SND_ICON[v]} ${SND_NAMES[v]}</option>`).join('')}</select>
     · Background at ${pct('snd_bg',0,1)}</td></tr>
   <tr><td>Music</td><td>volume ${pct('mus_vol',0,1.5)} · under 🔊 Feature selections down to ${pct('mus_duck',0,1)} over ${num('mus_ramp',0.1,3,0.1,56)} s</td></tr>
   <tr><td>Songs</td><td>fade and crossfade over ${num('mus_fade',0,10,0.5)} s <span class="dim">(where a song starts or stops partway, and from one song into the next)</span></td></tr>
   <tr><td>Loudness</td><td><label><input type="checkbox" ${P.mus_norm?'checked':''} onchange="saveStyle('mus_norm',this.checked)"> even out the film's loudness at export (−14 LUFS, as YouTube and Vimeo play it)</label></td></tr>
  </table></div>
  <div><canvas id="stprev" width="640" height="360" style="width:448px;height:252px"></canvas><canvas id="stprev2" width="640" height="360" style="width:224px;height:126px;margin-top:8px"></canvas>
   <p class="dim" style="max-width:450px">Changes apply everywhere at once: preview, timeline and the next export (the parts with text are rendered again).</p></div></div>`;
  drawStylePreview()}
function drawStylePreview(){
  const cv=$('stprev');if(!cv)return;const ctx=cv.getContext('2d'),W=cv.width,H=cv.height,k=W/1280;
  const g=ctx.createLinearGradient(0,0,0,H);g.addColorStop(0,'#7fa7c9');g.addColorStop(0.55,'#c9d6df');g.addColorStop(0.56,'#2f5f7f');g.addColorStop(1,'#173248');ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  const m=Object.values(MK)[0];if(m&&CL[m.clip]&&!STYLE_IMG.src){STYLE_IMG.onload=drawStylePreview;STYLE_IMG.src='/thumb/'+m.clip+'.jpg'}
  if(STYLE_IMG.complete&&STYLE_IMG.naturalWidth)ctx.drawImage(STYLE_IMG,0,0,W,H);
  drawBox(ctx,W,H,k,'Saturday, 14 June 2025 · 10:42','Lorient',{});
  drawBox(ctx,W,H,k,'Text over a clip','second line',{pos:'top'});
  drawTitleCard($('stprev2'),{text:'Title card',sub:'subtitle',dur:4},0.5)}
const STYLE_IMG=new Image();
async function saveStyle(k,v,live){
  L.project[k]=v;S.project.settings[k]=v;drawStylePreview();if(live)return;
  const r=await api('/api/settings',{[k]:v});if(r.error)return toast(esc(r.error));
  renderStyle();relist();if(!$('player').hidden)drawPlayer()}

// ---------- export: the finished film ----------
// The page lists the film (order, rating filter, captions, map cards) and draws what only it can draw:
// caption images and map card frames, at the film's size. The server cuts the originals and joins everything.
let TILE_MISS=false;const EXP={busy:false,msg:'',was:false};
function mapKey(x,minR){  // everything that shapes a map card's pictures
  const info=cardInfo(x.top||x.id,minR),G=GPS,pt=q=>q&&[q.x,q.y,q.i];
  return JSON.stringify([3,x.text,x.lat,x.lon,mapOpts(x),info.T,info.prevT,pt(info.P),pt(info.PP),...(info.way?['way',info.E]:[]),...(x.t0!=null||x.t1!=null?['tag',x.t0,x.t1]:[]),...(x.top?['cut',x.cut,x.full]:[]),
    G&&[G.key,G.from,G.to,[...G.off].sort()],L.project.tz,styKey()])}
function exportPlan(minR){
  const list=withTails(filmListR(minR),minR),sty=styKey();
  const auto=new Set();let day=null;  // captions: automatic on the first selection of each day of this film
  for(const x of list){if(isCard(x)||x.top)continue;const d=CL[x.clip].day;if(d!==day)auto.add(x.id);day=d}
  return list.map(x=>{const tr=x.tr||null;
    if(x.kind=='map')return{kind:'card',id:x.top||x.id,dur:cardDur(x),cut:x.cut,full:x.full,tr,label:'map card',key:mapKey(x,minR)};
    if(x.kind=='title')return{kind:'card',id:x.id,dur:cardDur(x),tr,label:'title card',key:JSON.stringify([2,'title',x.text,x.sub,sty])};
    return{kind:'clip',id:x.id,clip:x.clip,in:x.in,out:x.out,tr,ovl:overlaysOf(x,auto),snd:x.snd||null,vol:x.vol??1,spd:spdOf(x),gr:gradeOf(x),stab:stabPlan(x)}})}
function exportTops(minR){  // the clips on top, each from the piece it starts over (the server places them: plan_segments)
  const list=filmListR(minR),auto=new Set(),at=planIdx(list,minR);
  return topPlan(list,filmTimes(list,minR),minR).filter(p=>p.on>=(p.tail?0.02:0.05)).map(p=>({i:at(p.i),off:p.off,tail:p.tail>0,nofade:!p.fo,fade:p.m.over.fade||0,...(isCard(p.m)?{kind:'card',id:p.m.id,dur:cardDur(p.m),label:'map card',key:mapKey(p.m,minR)}
    :{clip:p.m.clip,in:p.m.in,out:p.m.out,ovl:overlaysOf(p.m,auto),snd:sndOf(p.m),vol:p.m.vol??1,spd:spdOf(p.m),gr:gradeOf(p.m),stab:stabPlan(p.m)})}))}
const planIdx=(list,minR)=>{const ids=withTails(list,minR).map(x=>x.id);return i=>ids.indexOf(list[i].id)};  // a piece's place in the exported plan, which has the tails
function exportMusic(minR){  // the songs, each at the index of its piece in this film (the server places them: music_plan)
  const list=filmListR(minR);if(!list.length)return[];const at=planIdx(list,minR);
  return (L.music||[]).filter(m=>!MUS.files||musFile(m.file)).map(m=>({id:m.id,file:m.file,i:at(musAnchor(list,m)),shift:m.shift||0,skip:m.skip||0,len:m.len||0,vol:m.vol??1}))}
const filmListR=minR=>filmOrder().filter(x=>isCard(x)||(x.rating||0)>=minR);
function openExport(){$('exportdlg').hidden=false;renderExport()}
function closeExport(){$('exportdlg').hidden=true}
function renderExport(){
  const st=S.project.settings,sel=(k,opts)=>`<select onchange="saveExp('${k}',this.value)">${opts.map(([v,t])=>`<option value="${v}" ${String(st[k])==String(v)?'selected':''}>${t}</option>`).join('')}</select>`;
  const r=$('xr')?+$('xr').value:minRating,plan=exportPlan(r),lst=filmListR(r),len=filmTimes(lst,r).total;
  const nm=$('xn')?$('xn').value:`${S.project.name}_${(d=>`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}_${String(d.getHours()).padStart(2,'0')}${String(d.getMinutes()).padStart(2,'0')}`)(new Date())}`,j=(J&&J.export)||{};
  $('exportbox').innerHTML=`<div style="display:flex;align-items:center"><h2 style="flex:1">🎬 Export the film</h2><button onclick="closeExport()">Close <kbd>Esc</kbd></button></div>
   <table>
   <tr><td>Film</td><td><b>${countText(lst,r)}</b> · ${fmt(len)} · in the order of the Film screen, with your transitions and text
     · <label>selections rated <select id="xr" onchange="renderExport()">${[0,1,2,3,4,5].map(v=>`<option value="${v}" ${v==r?'selected':''}>${v?'★'.repeat(v)+' and up':'all'}</option>`).join('')}</select></label></td></tr>
   <tr><td>Sound</td><td>${(()=>{const n=exportMusic(r).length,P=L.project;return `${n?`${n} song${n>1?'s':''} `:'no music'} · camera sound per selection · ${P.mus_norm?'loudness evened out (−14 LUFS)':'levels as mixed'} <span class="dim">· 🎨 Style → Sound</span>`})()}</td></tr>
   <tr><td>Picture</td><td>${sel('exp_res',[[1080,'1080p (1920×1080)'],[2160,'4K (3840×2160)']])} ${sel('exp_fps',[[24,'24 fps (cinema)'],[25,'25 fps'],[30,'30 fps']])}</td></tr>
   <tr><td>Format</td><td>${sel('exp_codec',[['h264','H.264 (plays everywhere)'],['h265','H.265 (smaller file)']])} ${sel('exp_quality',[['high','high quality'],['medium','medium'],['small','small file']])}</td></tr>
   <tr><td>Encoder</td><td>${sel('exp_encoder',[['cpu','CPU (best quality per MB)'],['qsv','Intel Quick Sync (faster)']])}</td></tr>
   <tr><td>Vertical clips</td><td>${sel('exp_vertical',[['blur','on a blurred copy of themselves'],['bars','black bars at the sides'],['crop','cropped to fill the frame']])}</td></tr>
   <tr><td>File name</td><td><input id="xn" value="${esc(nm)}" style="width:300px">.mp4 <span class="dim">in ${esc(S.project.path)}${S.project.path.includes('/')?'/':'\\'}exports</span></td></tr>
   </table>
   <p class="dim">Cut from your original files. Date captions and map cards are drawn in. Parts already rendered with the same settings are reused, so a small change re-renders only what it touches.</p>
   <p><button onclick="startExport()" ${EXP.busy||j.running?'disabled':''} style="font-size:15px;padding:6px 18px">🎬 Export</button></p>
   <div id="expprog"></div>`;
  renderExportProgress()}
async function saveExp(k,v){const r=await api('/api/settings',{[k]:v});if(r.error)return toast(esc(r.error));S.project.settings[k]=isNaN(+v)?v:+v;renderExport()}
function renderExportProgress(){
  const j=(J&&J.export)||{},e=$('expprog');let h='';
  if(EXP.msg)h=`<p>${EXP.msg}</p>`;
  else if(j.running){const pc=Math.round((j.progress||0)*100);
    h=`<p><b>${j.phase=='join'?'Joining the segments…':`Rendering ${j.i}/${j.n}`}</b> ${j.phase=='join'?'':esc(j.cur||'')} · ${pc}%${j.eta?` · about ${fmt(j.eta)} left`:''}${j.cached?` · ${j.cached} part${j.cached>1?'s':''} reused`:''}</p>
      <div class="bar2"><i style="width:${pc}%"></i></div><button onclick="api('/api/export/stop',{})">Stop</button> <span class="dim">You can keep working; the proxies wait until the export is done.</span>`}
  else if(j.phase=='done')h=`<p>✓ <b>${esc(j.name)}</b> is ready: ${fmt(j.length)}, ${(j.size/1048576).toFixed(0)} MB, made in ${fmt(j.took)}.</p>
      <button onclick="window.open('/export/'+encodeURIComponent(${q(j.name)}))">▶ Watch</button> <button onclick="api('/api/export/reveal',{})">Show in folder</button>`;
  else if(j.error)h=`<p class="flag">${esc(j.error)}</p>`;
  if(e)e.innerHTML=h}
async function drawComplete(cv,cd,info,p){  // a map card frame with all its map images (gives up waiting after 30 s, e.g. offline)
  const t0=Date.now();
  for(;;){TILE_MISS=false;drawMapCard(cv,cd,info,p);if(!TILE_MISS||Date.now()-t0>30000)return;await new Promise(r=>setTimeout(r,60))}}
async function uploadCanvas(cv,type,query){
  const blob=await new Promise(r=>cv.toBlob(r,type,0.92));
  const r=await (await fetch('/api/export/asset?'+query,{method:'POST',headers:{'Content-Type':type},body:blob})).json();
  if(r.error)throw new Error(r.error)}
async function startExport(){
  if(EXP.busy)return;const minR=+$('xr').value,name=$('xn').value.trim()||'film',plan=exportPlan(minR),tops=exportTops(minR);
  if(!plan.length)return toast('The film is empty: add selections first');
  const say=m=>{EXP.msg=m;renderExportProgress()};EXP.busy=true;renderExport();
  try{
    await loadMusic(true);const music=exportMusic(minR);
    const r=await api('/api/export/plan',{plan,tops,music});if(r.error)throw new Error(r.error);
    for(const [i,c] of r.luts.entries()){say(`Preparing colours ${i+1}/${r.luts.length}…`);
      const t=lutOf(c.gr,r.lut_n),u=new Uint16Array(t.length);for(let j=0;j<t.length;j++)u[j]=Math.round(t[j]*65535);
      const a=await (await fetch(`/api/export/asset?type=lut&name=${c.name}`,{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:u})).json();if(a.error)throw new Error(a.error)}
    for(const [i,c] of r.overlays.entries()){say(`Drawing text ${i+1}/${r.overlays.length}…`);
      const cv=document.createElement('canvas');cv.width=r.W;cv.height=r.H;drawBox(cv.getContext('2d'),r.W,r.H,r.W/1280,c.l1,c.l2,c);
      await uploadCanvas(cv,'image/png',`type=overlay&name=${c.name}`)}
    for(const [j,c] of r.cards.entries()){const it=(c.top?tops:plan)[c.i],cd=CD[it.id],rest=!c.top&&it.cut!=null,full=rest?Math.round(it.full*r.fps):c.frames,f0=rest?Math.round(it.cut*r.fps):0,info=cd.kind=='map'?cardInfo(it.id,minR):null,busy=new Set();
      for(let f=0;f<c.frames;f++){say(`Drawing card ${j+1}/${r.cards.length}: frame ${f+1}/${c.frames} (keep this page open)…`);
        const cv=document.createElement('canvas');cv.width=r.W;cv.height=r.H;  // a canvas per frame: up to 4 upload while the next ones draw
        const p=full>1?Math.min(1,(f0+f)/(full-1)):1;if(cd.kind=='title')drawTitleCard(cv,cd,p);else await drawComplete(cv,cd,info,p);
        const u=uploadCanvas(cv,'image/jpeg',`type=frame&name=${c.key}&n=${f}`);busy.add(u);u.finally(()=>busy.delete(u)).catch(()=>{});
        if(busy.size>=4)await Promise.race(busy)}
      await Promise.all(busy)}
    say('Starting…');const s=await api('/api/export/start',{plan,tops,music,name});if(s.error)throw new Error(s.error);
    EXP.msg='';await poll()}
  catch(e){EXP.msg=`<span class="flag">${esc(e.message)}</span>`}
  finally{EXP.busy=false;renderExport()}}

// ---------- cheat-sheet ----------
function showKeys(){$('keys').hidden=false}
function hideKeys(){$('keys').hidden=true}
function hideHint(){$('phint').hidden=true;localStorage.setItem('tc-hint-hidden','1');toast('Hint bar hidden. <kbd>?</kbd> still shows all keys.')}

// ---------- keyboard ----------
document.addEventListener('keydown',e=>{
  if(!S||!S.project||!L)return;
  if(e.key=='Escape'&&!$('gmenu').hidden)return menuClose();
  if(e.key=='Escape'&&!$('topdlg').hidden)return topClose();
  if(e.key=='Escape'&&!$('verdlg').hidden&&$('modal').hidden)return closeVer();
  const tg=e.target.tagName;if(tg=='INPUT'||tg=='SELECT'||tg=='TEXTAREA'||!$('modal').hidden)return;
  const k=e.key,lk=k.length==1?k.toLowerCase():k;
  if(k=='?'){e.preventDefault();$('keys').hidden?showKeys():hideKeys();return}
  if(!$('keys').hidden){if(k=='Escape')hideKeys();return}
  if(!$('verdlg').hidden)return;
  if((e.ctrlKey||e.metaKey)&&lk=='z'){e.preventDefault();if(!BULK)undo();return}
  if(!$('exportdlg').hidden){if(k=='Escape')closeExport();return}
  if(!$('gradedlg').hidden){if(k=='Escape')closeGrade();return}
  if(!$('styledlg').hidden){if(k=='Escape')closeStyle();return}
  if(!$('topdlg').hidden){if(k=='Escape')topClose();return}
  if(!$('tlmenu').hidden){if(k=='Escape')trMenuClose();return}
  if(BULK)return;
  if((e.ctrlKey||e.metaKey)&&lk=='a'&&VIEW=='film'&&$('player').hidden){e.preventDefault();return selectAll()}
  const grHere=!$('player').hidden?trimming()&&!PL.card:VIEW=='film';
  if((e.ctrlKey||e.metaKey)&&(lk=='c'||lk=='v')&&grHere&&!String(getSelection())){e.preventDefault();return lk=='c'?grCopy():grPaste()}
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  if(lk=='c'&&grHere&&!$('player').hidden){e.preventDefault();return rawView(true)}
  if(lk=='q'&&grHere){e.preventDefault();if(!e.repeat)grAuto();return}
  const run=act=>{if(act){e.preventDefault();act()}};
  if(lk=='e'&&$('player').hidden){e.preventDefault();openExport();return}
  if(!$('player').hidden){
    if(PL.card)return run({' ':togglePlay,'k':pause,'l':forward,'j':backward,'p':cardReplay,',':()=>frameStep(-1),'.':()=>frameStep(1),
      'ArrowLeft':()=>seek(cur()-1),'ArrowRight':()=>seek(cur()+1),'ArrowUp':()=>nav(-1),'ArrowDown':()=>nav(1),'Escape':playerBack,
      'Delete':()=>deleteSel(PL.mark),'Backspace':()=>deleteSel(PL.mark),'n':()=>renameSel(PL.mark),'m':()=>addCard(PL.mark,e.shiftKey),'h':()=>addTitle(PL.mark),'b':()=>e.shiftKey?takeOff(PL.mark):topPick(PL.mark,0)}[lk]);
    const common={' ':togglePlay,'g':toggleMini,'w':()=>startDate(PL.id),'k':pause,'l':forward,'j':backward,',':()=>frameStep(-1),'.':()=>frameStep(1),
      'ArrowLeft':()=>seek(cur()-(e.shiftKey?1:5)),'ArrowRight':()=>seek(cur()+(e.shiftKey?1:5)),
      'ArrowUp':()=>nav(-1),'ArrowDown':()=>nav(1),'Escape':playerBack};
    const rateKeys=Object.fromEntries([0,1,2,3,4,5].map(n=>[String(n),()=>rate(PL.mark,n)]));
    if(PL.cutA&&PL.cutA.id===PL.mark&&k=='Escape'){e.preventDefault();return cutCancel()}
    const byMode={
      browse:{'s':starHere,'i':()=>setIn(e.shiftKey),'o':()=>setOut(e.shiftKey),...(MK[PL.pick]?{'Escape':()=>{PL.pick=null;drawPlayer()}}:{}),'a':()=>wholeClip(PL.id),'v':()=>toggleFlag(PL.id,'seen'),'x':junkAndNext,'c':toggleCont},
      film:{'x':()=>e.shiftKey?splitHere():cutHere(),'i':()=>setIn(e.shiftKey),'o':()=>setOut(e.shiftKey),'p':playSelection,'m':()=>addCard(PL.mark,e.shiftKey),'h':()=>addTitle(PL.mark),'d':()=>toggleCaption(PL.mark),'f':()=>cycleSnd(PL.mark),'r':()=>stepSpd(PL.mark,e.shiftKey?-1:1),'b':()=>e.shiftKey?takeOff((tselOf()||{id:PL.mark}).id):topPick(PL.mark,cur()),'a':()=>wholeClip(PL.id),'s':starHere,'n':()=>renameSel(PL.mark),
            'Delete':deleteHere,'Backspace':deleteHere,...rateKeys}}[PL.mode=='browse'?'browse':'film'];
    return run(byMode[lk]||common[lk])}
  if(lk=='t'){e.preventDefault();setView(VIEW=='browse'?'film':'browse');return}
  if(VIEW=='gps'){const D=GPSF?GPSF.days:[],j=D.findIndex(d=>d.dn===GV.day),go=k=>{const d=D[Math.max(0,Math.min(D.length-1,j<0?0:j+k))];if(d)gpsSelectDay(d.dn,true)};
    if(GV.clip)return run({'Escape':endDate,'Enter':saveDate}[lk]);
    return run({'x':()=>GV.day!=null&&gpsToggleDay(GV.day),'ArrowRight':()=>go(1),'ArrowLeft':()=>go(-1),'Enter':()=>{if(GV.pick&&GV.what=='view')useView();else if(GV.ask)pickPass(GV.ask.def)},'Escape':()=>{if(GV.pick){return pickEnd()}GV.day=null;renderGps()}}[lk])}
  if(VIEW=='film'){
    const i=SELLIST.indexOf(selRow),pick=j=>SELLIST[j]&&selectRow(SELLIST[j],true),go=d=>pick(i<0?(d>0?0:SELLIST.length-1):Math.max(0,Math.min(SELLIST.length-1,i+d)));
    const row=d=>{if(FVIEW!='pics'||i<0)return go(d);const R=x=>rowEl(x).getBoundingClientRect(),r=R(selRow);  // pictures: the one above / below
      let best=-1,y=null;for(let j=i+d;SELLIST[j];j+=d){const b=R(SELLIST[j]);if(Math.abs(b.top-r.top)<4)continue;if(y!=null&&Math.abs(b.top-y)>=4)break;y=b.top;if(best<0||Math.abs(b.left-r.left)<Math.abs(R(SELLIST[best]).left-r.left))best=j}
      if(best>=0)pick(best)};
    const need=f=>()=>{if(selRow)f(selRow);else toast('Select a piece first (← → or click)')},s=many().length>0,mv=d=>s?moveMany(d):moveSel(d);
    const del=()=>TL.msel?delMusic(TL.msel):s?delMany():need(deleteSel)(),play=()=>playFilmFrom(filmIdx(selRow));
    return run({'ArrowDown':()=>e.shiftKey?mv(1):row(1),'ArrowUp':()=>e.shiftKey?mv(-1):row(-1),'ArrowRight':()=>e.shiftKey?mv(1):go(1),'ArrowLeft':()=>e.shiftKey?mv(-1):go(-1),
      'Enter':need(openEdit),'p':play,' ':play,'Delete':del,'Backspace':del,'n':need(renameSel),'m':()=>addCard(selRow,e.shiftKey),'h':()=>addTitle(selRow),
      'b':()=>s?e.shiftKey?offMany():toast('Select one to put a clip on top of it'):need(id=>e.shiftKey?takeOff(id):topPick(id,MK[id]?MK[id].in:0))(),
      'd':s?capMany:need(toggleCaption),'f':s?sndMany:need(cycleSnd),'r':()=>{const d=e.shiftKey?-1:1;s?spdMany(d):need(id=>stepSpd(id,d))()},
      '+':()=>tlZoom(1.5),'=':()=>tlZoom(1.5),'-':()=>tlZoom(1/1.5),'z':tlFit,...(s?{'Escape':()=>selectRow(selRow)}:{}),
      ...Object.fromEntries([0,1,2,3,4,5].map(n=>[String(n),()=>s?rateMany(n):need(id=>rate(id,n))()]))}[lk])}
  const step=d=>{let i=ORDER.indexOf(sel);i=i<0?(d>0?0:ORDER.length-1):Math.max(0,Math.min(ORDER.length-1,i+d));if(ORDER[i]){hoverT=null;select(ORDER[i],true)}};
  run({'ArrowRight':()=>step(1),'ArrowLeft':()=>step(-1),
    'Enter':()=>sel&&openClip(sel,hoverT||0),
    's':()=>{if(sel&&hoverT!=null)star(sel,hoverT);else toast('Move the mouse over a moment in a clip, then press <kbd>S</kbd>')},
    'a':()=>wholeClip(sel),'w':()=>sel&&startDate(sel),'v':()=>toggleFlag(sel,'seen'),'x':()=>toggleFlag(sel,'junk')}[lk])});
document.addEventListener('keyup',e=>{if(e.key&&e.key.toLowerCase()=='c')rawView(false)});addEventListener('blur',()=>rawView(false));
$('selview').addEventListener('mousedown',e=>{if(e.shiftKey&&!['INPUT','SELECT'].includes(e.target.tagName))e.preventDefault()});  // Shift+click selects rows, not text
boot();
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="Browse trip footage from all cameras as one timeline.")
    ap.add_argument("folders", nargs="*", help="footage folder(s) to add to the project (needs --project)")
    ap.add_argument("--project", help="project folder to open; created if it doesn't exist")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--jobs", type=int, default=8, help="parallel ffprobe workers")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    for tool in ("ffmpeg", "ffprobe"):
        if subprocess.run(["which", tool] if os.name != "nt" else ["where", tool],
                          capture_output=True).returncode:
            sys.exit(f"{tool} not found on PATH")
    if a.folders and not a.project:
        sys.exit("To add footage folders from the command line, also give --project <folder>.")
    app = App(a.jobs)

    class Server(ThreadingHTTPServer):
        # On Windows, address reuse lets a second tripcut silently share the port with
        # the first one, and requests then go to either. Refuse instead.
        allow_reuse_address = os.name != "nt"
        daemon_threads = True
        request_queue_size = 128  # (5 by default: connections were refused when many came at once)
    try:  # claim the port before opening the project, so a refused copy does nothing
        srv = Server(("127.0.0.1", a.port), make_handler(app, a.port))
    except OSError:
        sys.exit(f"Port {a.port} is already in use: tripcut is probably running already "
                 f"(open http://127.0.0.1:{a.port}), or start this one with --port {a.port + 1}.")
    if a.project:
        try:
            app.open(a.project, create=not is_project(a.project))
        except ValueError as e:
            sys.exit(str(e))
        known = {os.path.normcase(os.path.abspath(f["path"])) for f in app.p.proj["folders"]}
        for f in a.folders:
            if os.path.normcase(os.path.abspath(f)) not in known:
                try:
                    handle_post(app, "/api/folders", {"action": "add", "path": f})
                except ValueError as e:
                    print(e)
    url = f"http://127.0.0.1:{a.port}"
    print(f"Open {url}  (Ctrl+C to stop)", flush=True)
    if not a.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.close()


if __name__ == "__main__":
    main()
