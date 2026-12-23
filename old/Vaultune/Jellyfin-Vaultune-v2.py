#!/usr/bin/env python3
"""
Vaultune 22.0 — Final Sync Tool
================================
Ziel: Quellen holen, lokal ordnen, Jellyfin-Playlists verwalten (append-only).
      Simples GUI: Queue, Nutzer, Einstellungen.

Aufruf:
    python3 Vaultune.py              → GUI (Setup-Wizard beim ersten Start)
    python3 Vaultune.py update --all → Cron-Aufruf (macht alles)
    python3 Vaultune.py sync <user>  → Ein Nutzer
    python3 Vaultune.py state --all  → Status im Terminal

GUI-Tabs:
    📋 Queue         — Todos die sich aus State ergeben (auto-generiert)
    👤 Nutzer        — Anlegen mit Folder/Jellyfin/Verhalten
    ⚙ Einstellungen  — Server, Music-Root, Cron, Tools

Sync-Logik (Button / Cron):
    1. Jellyfin-Playlists discoveren
    2. Profile discoveren
    3. Source-Tracks holen
    4. Fehlende Tracks laden (Fehler → nächster Sync probiert wieder)
    5. Removals: je nach User-Setting (keep_local / move_to_sammel / delete)
    6. Files ohne Tag → local_only
    7. M3U8 pro Label + Lokal.m3u8
    8. Jellyfin append-only (nie entfernen)
    9. State aktualisieren
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

APP_NAME = "Vaultune"
VERSION = "22.0"
ACCENT = "#0D9488"
BG_MAIN = "#F8FAFC"
BG_SIDE = "#0F172A"
TEXT_MUTED = "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
VTAG_KEY = "comment"
VTAG_RE = re.compile(r"\[VAULTUNE:(\w+)\]")
CRON_MARKER = "# VAULTUNE_CRON"

TAG_VAULTUNE = "vaultune"
TAG_LOCAL = "local_only"
LOCAL_PLAYLIST = "Lokal"

SERVICES = {
    "spotify":    {"label": "Spotify",       "icon": "🎧", "cred_kind": "cookies"},
    "apple":      {"label": "Apple Music",   "icon": "🍎", "cred_kind": "token"},
    "youtube":    {"label": "YouTube Music", "icon": "▶️", "cred_kind": None},
    "soundcloud": {"label": "SoundCloud",    "icon": "☁️", "cred_kind": None},
    "jellyfin":   {"label": "Jellyfin",      "icon": "🎬", "cred_kind": None},
}

HOME = Path.home()
CONFIG_DIR = (Path(os.environ.get("APPDATA", HOME)) if sys.platform == "win32"
              else Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config"))) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
DATA_DIR = HOME / "Music" / APP_NAME
TMP_DIR = DATA_DIR / "_tmp"

for _d in (CONFIG_DIR, DATA_DIR, TMP_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ============================================================
# Helpers
# ============================================================
def which(name):
    return shutil.which(name)

def run_cmd(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)

def hidden_popen(cmd, **kw):
    if sys.platform == "win32":
        kw.setdefault("creationflags", CREATE_NO_WINDOW)
    return subprocess.Popen(cmd, **kw)

def tool_installed(name):
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "show", name],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, timeout=10,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode == 0
    except Exception:
        return False

def picard_ok():
    return which("picard") is not None or which("MusicBrainzPicard") is not None

def has_tkinter():
    try:
        r = subprocess.run([sys.executable, "-c", "import tkinter"],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False

def sanitize(name, maxlen=80):
    if not name:
        return "Unknown"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name or "Unknown")[:maxlen]

def normalize(s):
    if not s:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", s.lower())).strip()

def title_only(t):
    return t.split(" - ")[-1] if " - " in t else t

def scan_audio(folder):
    if not folder or not folder.exists():
        return []
    return sorted(p for p in folder.rglob("*")
                  if p.is_file()
                  and p.suffix.lower() in AUDIO_EXTS
                  and ".vtmp." not in p.name)

def detect_service(url):
    if not url:
        return None
    u = url.lower()
    if "music.apple.com" in u:
        return "apple"
    if "spotify.com" in u:
        return "spotify"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "soundcloud.com" in u:
        return "soundcloud"
    return None

def apt_install(*packages):
    if not packages:
        return True
    if not which("apt-get"):
        return False
    cmd = ["apt-get", "install", "-y"] + list(packages)
    if os.geteuid() != 0:
        if which("pkexec"):
            cmd = ["pkexec"] + cmd
        elif which("sudo"):
            cmd = ["sudo"] + cmd
        else:
            return False
    try:
        return subprocess.run(cmd, timeout=600).returncode == 0
    except Exception:
        return False

# ============================================================
# Crontab
# ============================================================
def get_crontab():
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""

def set_crontab(content):
    try:
        r = subprocess.run(["crontab", "-"], input=content, text=True,
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False

def install_cron(line):
    existing = get_crontab()
    lines = [l for l in existing.splitlines()
             if CRON_MARKER not in l and "Vaultune.py update" not in l]
    lines.append(f"{line} {CRON_MARKER}")
    return set_crontab("\n".join(lines) + "\n")

def remove_cron():
    existing = get_crontab()
    if not existing:
        return True
    lines = [l for l in existing.splitlines()
             if CRON_MARKER not in l and "Vaultune.py update" not in l]
    return set_crontab("\n".join(lines) + "\n")

def current_cron():
    for l in get_crontab().splitlines():
        if CRON_MARKER in l:
            return l.replace(CRON_MARKER, "").strip()
    return ""

def build_cron_line(minutes):
    script = Path(__file__).resolve()
    log = DATA_DIR / "cron.log"
    if minutes >= 60 and minutes % 60 == 0:
        hours = minutes // 60
        return f"0 */{hours} * * * {sys.executable} {script} update --all >> {log} 2>&1"
    return f"*/{minutes} * * * * {sys.executable} {script} update --all >> {log} 2>&1"

# ============================================================
# Metadata + Tags
# ============================================================
_META_CACHE = {}

def get_tags_ffprobe(path, use_cache=True):
    if not which("ffprobe"):
        return {}
    key = str(path)
    if use_cache and key in _META_CACHE:
        return _META_CACHE[key]
    rc, out, _ = run_cmd(["ffprobe", "-v", "quiet", "-print_format", "json",
                          "-show_format", "-show_streams", key], timeout=20)
    tags = {}
    if rc == 0 and out:
        try:
            data = json.loads(out)
            for k, v in (data.get("format", {}).get("tags") or {}).items():
                tags[k.lower()] = v
            for st in data.get("streams", []):
                for k, v in (st.get("tags") or {}).items():
                    tags.setdefault(k.lower(), v)
        except Exception:
            pass
    _META_CACHE[key] = tags
    return tags

def write_vaultune_tag(path, origin=TAG_VAULTUNE):
    if not which("ffmpeg"):
        return False
    path = Path(path)
    if not path.exists():
        return False
    existing = get_tags_ffprobe(path, use_cache=False).get(VTAG_KEY, "")
    marker = f"[VAULTUNE:{origin}]"
    if marker in existing:
        return True
    cleaned = re.sub(r'\s*\[VAULTUNE:\w+\]', '', existing).strip()
    new_comment = f"{cleaned} {marker}".strip() if cleaned else marker
    tmp = path.with_name(path.stem + ".vtmp" + path.suffix)
    cmd = ["ffmpeg", "-y", "-i", str(path), "-c", "copy",
           "-metadata", f"{VTAG_KEY}={new_comment}", str(tmp)]
    rc, _, _ = run_cmd(cmd, timeout=30)
    if rc != 0:
        tmp.unlink(missing_ok=True)
        return False
    try:
        tmp.replace(path)
        _META_CACHE.pop(str(path), None)
        return True
    except Exception:
        tmp.unlink(missing_ok=True)
        return False

def read_vaultune_tag(path):
    m = VTAG_RE.search(get_tags_ffprobe(path).get(VTAG_KEY, ""))
    return {"origin": m.group(1)} if m else None

def extract_meta(path):
    tags = get_tags_ffprobe(path)
    artist = tags.get("albumartist") or tags.get("artist") or "Unknown Artist"
    album = tags.get("album") or "Unknown Album"
    title = tags.get("title") or path.stem
    track = re.sub(r"[^0-9]", "", str(tags.get("track") or tags.get("tracknumber") or "0")) or "0"
    try:
        track = f"{int(track):02d}"
    except ValueError:
        track = "00"
    return artist, album, track, title

def picard_naming_path(path, songs_root):
    artist, album, track, title = extract_meta(path)
    return songs_root / sanitize(artist) / sanitize(album) / \
           f"{track}. {sanitize(title)}{path.suffix.lower()}"

def write_m3u8(files, out_path, base=None):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base = Path(base) if base else out_path.parent
    lines = ["#EXTM3U"]
    for f in files:
        try:
            rel = os.path.relpath(f, base)
        except ValueError:
            rel = str(f)
        lines.append(f"#EXTINF:-1,{Path(f).stem}")
        lines.append(rel.replace("\\", "/"))
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path

# ============================================================
# Track Listing
# ============================================================
def list_tracks_ytdlp(url):
    rc, out, err = run_cmd(["yt-dlp", "--flat-playlist", "--print", "%(title)s", url], timeout=120)
    if rc != 0:
        return None, err or "yt-dlp Fehler"
    return [l.strip() for l in out.splitlines() if l.strip()], None

def list_tracks_spotdl(url, cookies=""):
    tmp = TMP_DIR / f"spotdl_{uuid.uuid4().hex[:8]}.spotdl"
    cmd = ["spotdl", "save", url, "--save-file", str(tmp)]
    ck = None
    if cookies:
        ck = TMP_DIR / f"ck_{uuid.uuid4().hex[:8]}.txt"
        ck.write_text(cookies, "utf-8")
        cmd += ["--cookie-file", str(ck)]
    rc, _, err = run_cmd(cmd, timeout=240)
    titles = []
    if rc == 0 and tmp.exists():
        try:
            data = json.loads(tmp.read_text("utf-8"))
            for song in data:
                name = song.get("name") or song.get("title") or ""
                artists = song.get("artists") or []
                if artists:
                    name = f"{artists[0]} - {name}"
                if name:
                    titles.append(name)
        except Exception:
            pass
    tmp.unlink(missing_ok=True)
    if ck:
        ck.unlink(missing_ok=True)
    if rc != 0:
        return None, err or "spotdl Fehler"
    return titles, None

def list_tracks(service, url, cookies=""):
    if service in ("youtube", "soundcloud"):
        return list_tracks_ytdlp(url)
    if service == "spotify":
        return list_tracks_spotdl(url, cookies)
    return None, "Apple: kein Listing"

# ============================================================
# Jellyfin Client
# ============================================================
class JellyfinClient:
    def __init__(self, url, api_key):
        self.url = url.rstrip("/")
        self.api_key = api_key.strip()

    def _req(self, method, path, params=None, body=None, timeout=30):
        full = self.url + path
        if params:
            full += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(full, data=data, method=method)
        req.add_header("Authorization",
                       f'MediaBrowser Client="Vaultune", Device="script", '
                       f'DeviceId="vaultune", Version="{VERSION}", Token="{self.api_key}"')
        req.add_header("X-Emby-Token", self.api_key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def list_users(self):
        return self._req("GET", "/Users") or []

    def find_user(self, name):
        for u in self.list_users():
            if u["Name"].lower() == name.lower():
                return u
        return None

    def list_playlists(self, user_id):
        res = self._req("GET", "/Items", {
            "Recursive": "true",
            "IncludeItemTypes": "Playlist",
            "UserId": user_id,
            "Fields": "Path",
        })
        return (res or {}).get("Items", [])

    def find_playlist(self, user_id, name):
        for pl in self.list_playlists(user_id):
            if pl.get("Name", "").lower() == name.lower():
                return pl
        return None

    def create_playlist(self, user_id, name, ids, is_public=False):
        body = {
            "Name": name,
            "Ids": ids[:100],
            "UserId": user_id,
            "MediaType": "Audio",
            "IsPublic": is_public,
        }
        pl = self._req("POST", "/Playlists", body=body)
        pl_id = pl["Id"]
        for i in range(100, len(ids), 100):
            self._req("POST", f"/Playlists/{pl_id}/Items",
                      {"ids": ",".join(ids[i:i+100]), "userId": user_id})
        return pl_id

    def add_to_playlist(self, playlist_id, ids, user_id):
        if not ids:
            return
        for i in range(0, len(ids), 100):
            self._req("POST", f"/Playlists/{playlist_id}/Items",
                      {"ids": ",".join(ids[i:i+100]), "userId": user_id})

    def get_playlist_items(self, playlist_id, user_id):
        res = self._req("GET", f"/Playlists/{playlist_id}/Items",
                        {"UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

    def library_audio_paths(self, user_id):
        mapping = {}
        start = 0
        while True:
            res = self._req("GET", "/Items", {
                "Recursive": "true",
                "IncludeItemTypes": "Audio",
                "Fields": "Path",
                "UserId": user_id,
                "StartIndex": start,
                "Limit": 2000,
            })
            items = (res or {}).get("Items", [])
            for it in items:
                if it.get("Path"):
                    mapping[it["Path"]] = it["Id"]
            start += len(items)
            if not items or start >= (res or {}).get("TotalRecordCount", 0):
                return mapping

    def is_scan_running(self):
        try:
            tasks = self._req("GET", "/ScheduledTasks", timeout=10) or []
            for t in tasks:
                key = (t.get("Key") or "").lower()
                cat = (t.get("Category") or "").lower()
                state = t.get("State") or ""
                if (key == "refreshlibrary" or "library" in cat) and state in ("Running", "Cancelling"):
                    return True
            return False
        except Exception:
            return False

    def trigger_library_scan(self):
        try:
            self._req("POST", "/Library/Refresh", timeout=15)
            return True
        except Exception:
            return False

    def scan_progress(self):
        try:
            tasks = self._req("GET", "/ScheduledTasks", timeout=10) or []
            for t in tasks:
                key = (t.get("Key") or "").lower()
                cat = (t.get("Category") or "").lower()
                state = t.get("State") or ""
                if (key == "refreshlibrary" or "library" in cat) and state in ("Running", "Cancelling"):
                    return True, t.get("CurrentProgressPercentage"), t.get("Name", "")
            return False, None, ""
        except Exception:
            return False, None, ""

class JellyfinScanService:
    def __init__(self, client, log=print):
        self.client = client
        self.log = log
        self._lock = threading.Lock()
        self._scan_in_progress = False

    def scan_and_wait(self, timeout=300):
        with self._lock:
            if self._scan_in_progress:
                self.log("ℹ Scan läuft bereits")
            if self.client.is_scan_running():
                self.log("ℹ Library-Scan läuft — warte…")
            else:
                if not self.client.trigger_library_scan():
                    self.log("✗ Scan konnte nicht gestartet werden")
                    return False
                self.log("→ Library-Scan gestartet")
                time.sleep(1.5)
            self._scan_in_progress = True
        start = time.time()
        last = 0
        while time.time() - start < timeout:
            time.sleep(2)
            running, pct, name = self.client.scan_progress()
            if not running:
                self.log(f"✓ Scan fertig ({time.time()-start:.0f}s)")
                with self._lock:
                    self._scan_in_progress = False
                return True
            if time.time() - last > 15:
                if pct is not None:
                    self.log(f"⏳ Scan: {pct:.0f}%")
                else:
                    self.log(f"⏳ Scan läuft")
                last = time.time()
        self.log(f"⚠ Scan-Timeout")
        with self._lock:
            self._scan_in_progress = False
        return False

# ============================================================
# M3U8 Matching
# ============================================================
def segments(path):
    p = path.replace("\\", "/").lower()
    segs = [s for s in p.split("/") if s and s not in (".", "..")]
    if segs and re.fullmatch(r"[a-z]:", segs[0]):
        segs = segs[1:]
    return segs

def read_m3u(path):
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except Exception:
        return []
    return [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]

def build_jellyfin_index(lib):
    by_full = {}
    by_name = {}
    for p, iid in lib.items():
        segs = segments(p)
        if not segs:
            continue
        by_full.setdefault("/".join(segs), iid)
        by_name.setdefault(segs[-1], []).append((segs, iid))
    return by_full, by_name

def common_suffix(a, b):
    n = 0
    while n < min(len(a), len(b)) and a[-1-n] == b[-1-n]:
        n += 1
    return n

def find_jellyfin_match(line, index):
    by_full, by_name = index
    segs = segments(line)
    if not segs:
        return None
    key = "/".join(segs)
    if key in by_full:
        return by_full[key]
    candidates = by_name.get(segs[-1])
    if not candidates:
        return None
    best = 0
    best_id = None
    tie = False
    for c_segs, c_id in candidates:
        n = common_suffix(segs, c_segs)
        if n > best:
            best = n
            best_id = c_id
            tie = False
        elif n == best and n > 0:
            tie = True
    required = min(2, len(segs))
    if not tie and best >= required and (best >= 2 or len(candidates) == 1):
        return best_id
    if len(candidates) == 1:
        return candidates[0][1]
    return None

# ============================================================
# Config
# ============================================================
DEFAULT_USER_SETTINGS = {
    "on_track_removed": "keep_local",
    "jellyfin_playlist_on_removed": "keep",  # keep | remove
}

def new_source(service, type_, label, url="", account="default",
               auto=False, from_profile=None, jellyfin_name=None):
    return {
        "id": str(uuid.uuid4())[:8],
        "service": service,
        "type": type_,
        "label": label,
        "url": url,
        "account": account,
        "active": True,
        "auto": auto,
        "from_profile": from_profile,
        "jellyfin_name": jellyfin_name,
        "last_tracks": [],
    }

def new_user(name, folder_name=None, jellyfin_user=None):
    return {
        "name": name,
        "folder_name": folder_name or name,
        "jellyfin_user": jellyfin_user,
        "accounts": {"spotify": [], "apple": []},
        "sources": [],
        "settings": dict(DEFAULT_USER_SETTINGS),
    }

class Config:
    def __init__(self):
        self.data = {
            "users": {},
            "settings": {
                "music_root": str(DATA_DIR / "library"),
                "jellyfin_url": "",
                "jellyfin_api_key": "",
                "sammel_user": "_archive",
                "cron_minutes": 5,
                "scan_timeout": 300,
                "default_format": "mp3",
                "manual_file_action": "keep",
                "admin_jellyfin_users": [],
            },
        }
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text("utf-8"))
                self.data.update(loaded)
                self.data.setdefault("settings", {})
                self._migrate()
            except Exception:
                pass

    def _migrate(self):
        s = self.data["settings"]
        s.setdefault("music_root", str(DATA_DIR / "library"))
        s.setdefault("jellyfin_url", "")
        s.setdefault("jellyfin_api_key", "")
        s.setdefault("sammel_user", "_archive")
        s.setdefault("cron_minutes", 5)
        s.setdefault("scan_timeout", 300)
        s.setdefault("default_format", "mp3")
        s.setdefault("manual_file_action", "keep")
        s.setdefault("admin_jellyfin_users", [])
        for old in ("playlist_root", "jellyfin_user_map",
                    "on_track_removed_file", "on_track_removed_from_local_playlist",
                    "on_track_removed_from_jellyfin_playlist",
                    "jellyfin_after_scan", "scan_per_download",
                    "opt_mediathek", "opt_playlists", "opt_check",
                    "on_track_removed", "scan_after_download"):
            s.pop(old, None)
        for uname, u in self.data.get("users", {}).items():
            u.setdefault("folder_name", uname)
            u.setdefault("jellyfin_user", None)
            u.setdefault("sources", [])
            u.setdefault("settings", dict(DEFAULT_USER_SETTINGS))
            for k, v in DEFAULT_USER_SETTINGS.items():
                u["settings"].setdefault(k, v)
            for src in u["sources"]:
                src.setdefault("jellyfin_name", None)
                src.setdefault("last_tracks", [])

    def save(self):
        try:
            CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e:
            print(f"Warnung beim Speichern: {e}")

    @property
    def users(self):
        return self.data["users"]

    @property
    def settings(self):
        return self.data["settings"]

    def get_user(self, name):
        return self.users.get(name)

    def add_user(self, name, folder_name=None, jellyfin_user=None):
        if name not in self.users:
            self.users[name] = new_user(name, folder_name, jellyfin_user)
            self.save()
        return self.users[name]

    def remove_user(self, name):
        if name in self.users:
            del self.users[name]
            self.save()
            return True
        return False

    def update_user_settings(self, name, **kwargs):
        u = self.get_user(name)
        if not u:
            return
        u["settings"].update(kwargs)
        self.save()

    def add_account(self, user, service, label, value):
        u = self.add_user(user)
        for acc in u["accounts"].get(service, []):
            if acc["label"] == label:
                acc["token" if service == "apple" else "cookies"] = value
                self.save()
                return
        acc = {"label": label}
        acc["token" if service == "apple" else "cookies"] = value
        u["accounts"].setdefault(service, []).append(acc)
        self.save()

    def account_value(self, user, service, label):
        u = self.get_user(user)
        if not u:
            return ""
        for acc in u["accounts"].get(service, []):
            if acc["label"] == label:
                return acc.get("token" if service == "apple" else "cookies", "")
        return ""

    def add_source(self, user, service, type_, label, url="",
                   account="default", auto=False, from_profile=None,
                   jellyfin_name=None):
        u = self.add_user(user)
        for s in u["sources"]:
            if (s["service"] == service and s["type"] == type_
                    and s["url"] == url and s["label"] == label):
                return s
        src = new_source(service, type_, label, url, account, auto,
                         from_profile, jellyfin_name)
        u["sources"].append(src)
        self.save()
        return src

    def music_root(self):
        return Path(self.settings["music_root"])

    def user_dir(self, user_name):
        u = self.get_user(user_name)
        folder = u.get("folder_name", user_name) if u else user_name
        return self.music_root() / sanitize(folder)

    def songs_dir(self, user_name):
        return self.user_dir(user_name) / "songs"

    def playlists_dir(self, user_name):
        return self.user_dir(user_name) / "playlists"

    def state_file(self, user_name):
        return self.user_dir(user_name) / "state.json"

# ============================================================
# Profile Discovery
# ============================================================
def fetch_profile_playlists(service, url):
    if service == "spotify":
        m = re.search(r"/user/([^/?#]+)", url)
        if not m:
            return None, "Profil-URL ungültig"
        try:
            req = urllib.request.Request(f"https://open.spotify.com/user/{m.group(1)}",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                html = r.read().decode("utf-8", errors="replace")
            ids = re.findall(r"/playlist/([a-zA-Z0-9]+)", html)
            seen = set()
            out = []
            for pid in ids:
                if pid in seen:
                    continue
                seen.add(pid)
                purl = f"https://open.spotify.com/playlist/{pid}"
                name = f"Playlist-{pid}"
                try:
                    req2 = urllib.request.Request(purl, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req2, timeout=10) as r2:
                        h2 = r2.read().decode("utf-8", errors="replace")
                    mm = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', h2)
                    if mm:
                        name = mm.group(1)
                except Exception:
                    pass
                out.append((name, purl))
            return out, None
        except Exception as e:
            return None, str(e)
    return [], None

# ============================================================
# Queue (Todos)
# ============================================================
class Queue:
    """Todos die sich aus State ergeben. Läuft im Hintergrund."""
    def __init__(self, cfg, on_update=None, on_log=None):
        self.cfg = cfg
        self.tasks = []
        self.current = None
        self.lock = threading.Lock()
        self.running = False
        self.on_update = on_update or (lambda: None)
        self.on_log = on_log or (lambda msg: None)
        self.finished = False

    def log(self, msg):
        self.on_log(msg)

    def build_tasks(self, user_names=None):
        """Baut Todos aus aktuellem State."""
        tasks = []
        users = ([self.cfg.get_user(n) for n in user_names]
                 if user_names else list(self.cfg.users.values()))
        users = [u for u in users if u]

        for u in users:
            uname = u["name"]
            # Jellyfin discovery wenn Jellyfin-User verknüpft
            if u.get("jellyfin_user") and self.cfg.settings.get("jellyfin_url"):
                tasks.append({"kind": "jellyfin_discover", "user": uname,
                              "label": f"🎬 Jellyfin-Playlists entdecken ({uname})"})
            # Profile discovery
            for src in u["sources"]:
                if src["type"] == "profile" and src.get("active", True):
                    tasks.append({"kind": "profile_discover", "user": uname,
                                  "src_id": src["id"],
                                  "label": f"🔍 Profil scannen ({src['label']})"})
            # Sources prüfen + ggf. laden
            for src in u["sources"]:
                if src["type"] == "profile" or not src.get("active", True):
                    continue
                tasks.append({"kind": "source_sync", "user": uname,
                              "src_id": src["id"],
                              "label": f"⬇ {src['label']} ({src['service']})"})
            # M3U8 + State
            tasks.append({"kind": "m3u8", "user": uname,
                          "label": f"📝 M3U8 ({uname})"})
            tasks.append({"kind": "jellyfin_sync", "user": uname,
                          "label": f"🎬 Jellyfin-Sync ({uname})"})
            tasks.append({"kind": "state", "user": uname,
                          "label": f"📊 State ({uname})"})
        return tasks

    def run(self, user_names=None):
        """Startet Queue im Hintergrund."""
        if self.running:
            self.log("ℹ Queue läuft bereits")
            return
        tasks = self.build_tasks(user_names)
        if not tasks:
            self.log("ℹ Nichts zu tun")
            return
        self.tasks = [{"task": t, "status": "pending"} for t in tasks]
        self.running = True
        self.finished = False
        self.on_update()
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        try:
            for entry in self.tasks:
                if not self.running:
                    break
                entry["status"] = "running"
                self.current = entry
                self.on_update()
                try:
                    self._execute(entry["task"])
                    entry["status"] = "done"
                except Exception as e:
                    entry["status"] = "failed"
                    entry["error"] = str(e)
                    self.log(f"✗ {entry['task']['label']}: {e}")
                self.on_update()
        finally:
            self.running = False
            self.current = None
            self.finished = True
            self.on_update()

    def _execute(self, task):
        kind = task["kind"]
        user = task["user"]
        if kind == "jellyfin_discover":
            discover_jellyfin_playlists(self.cfg, user, self.log)
        elif kind == "profile_discover":
            discover_profile_by_id(self.cfg, user, task["src_id"], self.log)
        elif kind == "source_sync":
            sync_source(self.cfg, user, task["src_id"], self.log)
        elif kind == "m3u8":
            write_user_m3u8s(self.cfg, user, self.log)
        elif kind == "jellyfin_sync":
            jellyfin_sync_user(self.cfg, user, self.log)
        elif kind == "state":
            compute_and_save_state(self.cfg, user, self.log)
        elif kind == "user_init":
            init_user_files(self.cfg, user, task.get("mode", "all_files"), self.log)

    def stop(self):
        self.running = False

# ============================================================
# Discovery + Sync
# ============================================================
def discover_jellyfin_playlists(cfg, user_name, log=print):
    u = cfg.get_user(user_name)
    if not u:
        return 0
    jf_name = u.get("jellyfin_user")
    if not jf_name:
        return 0
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        return 0
    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user:
            return 0
        pls = client.list_playlists(jf_user["Id"])
        existing = {s.get("jellyfin_name") or s["label"]
                    for s in u["sources"] if s["service"] == "jellyfin"}
        added = 0
        for pl in pls:
            if pl["Name"] in existing:
                continue
            cfg.add_source(user_name, "jellyfin", "jellyfin_playlist",
                           pl["Name"], "", "default", jellyfin_name=pl["Name"])
            added += 1
        if added:
            cfg.save()
            log(f"✓ {added} Jellyfin-Playlist(s) erkannt")
        return added
    except Exception as e:
        log(f"⚠ Jellyfin-Discovery: {e}")
        return 0

def discover_profile_by_id(cfg, user_name, source_id, log=print):
    u = cfg.get_user(user_name)
    if not u:
        return 0
    src = next((s for s in u["sources"] if s["id"] == source_id), None)
    if not src or src["type"] != "profile":
        return 0
    result, err = fetch_profile_playlists(src["service"], src["url"])
    if result is None:
        log(f"⚠ Profil '{src['label']}': {err}")
        return 0
    if not result:
        log(f"ℹ Keine öffentlichen Playlists für '{src['label']}'")
        return 0
    added = 0
    for name, url in result:
        if any(s["url"] == url for s in u["sources"]):
            continue
        new_src = new_source(src["service"], "playlist", name, url,
                             src["account"], auto=True, from_profile=source_id)
        u["sources"].append(new_src)
        added += 1
    if added:
        cfg.save()
    log(f"✓ {added} Playlist(s) aus '{src['label']}' erkannt")
    return added

def build_file_index(songs_dir):
    idx = {}
    for f in scan_audio(songs_dir):
        artist, _, _, title = extract_meta(f)
        idx.setdefault(normalize(f"{artist} - {title}"), f)
        idx.setdefault(normalize(title), f)
        idx.setdefault(normalize(f.stem), f)
    return idx

def find_file_for_title(idx, title):
    hit = idx.get(normalize(title))
    if hit:
        return hit
    hit = idx.get(normalize(title_only(title)))
    if hit:
        return hit
    return None

def get_jellyfin_playlist_tracks(cfg, user_name, src, log=print):
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        return []
    u = cfg.get_user(user_name)
    jf_name = (u or {}).get("jellyfin_user")
    if not jf_name:
        return []
    jf_pl_name = src.get("jellyfin_name") or src["label"]
    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user:
            return []
        pl = client.find_playlist(jf_user["Id"], jf_pl_name)
        if not pl:
            return []
        items = client.get_playlist_items(pl["Id"], jf_user["Id"])
        titles = []
        for it in items:
            name = it.get("Name", "")
            artists = it.get("Artists") or []
            if artists:
                titles.append(f"{artists[0]} - {name}")
            elif name:
                titles.append(name)
        return titles
    except Exception as e:
        log(f"⚠ Jellyfin-Playlist '{jf_pl_name}': {e}")
        return []

def sync_source(cfg, user_name, source_id, log=print):
    """Synchronisiert eine Source: Tracks holen, fehlende laden, Removals."""
    u = cfg.get_user(user_name)
    if not u:
        return
    src = next((s for s in u["sources"] if s["id"] == source_id), None)
    if not src or src["type"] == "profile":
        return
    if not src.get("active", True):
        return

    # Track-Liste holen
    if src["service"] == "jellyfin":
        titles = get_jellyfin_playlist_tracks(cfg, user_name, src, log)
    elif src["service"] == "apple" and not cfg.account_value(user_name, "apple", src["account"]):
        titles = None
    else:
        ck = (cfg.account_value(user_name, "spotify", src["account"])
              if src["service"] == "spotify" else "")
        titles, err = list_tracks(src["service"], src["url"], ck)
        if titles is None:
            log(f"⚠ '{src['label']}': {err}")

    if titles is None:
        return

    # Removals prüfen (alte last_tracks vs. neue)
    old = set(src.get("last_tracks", []))
    new = set(titles)
    removed = list(old - new)

    songs_dir = cfg.songs_dir(user_name)
    songs_dir.mkdir(parents=True, exist_ok=True)

    # Index
    idx = build_file_index(songs_dir)

    # Removals behandeln
    if removed:
        log(f"  '{src['label']}': {len(removed)} entfernt")
        files_to_remove = []
        for t in removed:
            hit = find_file_for_title(idx, t)
            if hit:
                files_to_remove.append(hit)
        if files_to_remove:
            apply_removal(cfg, user_name, files_to_remove, log)

    # Fehlende Tracks laden
    idx = build_file_index(songs_dir)  # neu scannen
    missing = []
    for t in titles:
        if not find_file_for_title(idx, t):
            missing.append(t)

    if missing and src["service"] != "jellyfin":
        log(f"  '{src['label']}': {len(missing)} fehlend — lade…")
        download_for_source(cfg, user_name, src, log)

    src["last_tracks"] = list(titles)
    cfg.save()

def apply_removal(cfg, user_name, files, log=print):
    """Behandelt entfernte Files gemäß User-Setting."""
    if not files:
        return
    u = cfg.get_user(user_name)
    if not u:
        return
    action = u["settings"].get("on_track_removed", "keep_local")

    if action == "keep_local":
        for f in files:
            write_vaultune_tag(f, TAG_LOCAL)
        log(f"  ℹ {len(files)} Datei(en) bleiben als local_only")
    elif action == "delete":
        for f in files:
            try:
                f.unlink()
                log(f"  🗑 {f.name}")
            except Exception as e:
                log(f"  ✗ {e}")
    elif action == "move_to_sammel":
        sammel_name = cfg.settings.get("sammel_user", "_archive")
        if not cfg.get_user(sammel_name):
            cfg.add_user(sammel_name, folder_name=sammel_name, jellyfin_user=None)
            log(f"  ℹ Sammel-Nutzer '{sammel_name}' angelegt")
        sammel_songs = cfg.songs_dir(sammel_name)
        sammel_songs.mkdir(parents=True, exist_ok=True)
        for f in files:
            dest = picard_naming_path(f, sammel_songs)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                try:
                    f.unlink()
                except Exception:
                    pass
                continue
            try:
                shutil.move(str(f), str(dest))
                write_vaultune_tag(dest, TAG_LOCAL)
                log(f"  → {f.name} → {sammel_name}")
            except Exception as e:
                log(f"  ✗ {e}")

def download_for_source(cfg, user_name, src, log=print):
    """Lädt fehlende Tracks via DownloadManager, sortiert sie ein."""
    songs_dir = cfg.songs_dir(user_name)
    songs_dir.mkdir(parents=True, exist_ok=True)

    task = Task(
        user=user_name,
        service=src["service"],
        kind="mediathek" if src["type"] == "mediathek" else "playlist",
        name=src["label"],
        url=src["url"],
        account_label=src["account"],
        fmt="aac" if src["service"] == "apple" else cfg.settings.get("default_format", "mp3"),
    )
    mgr = DownloadManager(cfg,
                          on_log=lambda t, l: log(f"[{t.name}] {l}"),
                          on_done=lambda t: log(f"  ✓ {t.name}: {t.status} ({t.actual}/{t.expected})"))
    mgr.add_task(task)
    mgr.wait_all()

    moved = 0
    if task.out_dir.exists():
        for f in scan_audio(task.out_dir):
            dest = picard_naming_path(f, songs_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                try:
                    f.unlink()
                except Exception:
                    pass
                continue
            try:
                shutil.move(str(f), str(dest))
                write_vaultune_tag(dest, TAG_VAULTUNE)
                moved += 1
            except Exception as e:
                log(f"✗ {e}")
        try:
            shutil.rmtree(task.out_dir)
        except Exception:
            pass
    if moved:
        log(f"  ✓ {moved} Datei(en) einsortiert")

def write_user_m3u8s(cfg, user_name, log=print):
    """Schreibt M3U8 pro Source-Label + Lokal.m3u8."""
    u = cfg.get_user(user_name)
    if not u:
        return
    songs_dir = cfg.songs_dir(user_name)
    playlists_dir = cfg.playlists_dir(user_name)
    playlists_dir.mkdir(parents=True, exist_ok=True)
    idx = build_file_index(songs_dir)

    # Pro Label
    by_label = {}
    for src in u["sources"]:
        if src["type"] == "profile" or not src.get("active", True):
            continue
        if src["service"] == "jellyfin":
            continue
        by_label.setdefault(src["label"], []).append(src)

    for label, sources in by_label.items():
        all_titles = []
        for src in sources:
            all_titles.extend(src.get("last_tracks", []))
        matched = []
        seen = set()
        for t in all_titles:
            hit = find_file_for_title(idx, t)
            if hit and str(hit) not in seen:
                matched.append(hit)
                seen.add(str(hit))
        if matched:
            m3u_path = playlists_dir / f"{sanitize(label)}.m3u8"
            write_m3u8(matched, m3u_path, base=playlists_dir)
            log(f"  ✓ {sanitize(label)}.m3u8 ({len(matched)}/{len(all_titles)})")

    # Lokal.m3u8 = alle Files mit local_only Tag
    local_files = []
    for f in scan_audio(songs_dir):
        tag = read_vaultune_tag(f)
        if tag and tag["origin"] == TAG_LOCAL:
            local_files.append(f)
    if local_files:
        write_m3u8(local_files, playlists_dir / f"{LOCAL_PLAYLIST}.m3u8",
                   base=playlists_dir)
        log(f"  ✓ {LOCAL_PLAYLIST}.m3u8 ({len(local_files)})")

def jellyfin_sync_user(cfg, user_name, log=print):
    """Jellyfin-Playlists append-only aktualisieren."""
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        return
    u = cfg.get_user(user_name)
    if not u:
        return
    jf_name = u.get("jellyfin_user")
    if not jf_name:
        return
    try:
        client = JellyfinClient(url, key)
        JellyfinScanService(client, log).scan_and_wait(
            timeout=int(cfg.settings.get("scan_timeout", 300)))
        jf_user = client.find_user(jf_name)
        if not jf_user:
            log(f"✗ Jellyfin-User '{jf_name}' nicht gefunden")
            return
        user_id = jf_user["Id"]
        play_dir = cfg.playlists_dir(user_name)
        if not play_dir.exists():
            return

        lib = client.library_audio_paths(user_id)
        if not lib:
            log("ℹ Jellyfin-Library leer")
            return
        index = build_jellyfin_index(lib)

        for m3u in sorted(play_dir.glob("*.m3u8")):
            pl_name = m3u.stem
            tracks = read_m3u(m3u)
            if not tracks:
                continue
            # Match Tracks zu Jellyfin-IDs
            target_ids = []
            for line in tracks:
                hit = find_jellyfin_match(line, index)
                if hit:
                    target_ids.append(hit)

            existing = client.find_playlist(user_id, pl_name)
            if not existing:
                if target_ids:
                    client.create_playlist(user_id, pl_name, target_ids,
                                           is_public=False)
                    log(f"  ✓ '{pl_name}' erstellt ({len(target_ids)} Tracks)")
            else:
                # Append-only: nur neue hinzufügen
                current_items = client.get_playlist_items(existing["Id"], user_id)
                current_ids = {it["Id"] for it in current_items}
                new_ids = [i for i in target_ids if i not in current_ids]
                if new_ids:
                    client.add_to_playlist(existing["Id"], new_ids, user_id)
                    log(f"  ✓ '{pl_name}': +{len(new_ids)} neu")
                else:
                    log(f"  ✓ '{pl_name}': aktuell")
    except Exception as e:
        log(f"✗ Jellyfin-Sync: {e}")

def compute_and_save_state(cfg, user_name, log=print):
    """Berechnet Live-Status für GUI/CLI."""
    u = cfg.get_user(user_name)
    if not u:
        return {"last_sync": 0, "sources": {}, "local_only": []}

    songs_dir = cfg.songs_dir(user_name)
    idx = build_file_index(songs_dir)
    state = {"last_sync": time.time(), "sources": {}, "local_only": []}
    in_any_source = set()

    for src in u["sources"]:
        if src["type"] == "profile" or not src.get("active", True):
            continue
        titles = src.get("last_tracks", [])
        if not titles and src["service"] != "jellyfin":
            continue
        loaded = 0
        missing = []
        for t in titles:
            hit = find_file_for_title(idx, t)
            if hit:
                loaded += 1
                in_any_source.add(str(hit))
            else:
                missing.append({"title": t})
        status = "ok" if not missing else "partial"
        state["sources"][src["id"]] = {
            "label": src["label"],
            "service": src["service"],
            "type": src["type"],
            "in_source": len(titles),
            "loaded": loaded,
            "missing": missing,
            "status": status,
        }

    # local_only = files mit local_only-Tag oder ohne Tag
    seen_paths = set()
    for f in scan_audio(songs_dir):
        p_str = str(f)
        if p_str in seen_paths:
            continue
        seen_paths.add(p_str)
        tag = read_vaultune_tag(f)
        origin = tag["origin"] if tag else "untagged"
        if p_str in in_any_source and origin == TAG_VAULTUNE:
            continue
        if origin == TAG_LOCAL or origin == "untagged":
            state["local_only"].append({"title": f.stem, "path": p_str, "tag": origin})

    try:
        cfg.state_file(user_name).parent.mkdir(parents=True, exist_ok=True)
        cfg.state_file(user_name).write_text(json.dumps(state, indent=2), "utf-8")
    except Exception as e:
        log(f"⚠ State speichern: {e}")
    return state

def load_user_state(cfg, user_name):
    p = cfg.state_file(user_name)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return None

# ============================================================
# User Init (bei Anlegen / erstem Sync)
# ============================================================
def init_user_files(cfg, user_name, mode="all_files", log=print):
    """Initialisiert einen Nutzer: Files scannen, taggen, Local-Playlist.

    mode:
      all_files    — alle vorhandenen Files werden local_only (bleiben)
      on_playlist  — nur Files die zu existierenden Playlists passen bleiben,
                     andere werden gelöscht
    """
    u = cfg.get_user(user_name)
    if not u:
        return
    songs_dir = cfg.songs_dir(user_name)
    songs_dir.mkdir(parents=True, exist_ok=True)
    cfg.playlists_dir(user_name).mkdir(parents=True, exist_ok=True)

    # Jellyfin-Playlists discoveren
    jf_playlists = []
    if u.get("jellyfin_user") and cfg.settings.get("jellyfin_url"):
        discover_jellyfin_playlists(cfg, user_name, log)
        jf_playlists = [s for s in u["sources"] if s["service"] == "jellyfin"]

    all_files = scan_audio(songs_dir)
    if not all_files:
        log(f"ℹ Keine Files in {songs_dir}")
        return

    if mode == "all_files":
        for f in all_files:
            tag = read_vaultune_tag(f)
            if not tag:
                write_vaultune_tag(f, TAG_LOCAL)
        log(f"✓ {len(all_files)} Datei(en) als local_only getaggt")
    elif mode == "on_playlist":
        # Tracks aus Jellyfin Playlists sammeln
        jf_titles = set()
        for src in jf_playlists:
            titles = get_jellyfin_playlist_tracks(cfg, user_name, src, log)
            src["last_tracks"] = list(titles)
            for t in titles:
                jf_titles.add(normalize(t))
                jf_titles.add(normalize(title_only(t)))

        idx = build_file_index(songs_dir)
        kept = 0
        deleted = 0
        for f in all_files:
            artist, _, _, title = extract_meta(f)
            matches = (
                normalize(f"{artist} - {title}") in jf_titles
                or normalize(title) in jf_titles
                or normalize(f.stem) in jf_titles
            )
            if matches:
                write_vaultune_tag(f, TAG_LOCAL)
                kept += 1
            else:
                try:
                    f.unlink()
                    deleted += 1
                except Exception:
                    pass
        log(f"✓ {kept} Datei(en) aus Playlists behalten, {deleted} gelöscht")

    write_user_m3u8s(cfg, user_name, log)
    compute_and_save_state(cfg, user_name, log)

# ============================================================
# Download Manager
# ============================================================
class Task:
    def __init__(self, user, service, kind, name, url, account_label="", fmt="mp3"):
        self.id = str(uuid.uuid4())[:8]
        self.user = user
        self.service = service
        self.kind = kind
        self.name = name
        self.url = url
        self.account_label = account_label
        self.format = fmt
        self.status = "queued"
        self.log = []
        self.expected = None
        self.actual = 0
        self.error = None
        self.token = ""
        self.cookies = ""
        self.out_dir = TMP_DIR / f"job_{self.id}"
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def resolve(self, cfg):
        if self.service == "apple":
            self.token = cfg.account_value(self.user, "apple", self.account_label)
        elif self.service == "spotify":
            self.cookies = cfg.account_value(self.user, "spotify", self.account_label)

class DownloadManager:
    def __init__(self, cfg, on_log=None, on_done=None):
        self.cfg = cfg
        self.tasks = []
        self.current = None
        self.proc = None
        self.lock = threading.Lock()
        self.on_log = on_log or (lambda t, l: None)
        self.on_done = on_done or (lambda t: None)

    def add_task(self, t):
        t.resolve(self.cfg)
        with self.lock:
            self.tasks.append(t)
        self._schedule()

    def _schedule(self):
        with self.lock:
            if self.current:
                return
            for t in self.tasks:
                if t.status == "queued":
                    self._start(t)
                    return

    def _start(self, t):
        self.current = t
        t.status = "running"
        t.log = []
        t.expected = None
        t.actual = 0
        t.error = None
        threading.Thread(target=self._worker, args=(t,), daemon=True).start()

    def _worker(self, t):
        try:
            if t.service == "apple":
                if not t.token:
                    self._run_ytdlp(t)
                else:
                    self._run_apple(t)
            elif t.service == "spotify":
                self._run_spotdl(t)
            elif t.service in ("youtube", "soundcloud"):
                self._run_ytdlp(t)
            else:
                raise ValueError(f"Unbekannter Service: {t.service}")

            if t.service != "apple" or t.token:
                titles, _ = list_tracks(t.service, t.url, t.cookies)
                if titles is not None:
                    t.expected = len(titles)
            files = scan_audio(t.out_dir)
            t.actual = len(files)
            if t.status != "stopped":
                if t.expected is not None:
                    t.status = "done" if t.actual >= t.expected else "partial"
                else:
                    t.status = "done" if t.actual > 0 else "failed"
                    if t.status == "failed" and not t.error:
                        t.error = "Keine Dateien geladen"
        except Exception as e:
            t.status = "failed"
            t.error = str(e)
            self._log(t, f"✗ {e}")
        finally:
            self.current = None
            self.proc = None
            self.on_done(t)
            self._schedule()

    def _log(self, t, line):
        t.log.append(line)
        if len(t.log) > 2000:
            t.log = t.log[-2000:]
        self.on_log(t, line)

    def _run_proc(self, t, cmd):
        self._log(t, f"$ {' '.join(cmd)}")
        try:
            proc = hidden_popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                bufsize=1,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        except FileNotFoundError:
            t.error = f"Tool nicht gefunden: {cmd[0]}"
            return
        self.proc = proc
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line:
                self._log(t, line)
        proc.wait()

    def _run_ytdlp(self, t):
        cmd = ["yt-dlp", "-x", "--audio-format", t.format, "--audio-quality", "0",
               "-o", f"{t.out_dir}/%(title)s.%(ext)s", t.url]
        self._run_proc(t, cmd)

    def _run_spotdl(self, t):
        cmd = ["spotdl", "download", t.url, "--output", str(t.out_dir),
               "--format", t.format]
        ck = None
        if t.cookies:
            ck = TMP_DIR / f"{t.id}_ck.txt"
            ck.write_text(t.cookies, "utf-8")
            cmd += ["--cookie-file", str(ck)]
        try:
            self._run_proc(t, cmd)
        finally:
            if ck:
                ck.unlink(missing_ok=True)
            for f in TMP_DIR.glob(f"{t.id}_*"):
                f.unlink(missing_ok=True)

    def _run_apple(self, t):
        gamdl_conf = Path.home() / ".gamdl" / "config.yml"
        backup = gamdl_conf.read_text("utf-8") if gamdl_conf.exists() else None
        gamdl_conf.parent.mkdir(parents=True, exist_ok=True)
        lines = ["auth:", "  mode: media-user-token",
                 f"  media_user_token: '{t.token}'"]
        lines += ["download:", "  song_codec_priority:", f"    - {t.format}",
                  "output:", f"  directory: '{t.out_dir.as_posix()}'",
                  "  save_playlist: true"]
        gamdl_conf.write_text("\n".join(lines) + "\n", "utf-8")
        try:
            cmd = ["gamdl", t.url] if t.url else ["gamdl", "--use-library"]
            self._run_proc(t, cmd)
        finally:
            if backup is not None:
                gamdl_conf.write_text(backup, "utf-8")
            else:
                gamdl_conf.unlink(missing_ok=True)

    def wait_all(self):
        while True:
            with self.lock:
                if not self.current and not any(t.status == "queued" for t in self.tasks):
                    break
            time.sleep(0.2)

# ============================================================
# CLI Setup
# ============================================================
def needs_setup(cfg):
    return (not cfg.settings.get("music_root")
            or not Path(cfg.settings["music_root"]).exists())

def ask(prompt, default="", valid=None):
    while True:
        suffix = f" [{default}]" if default else ""
        try:
            ans = input(f"  {prompt}{suffix}: ").strip()
        except EOFError:
            return default
        if not ans:
            ans = default
        if valid and ans not in valid:
            print(f"    ✗ Ungültig")
            continue
        return ans

def ask_yn(prompt, default="n"):
    return ask(prompt, default, valid={"j", "n", "J", "N", "y", "Y"}).lower() in ("j", "y")

def install_tools_cli():
    print("  Prüfe Abhängigkeiten…")
    apt_packages = []
    if not has_tkinter():
        apt_packages.append("python3-tk")
    if not which("ffmpeg"):
        apt_packages.append("ffmpeg")
    if apt_packages:
        print(f"  → apt-get install: {' '.join(apt_packages)}")
        if apt_install(*apt_packages):
            print("  ✓ installiert")
    pip_missing = [p for p in ("gamdl", "spotdl", "yt-dlp") if not tool_installed(p)]
    if pip_missing:
        print(f"  → pip install: {' '.join(pip_missing)}")
        for p in pip_missing:
            rc, _, _ = run_cmd([sys.executable, "-m", "pip", "install",
                                "--upgrade", "--user", p], timeout=600)
            if rc != 0:
                rc, _, _ = run_cmd([sys.executable, "-m", "pip", "install",
                                    "--upgrade", p], timeout=600)
            print(f"  {'✓' if rc == 0 else '⚠'} {p}")

def cli_setup(cfg):
    print("=" * 64)
    print(f"  {APP_NAME} {VERSION} — Ersteinrichtung (Terminal)")
    print("=" * 64)
    print()

    print("→ Schritt 1/4: Tools installieren")
    install_tools_cli()
    print()

    print("→ Schritt 2/4: Jellyfin (optional)")
    if ask_yn("Jellyfin-Server nutzen?", "j"):
        jf_url = ask("Server-URL", "http://localhost:8096")
        jf_key = ask("API-Key", "")
        if jf_url and jf_key:
            try:
                client = JellyfinClient(jf_url, jf_key)
                users = client.list_users()
                cfg.settings["jellyfin_url"] = jf_url
                cfg.settings["jellyfin_api_key"] = jf_key
                print(f"  ✓ Verbunden — {len(users)} User")
            except Exception as e:
                print(f"  ⚠ {e}")
    print()

    print("→ Schritt 3/4: Musikordner")
    default_music = str(DATA_DIR / "library")
    music_root = ask("Musikordner", default_music)
    try:
        Path(music_root).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"  ⚠ {e}")
    cfg.settings["music_root"] = music_root
    print(f"  ✓ {music_root}")
    print(f"  Struktur: <root>/<user>/songs/ + /playlists/")
    print()

    print("→ Schritt 4/4: Cron (alle X Minuten)")
    if ask_yn("Automatischen Sync einrichten?", "j"):
        mins = ask("Intervall (Minuten)", "5")
        try:
            m = int(mins)
            if m < 1:
                raise ValueError()
            cfg.settings["cron_minutes"] = m
            line = build_cron_line(m)
            if install_cron(line):
                print(f"  ✓ Cronjob installiert (alle {m} Min)")
        except ValueError:
            print("  ⚠ Ungültig")
    print()

    cfg.save()
    print("=" * 64)
    print("  ✓ Einrichtung abgeschlossen!")
    print("  Nutzer legst du in der GUI an (Tab 'Nutzer')")
    print("=" * 64)

# ============================================================
# GUI Setup Wizard
# ============================================================
def gui_setup_wizard(parent, cfg):
    import tkinter as tk
    from tkinter import ttk, filedialog

    # -------- Tools --------
    dlg = tk.Toplevel(parent)
    dlg.title("Setup — Tools")
    dlg.geometry("520x360")
    dlg.configure(bg=BG_MAIN)
    dlg.transient(parent)
    dlg.grab_set()

    ttk.Label(dlg, text="Tools installieren",
              font=("Segoe UI", 14, "bold")).pack(pady=(20, 8))
    ttk.Label(dlg, text="Fehlende Abhängigkeiten werden installiert.",
              style="Muted.TLabel").pack(pady=(0, 12))
    status = ttk.Label(dlg, text="Bereit…", style="Muted.TLabel")
    status.pack(pady=(0, 8))
    log_text = tk.Text(dlg, height=10, font=("Consolas", 8),
                       bg="#0F172A", fg="#E2E8F0", state="disabled")
    log_text.pack(fill="both", expand=True, padx=20, pady=(0, 12))
    btn_continue = ttk.Button(dlg, text="Weiter ▶", style="Accent.TButton",
                              state="disabled")
    btn_continue.pack(pady=(0, 20))

    def append_log(msg):
        log_text.configure(state="normal")
        log_text.insert("end", msg + "\n")
        log_text.see("end")
        log_text.configure(state="disabled")

    def run_install():
        status.config(text="Prüfe…")
        apt_packages = []
        if not has_tkinter():
            apt_packages.append("python3-tk")
        if not which("ffmpeg"):
            apt_packages.append("ffmpeg")
        if apt_packages:
            append_log(f"→ apt-get install: {' '.join(apt_packages)}")
            if apt_install(*apt_packages):
                append_log("✓ apt-Pakete installiert")
            else:
                append_log("⚠ apt fehlgeschlagen")
        pip_missing = [p for p in ("gamdl", "spotdl", "yt-dlp") if not tool_installed(p)]
        if pip_missing:
            append_log(f"→ pip install: {' '.join(pip_missing)}")
            for p in pip_missing:
                append_log(f"  installiere {p}…")
                rc, _, _ = run_cmd([sys.executable, "-m", "pip", "install",
                                    "--upgrade", "--user", p], timeout=600)
                if rc != 0:
                    rc, _, _ = run_cmd([sys.executable, "-m", "pip", "install",
                                        "--upgrade", p], timeout=600)
                append_log(f"  {'✓' if rc == 0 else '⚠'} {p}")
        status.config(text="Fertig")
        parent.after(0, lambda: btn_continue.configure(state="normal"))

    parent.after(200, lambda: threading.Thread(target=run_install, daemon=True).start())
    btn_continue.configure(command=dlg.destroy)
    parent.wait_window(dlg)

    # -------- Jellyfin --------
    dlg = tk.Toplevel(parent)
    dlg.title("Setup — Jellyfin")
    dlg.geometry("520x300")
    dlg.configure(bg=BG_MAIN)
    dlg.transient(parent)
    dlg.grab_set()

    ttk.Label(dlg, text="Jellyfin (optional)",
              font=("Segoe UI", 14, "bold")).pack(pady=(20, 8))
    ttk.Label(dlg, text="Überspringen wenn kein Jellyfin genutzt wird.",
              style="Muted.TLabel").pack(pady=(0, 12))

    f = ttk.Frame(dlg)
    f.pack(fill="x", padx=20, pady=(0, 10))
    ttk.Label(f, text="Server-URL:").pack(anchor="w")
    jf_url_var = tk.StringVar(value=cfg.settings.get("jellyfin_url", "http://localhost:8096"))
    ttk.Entry(f, textvariable=jf_url_var).pack(fill="x", pady=(2, 6))
    ttk.Label(f, text="API-Key:").pack(anchor="w")
    jf_key_var = tk.StringVar(value=cfg.settings.get("jellyfin_api_key", ""))
    ttk.Entry(f, textvariable=jf_key_var, show="*").pack(fill="x", pady=(2, 6))
    test_lbl = ttk.Label(dlg, text="", style="Muted.TLabel")
    test_lbl.pack(pady=(0, 8))

    def test_jf():
        url = jf_url_var.get().strip()
        key = jf_key_var.get().strip()
        if not url or not key:
            test_lbl.config(text="Server + Key eingeben")
            return
        try:
            c = JellyfinClient(url, key)
            users = c.list_users()
            test_lbl.config(text=f"✓ Verbunden — {len(users)} User: {', '.join(u['Name'] for u in users[:6])}")
        except Exception as e:
            test_lbl.config(text=f"✗ {e}")

    def finish_jf():
        if jf_url_var.get().strip() and jf_key_var.get().strip():
            cfg.settings["jellyfin_url"] = jf_url_var.get().strip()
            cfg.settings["jellyfin_api_key"] = jf_key_var.get().strip()
        cfg.save()
        dlg.destroy()

    row = ttk.Frame(dlg)
    row.pack(fill="x", padx=20, pady=(0, 12))
    ttk.Button(row, text="🔄 Testen", command=test_jf).pack(side="left")
    ttk.Button(row, text="Überspringen", command=dlg.destroy).pack(side="right")
    ttk.Button(row, text="Weiter ▶", style="Accent.TButton",
               command=finish_jf).pack(side="right", padx=(0, 6))
    parent.wait_window(dlg)

    # -------- Music Folder --------
    dlg = tk.Toplevel(parent)
    dlg.title("Setup — Musikordner")
    dlg.geometry("520x200")
    dlg.configure(bg=BG_MAIN)
    dlg.transient(parent)
    dlg.grab_set()

    ttk.Label(dlg, text="Musikordner",
              font=("Segoe UI", 14, "bold")).pack(pady=(20, 8))
    ttk.Label(dlg, text="Struktur: <root>/<user>/songs/ + /playlists/",
              style="Muted.TLabel").pack(pady=(0, 12))

    music_var = tk.StringVar(value=cfg.settings.get("music_root", str(DATA_DIR / "library")))
    f = ttk.Frame(dlg)
    f.pack(fill="x", padx=20, pady=(0, 10))
    ttk.Entry(f, textvariable=music_var).pack(side="left", fill="x", expand=True)

    def pick_folder():
        d = filedialog.askdirectory(initialdir=music_var.get(), parent=dlg)
        if d:
            music_var.set(d)

    ttk.Button(f, text="📂", width=3, command=pick_folder).pack(side="left", padx=(4, 0))

    def finish_music():
        p = music_var.get().strip()
        if not p:
            return
        Path(p).mkdir(parents=True, exist_ok=True)
        cfg.settings["music_root"] = p
        cfg.save()
        dlg.destroy()

    ttk.Button(dlg, text="Weiter ▶", style="Accent.TButton",
               command=finish_music).pack(pady=(0, 20))
    parent.wait_window(dlg)

    # -------- Cron --------
    dlg = tk.Toplevel(parent)
    dlg.title("Setup — Cron")
    dlg.geometry("520x240")
    dlg.configure(bg=BG_MAIN)
    dlg.transient(parent)
    dlg.grab_set()

    ttk.Label(dlg, text="Automatischer Sync",
              font=("Segoe UI", 14, "bold")).pack(pady=(20, 8))
    ttk.Label(dlg, text="Empfohlen: alle 5 Minuten prüfen.",
              style="Muted.TLabel").pack(pady=(0, 12))

    cron_on_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(dlg, text="Cronjob aktivieren", variable=cron_on_var).pack(anchor="w", padx=20)

    f = ttk.Frame(dlg)
    f.pack(fill="x", padx=20, pady=(10, 10))
    ttk.Label(f, text="Alle").pack(side="left")
    cron_min_var = tk.StringVar(value=str(cfg.settings.get("cron_minutes", 5)))
    ttk.Entry(f, textvariable=cron_min_var, width=4).pack(side="left", padx=(4, 4))
    ttk.Label(f, text="Minuten").pack(side="left")

    def finish_cron():
        if cron_on_var.get():
            try:
                m = int(cron_min_var.get())
                if m < 1:
                    raise ValueError()
                cfg.settings["cron_minutes"] = m
                install_cron(build_cron_line(m))
            except ValueError:
                pass
        cfg.save()
        dlg.destroy()

    ttk.Button(dlg, text="Fertig ✓", style="Accent.TButton",
               command=finish_cron).pack(pady=(0, 20))
    parent.wait_window(dlg)

# ============================================================
# GUI Main
# ============================================================
def run_gui():
    if not has_tkinter():
        if which("apt-get"):
            print("ℹ Installiere python3-tk…")
            apt_install("python3-tk")
        if not has_tkinter():
            print("✗ Tkinter nicht verfügbar.")
            return 1
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog
    except Exception as e:
        print(f"✗ Tkinter: {e}")
        return 1

    cfg = Config()
    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION}")
    root.geometry("1240x820")
    root.configure(bg=BG_MAIN)

    s = ttk.Style()
    try:
        s.theme_use("clam")
    except tk.TclError:
        pass
    s.configure(".", font=("Segoe UI", 9), background=BG_MAIN)
    s.configure("TFrame", background=BG_MAIN)
    s.configure("TLabel", background=BG_MAIN)
    s.configure("TButton", padding=(10, 6))
    s.configure("Accent.TButton", font=("Segoe UI", 10, "bold"),
                background=ACCENT, foreground="white")
    s.map("Accent.TButton", background=[("active", "#0F766E")])
    s.configure("H1.TLabel", font=("Segoe UI", 18, "bold"))
    s.configure("Bold.TLabel", font=("Segoe UI", 9, "bold"))
    s.configure("Muted.TLabel", foreground=TEXT_MUTED)
    s.configure("Treeview", rowheight=30)

    # Erst-Setup
    if needs_setup(cfg):
        root.withdraw()
        gui_setup_wizard(root, cfg)
        root.deiconify()

    # Queue
    queue = Queue(cfg)

    # Sidebar
    side = tk.Frame(root, bg=BG_SIDE, width=210)
    side.pack(side="left", fill="y")
    side.pack_propagate(False)
    tk.Label(side, text="🎵", bg=BG_SIDE, fg="#2DD4BF",
             font=("Segoe UI Emoji", 22)).pack(pady=(20, 4))
    tk.Label(side, text=APP_NAME, bg=BG_SIDE, fg="#FFFFFF",
             font=("Segoe UI", 14, "bold")).pack()
    tk.Label(side, text=f"v{VERSION}", bg=BG_SIDE, fg="#64748B",
             font=("Segoe UI", 8)).pack(pady=(2, 20))

    content = tk.Frame(root, bg=BG_MAIN)
    content.pack(side="left", fill="both", expand=True)
    views = {}
    current_view = {"name": None}

    def show_view(name):
        if current_view["name"] == name:
            return
        for v in views.values():
            v.pack_forget()
        v = views[name]
        v.pack(fill="both", expand=True)
        current_view["name"] = name
        if name == "queue":
            refresh_queue()

    def nav_btn(key, icon, label):
        f = tk.Frame(side, bg=BG_SIDE, cursor="hand2")
        f.pack(fill="x", padx=10, pady=1)
        il = tk.Label(f, text=icon, bg=BG_SIDE, fg="#94A3B8",
                      font=("Segoe UI Emoji", 11))
        il.pack(side="left", padx=(8, 8), pady=8)
        tl = tk.Label(f, text=label, bg=BG_SIDE, fg="#CBD5E1",
                      font=("Segoe UI", 9), anchor="w")
        tl.pack(side="left", fill="x", expand=True, pady=8)

        def on_click(e):
            show_view(key)

        def on_hover(e):
            if current_view["name"] != key:
                for x in (f, il, tl):
                    x.configure(bg="#1E293B")

        def on_leave(e):
            if current_view["name"] != key:
                for x in (f, il, tl):
                    x.configure(bg=BG_SIDE)

        for w in (f, il, tl):
            w.bind("<Button-1>", on_click)
            w.bind("<Enter>", on_hover)
            w.bind("<Leave>", on_leave)

    for k, i, l in [("queue", "📋", "Queue"), ("users", "👤", "Nutzer"),
                    ("settings", "⚙", "Einstellungen")]:
        nav_btn(k, i, l)

    def _append_log(w, msg):
        w.configure(state="normal")
        w.insert("end", msg + "\n")
        w.see("end")
        w.configure(state="disabled")

    # ============ QUEUE TAB ============
    f_q = ttk.Frame(content, padding=24)
    views["queue"] = f_q

    q_top = ttk.Frame(f_q)
    q_top.pack(fill="x", pady=(0, 12))
    ttk.Label(q_top, text="Queue", style="H1.TLabel").pack(side="left")
    ttk.Button(q_top, text="🔄 Todos neu berechnen",
               command=lambda: refresh_queue()).pack(side="right")

    q_desc = ttk.Label(f_q,
        text="Todos werden automatisch aus dem aktuellen Stand abgeleitet. "
             "Klick auf '▶ Alles synchronisieren' um sie abzuarbeiten.",
        style="Muted.TLabel", wraplength=900, justify="left")
    q_desc.pack(anchor="w", pady=(0, 12))

    q_btn_row = ttk.Frame(f_q)
    q_btn_row.pack(fill="x", pady=(0, 12))
    btn_sync_now = ttk.Button(q_btn_row, text="▶ Alles synchronisieren",
                              style="Accent.TButton")
    btn_sync_now.pack(side="left")
    btn_sync_user = ttk.Button(q_btn_row, text="▶ Nur ein Nutzer…",
                               command=lambda: sync_single_user())
    btn_sync_user.pack(side="left", padx=(6, 0))

    q_status = ttk.Label(q_btn_row, text="Bereit", style="Muted.TLabel")
    q_status.pack(side="left", padx=(14, 0))

    q_tree = ttk.Treeview(f_q, columns=("status", "label"),
                          show="headings", selectmode="browse", height=12)
    q_tree.heading("status", text="Status")
    q_tree.column("status", width=90, anchor="w")
    q_tree.heading("label", text="Todo")
    q_tree.column("label", width=600, anchor="w")
    q_tree.pack(fill="both", expand=True)

    q_log = tk.Text(f_q, height=10, font=("Consolas", 9),
                    bg="#0F172A", fg="#E2E8F0", state="disabled")
    q_log.pack(fill="both", expand=True, pady=(10, 0))

    def q_log_append(msg):
        root.after(0, lambda: _append_log(q_log, msg))

    queue.on_log = q_log_append

    def queue_update_cb():
        root.after(0, refresh_queue)

    queue.on_update = queue_update_cb

    def refresh_queue():
        q_tree.delete(*q_tree.get_children())
        if queue.tasks:
            # Zeige aktuelle Tasks
            for i, entry in enumerate(queue.tasks):
                status_icon = {"pending": "⏳", "running": "▶",
                               "done": "✓", "failed": "✗"}.get(entry["status"], "?")
                q_tree.insert("", "end", iid=str(i),
                              values=(status_icon + " " + entry["status"],
                                      entry["task"]["label"]))
        else:
            # Zeige was zu tun wäre
            preview = queue.build_tasks()
            if not preview:
                q_tree.insert("", "end", iid="empty",
                              values=("✓", "Alles aktuell — nichts zu tun"))
                return
            for i, t in enumerate(preview):
                q_tree.insert("", "end", iid=f"p_{i}",
                              values=("⏳ pending", t["label"]))

        # Status Update
        if queue.running:
            q_status.config(text="⏳ Läuft…")
            btn_sync_now.configure(state="disabled", text="⏳ Läuft…")
        elif queue.finished:
            done = sum(1 for e in queue.tasks if e["status"] == "done")
            failed = sum(1 for e in queue.tasks if e["status"] == "failed")
            q_status.config(text=f"Fertig: {done} ✓ / {failed} ✗")
            btn_sync_now.configure(state="normal", text="▶ Alles synchronisieren")
        else:
            q_status.config(text="Bereit")
            btn_sync_now.configure(state="normal", text="▶ Alles synchronisieren")

    def start_full_sync():
        q_log_append("▶ Starte Sync für alle Nutzer…")
        queue.run()
        refresh_queue()

    btn_sync_now.configure(command=start_full_sync)

    def sync_single_user():
        names = list(cfg.users.keys())
        if not names:
            messagebox.showinfo("Info", "Keine Nutzer.")
            return
        dlg = tk.Toplevel(root)
        dlg.title("Nutzer wählen")
        dlg.geometry("320x180")
        dlg.configure(bg=BG_MAIN)
        dlg.transient(root)
        dlg.grab_set()
        ttk.Label(dlg, text="Welcher Nutzer?").pack(pady=(16, 8))
        pick = tk.StringVar(value=names[0])
        ttk.Combobox(dlg, textvariable=pick, values=names, state="readonly",
                     width=30).pack(padx=20)
        def run_it():
            u = pick.get().strip()
            dlg.destroy()
            if u:
                q_log_append(f"▶ Starte Sync für '{u}'…")
                queue.run([u])
                refresh_queue()
        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=20, pady=(12, 0))
        ttk.Button(row, text="Start", style="Accent.TButton",
                   command=run_it).pack(side="right")
        ttk.Button(row, text="Abbrechen", command=dlg.destroy).pack(side="right", padx=(0, 6))
        root.wait_window(dlg)

    # ============ NUTZER TAB ============
    f_u = ttk.Frame(content, padding=24)
    views["users"] = f_u

    ttk.Label(f_u, text="Nutzer", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_u, text="Jellyfin-Nutzer oder lokale Nutzer verwalten.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 12))

    users_tree = ttk.Treeview(f_u, columns=("name", "folder", "jellyfin", "sources", "removed"),
                              show="headings", selectmode="browse", height=15)
    for c, h, w in [("name", "Name", 150), ("folder", "Folder", 150),
                    ("jellyfin", "Jellyfin", 150), ("sources", "Quellen", 80),
                    ("removed", "Bei Entfernt", 120)]:
        users_tree.heading(c, text=h)
        users_tree.column(c, width=w, anchor="w")
    users_tree.pack(fill="both", expand=True)

    u_btn_row = ttk.Frame(f_u)
    u_btn_row.pack(fill="x", pady=(10, 0))
    ttk.Button(u_btn_row, text="➕ Nutzer hinzufügen",
               style="Accent.TButton",
               command=lambda: add_user_dialog()).pack(side="left")
    ttk.Button(u_btn_row, text="⚙ Verhalten bearbeiten",
               command=lambda: edit_user_settings()).pack(side="left", padx=(6, 0))
    ttk.Button(u_btn_row, text="🔗 Quellen",
               command=lambda: manage_sources()).pack(side="left", padx=(6, 0))
    ttk.Button(u_btn_row, text="🎧 Accounts",
               command=lambda: manage_accounts()).pack(side="left", padx=(6, 0))
    ttk.Button(u_btn_row, text="🗑 Entfernen",
               command=lambda: remove_user()).pack(side="left", padx=(6, 0))

    def refresh_users():
        users_tree.delete(*users_tree.get_children())
        for name, u in cfg.users.items():
            jf = u.get("jellyfin_user") or "—"
            rem = u["settings"].get("on_track_removed", "keep_local")
            rem_l = {"keep_local": "bleibt lokal",
                     "move_to_sammel": "→ Sammel",
                     "delete": "löschen"}.get(rem, rem)
            users_tree.insert("", "end", iid=name,
                              values=(name, u.get("folder_name", name),
                                      jf, len(u.get("sources", [])), rem_l))

    def _sel_user():
        sel = users_tree.selection()
        return sel[0] if sel else None

    def add_user_dialog():
        # Jellyfin-User aus Server holen
        jf_users_all = []
        jf_admin = set(cfg.settings.get("admin_jellyfin_users", []))
        if cfg.settings.get("jellyfin_url") and cfg.settings.get("jellyfin_api_key"):
            try:
                c = JellyfinClient(cfg.settings["jellyfin_url"],
                                   cfg.settings["jellyfin_api_key"])
                jf_users_all = [u["Name"] for u in c.list_users()]
            except Exception:
                jf_users_all = []

        dlg = tk.Toplevel(root)
        dlg.title("Nutzer hinzufügen")
        dlg.geometry("520x480")
        dlg.configure(bg=BG_MAIN)
        dlg.transient(root)
        dlg.grab_set()

        ttk.Label(dlg, text="Neuer Nutzer",
                  font=("Segoe UI", 13, "bold")).pack(pady=(16, 8))

        # Name
        f_name = ttk.Frame(dlg)
        f_name.pack(fill="x", padx=20, pady=(0, 6))
        ttk.Label(f_name, text="Name:", width=15).pack(side="left")
        name_var = tk.StringVar()
        ttk.Entry(f_name, textvariable=name_var).pack(side="left", fill="x", expand=True)

        # Folder
        f_folder = ttk.Frame(dlg)
        f_folder.pack(fill="x", padx=20, pady=(0, 6))
        ttk.Label(f_folder, text="Folder (Zielordner):", width=15).pack(side="left")
        folder_var = tk.StringVar()
        ttk.Entry(f_folder, textvariable=folder_var).pack(side="left", fill="x", expand=True)
        ttk.Label(dlg, text="Leer = wie Name. Kann anders sein um bestehenden Ordner zu nutzen.",
                  style="Muted.TLabel").pack(anchor="w", padx=20, pady=(0, 8))

        # Jellyfin-User (optional)
        f_jf = ttk.Frame(dlg)
        f_jf.pack(fill="x", padx=20, pady=(0, 6))
        ttk.Label(f_jf, text="Jellyfin-User:", width=15).pack(side="left")
        jf_pick = tk.StringVar(value="— keiner —")
        jf_options = ["— keiner —"] + jf_users_all
        ttk.Combobox(f_jf, textvariable=jf_pick, values=jf_options,
                     state="readonly").pack(side="left", fill="x", expand=True)

        # Warnung bei Admin
        jf_warn = ttk.Label(dlg, text="", style="Muted.TLabel",
                            wraplength=460, justify="left")
        jf_warn.pack(anchor="w", padx=20, pady=(4, 6))

        def on_jf_select(e=None):
            picked = jf_pick.get()
            if picked in jf_admin:
                jf_warn.config(
                    text=f"⚠ '{picked}' ist als Admin markiert. "
                         "Wird für Vaultune als lokaler Nutzer benutzt — "
                         "kann aber nicht als 'Sammel'-Ziel dienen.")
            else:
                jf_warn.config(text="")

        jf_pick.trace_add("write", lambda *_: on_jf_select())

        # Initial-Modus (wenn Ordner schon Files hat)
        mode_var = tk.StringVar(value="all_files")
        mode_frame = ttk.LabelFrame(dlg, text="Vorhandene Dateien",
                                     padding=10)
        mode_frame.pack(fill="x", padx=20, pady=(10, 6))
        ttk.Radiobutton(mode_frame,
                        text="Alle Files behalten (als local_only taggen)",
                        variable=mode_var, value="all_files").pack(anchor="w")
        ttk.Radiobutton(mode_frame,
                        text="Nur Files aus existierenden Jellyfin-Playlists behalten "
                             "(andere löschen)",
                        variable=mode_var, value="on_playlist").pack(anchor="w")

        # File-Verhalten (Default: keep_local)
        rem_var = tk.StringVar(value="keep_local")
        rem_frame = ttk.LabelFrame(dlg, text="Verhalten wenn Track aus Source entfernt",
                                    padding=10)
        rem_frame.pack(fill="x", padx=20, pady=(6, 6))
        ttk.Radiobutton(rem_frame, text="Bleibt lokal (local_only Tag)",
                        variable=rem_var, value="keep_local").pack(anchor="w")
        ttk.Radiobutton(rem_frame, text="Verschieben zu Sammel-Nutzer",
                        variable=rem_var, value="move_to_sammel").pack(anchor="w")
        ttk.Radiobutton(rem_frame, text="Löschen",
                        variable=rem_var, value="delete").pack(anchor="w")

        # Buttons
        result = {"ok": False, "name": None}

        def finish():
            name = name_var.get().strip()
            if not name:
                messagebox.showinfo("Info", "Name eingeben.", parent=dlg)
                return
            if name in cfg.users:
                messagebox.showinfo("Info", f"'{name}' existiert bereits.", parent=dlg)
                return
            folder = folder_var.get().strip() or name
            jf = jf_pick.get()
            jf_user = None if jf == "— keiner —" else jf

            # Admin-Warnung
            if jf_user in jf_admin:
                if not messagebox.askyesno(
                    "Admin-Warnung",
                    f"'{jf_user}' ist als Admin markiert. Trotzdem als Vaultune-Nutzer anlegen?",
                    parent=dlg):
                    return

            cfg.add_user(name, folder_name=folder, jellyfin_user=jf_user)
            cfg.update_user_settings(name, on_track_removed=rem_var.get())
            result["ok"] = True
            result["name"] = name
            dlg.destroy()

        btn_row = ttk.Frame(dlg)
        btn_row.pack(fill="x", padx=20, pady=(12, 16))
        ttk.Button(btn_row, text="Abbrechen", command=dlg.destroy).pack(side="right")
        ttk.Button(btn_row, text="Hinzufügen", style="Accent.TButton",
                   command=finish).pack(side="right", padx=(0, 6))

        root.wait_window(dlg)
        if result["ok"]:
            refresh_users()
            # Init als Background-Task
            init_mode = "all_files" if "all_files" in mode_var.get() else "on_playlist"
            q_log_append(f"→ Initialisiere Nutzer '{result['name']}' (Modus: {init_mode})…")
            def worker():
                try:
                    init_user_files(cfg, result["name"], mode=init_mode, log=q_log_append)
                    # Jellyfin-Playlists discoveren
                    discover_jellyfin_playlists(cfg, result["name"], q_log_append)
                    write_user_m3u8s(cfg, result["name"], q_log_append)
                    compute_and_save_state(cfg, result["name"], q_log_append)
                except Exception as e:
                    q_log_append(f"✗ Init: {e}")
                root.after(0, refresh_users)
                root.after(0, refresh_queue)
            threading.Thread(target=worker, daemon=True).start()

    def edit_user_settings():
        name = _sel_user()
        if not name:
            messagebox.showinfo("Info", "Nutzer auswählen.")
            return
        u = cfg.get_user(name)
        if not u:
            return
        dlg = tk.Toplevel(root)
        dlg.title(f"Verhalten — {name}")
        dlg.geometry("480x280")
        dlg.configure(bg=BG_MAIN)
        dlg.transient(root)
        dlg.grab_set()

        ttk.Label(dlg, text=f"Datei-Verhalten für '{name}'",
                  font=("Segoe UI", 12, "bold")).pack(pady=(16, 10))

        rem_var = tk.StringVar(value=u["settings"].get("on_track_removed", "keep_local"))
        f = ttk.LabelFrame(dlg, text="Wenn Track aus Source entfernt wird",
                           padding=10)
        f.pack(fill="x", padx=20, pady=(0, 10))
        ttk.Radiobutton(f, text="Bleibt lokal (local_only)",
                        variable=rem_var, value="keep_local").pack(anchor="w")
        ttk.Radiobutton(f, text="Verschieben zu Sammel-Nutzer",
                        variable=rem_var, value="move_to_sammel").pack(anchor="w")
        ttk.Radiobutton(f, text="Löschen",
                        variable=rem_var, value="delete").pack(anchor="w")

        def finish():
            cfg.update_user_settings(name, on_track_removed=rem_var.get())
            dlg.destroy()
            refresh_users()

        row = ttk.Frame(dlg)
        row.pack(fill="x", padx=20, pady=(12, 0))
        ttk.Button(row, text="Abbrechen", command=dlg.destroy).pack(side="right")
        ttk.Button(row, text="Speichern", style="Accent.TButton",
                   command=finish).pack(side="right", padx=(0, 6))
        root.wait_window(dlg)

    def remove_user():
        name = _sel_user()
        if not name:
            return
        if not messagebox.askyesno("Löschen",
            f"Nutzer '{name}' entfernen?\n(Ordner bleibt erhalten)"):
            return
        cfg.remove_user(name)
        refresh_users()
        refresh_queue()

    def manage_sources():
        name = _sel_user()
        if not name:
            messagebox.showinfo("Info", "Nutzer auswählen.")
            return
        u = cfg.get_user(name)
        if not u:
            return

        dlg = tk.Toplevel(root)
        dlg.title(f"Quellen — {name}")
        dlg.geometry("820x520")
        dlg.configure(bg=BG_MAIN)
        dlg.transient(root)
        dlg.grab_set()

        ttk.Label(dlg, text=f"Quellen für '{name}'",
                  font=("Segoe UI", 13, "bold")).pack(pady=(16, 8))

        cols = ("service", "type", "label", "account", "status")
        tree = ttk.Treeview(dlg, columns=cols, show="headings",
                            selectmode="browse", height=12)
        for c, h, w in [("service", "Service", 100), ("type", "Typ", 110),
                        ("label", "Name", 260), ("account", "Account", 90),
                        ("status", "Status", 90)]:
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=20, pady=(0, 10))

        def refresh():
            tree.delete(*tree.get_children())
            for src in u["sources"]:
                svc = SERVICES.get(src["service"], {})
                icon = svc.get("icon", "🎵")
                typ = {"playlist": "Playlist", "profile": "Profil",
                       "mediathek": "Mediathek",
                       "jellyfin_playlist": "Jellyfin"}.get(src["type"], src["type"])
                status = "auto" if src.get("auto") else "manuell"
                tree.insert("", "end", iid=src["id"],
                            values=(f"{icon} {svc.get('label', src['service'])}",
                                    typ, src["label"], src["account"], status))

        def _sel():
            sel = tree.selection()
            if not sel:
                return None
            return next((s for s in u["sources"] if s["id"] == sel[0]), None)

        def add_playlist():
            url = simpledialog.askstring("Playlist-URL", "URL:", parent=dlg)
            if not url:
                return
            svc = detect_service(url)
            if not svc:
                messagebox.showerror("Fehler", "Service nicht erkannt.", parent=dlg)
                return
            label = simpledialog.askstring("Name", "Anzeigename:",
                initialvalue=f"{svc.title()}-Playlist", parent=dlg)
            if not label:
                label = f"{svc.title()}-Playlist"
            accs = u["accounts"].get(svc, [])
            account = accs[0]["label"] if accs else "default"
            cfg.add_source(name, svc, "playlist", label, url, account)
            refresh()
            # Sync im Hintergrund
            q_log_append(f"→ Sync '{label}'…")
            def worker():
                try:
                    sync_source(cfg, name, u["sources"][-1]["id"], q_log_append)
                    write_user_m3u8s(cfg, name, q_log_append)
                    compute_and_save_state(cfg, name, q_log_append)
                except Exception as e:
                    q_log_append(f"✗ {e}")
                root.after(0, refresh_queue)
            threading.Thread(target=worker, daemon=True).start()

        def add_profile():
            url = simpledialog.askstring("Profil-URL",
                "z.B. https://open.spotify.com/user/NAME", parent=dlg)
            if not url:
                return
            svc = detect_service(url)
            if not svc:
                messagebox.showerror("Fehler", "Service nicht erkannt.", parent=dlg)
                return
            label = simpledialog.askstring("Name", "Anzeigename:",
                initialvalue=f"{svc.title()} Profil", parent=dlg)
            if not label:
                label = f"{svc.title()} Profil"
            accs = u["accounts"].get(svc, [])
            account = accs[0]["label"] if accs else "default"
            cfg.add_source(name, svc, "profile", label, url, account)
            refresh()
            # Discovery im Hintergrund
            src_id = u["sources"][-1]["id"]
            def worker():
                try:
                    discover_profile_by_id(cfg, name, src_id, q_log_append)
                    for s in cfg.get_user(name)["sources"]:
                        if s.get("from_profile") == src_id:
                            sync_source(cfg, name, s["id"], q_log_append)
                    write_user_m3u8s(cfg, name, q_log_append)
                    compute_and_save_state(cfg, name, q_log_append)
                except Exception as e:
                    q_log_append(f"✗ {e}")
                root.after(0, refresh)
                root.after(0, refresh_queue)
            threading.Thread(target=worker, daemon=True).start()

        def add_mediathek():
            svc = simpledialog.askstring("Mediathek",
                f"Service ({'/'.join(SERVICES.keys())}):",
                initialvalue="spotify", parent=dlg)
            if not svc or svc not in SERVICES or svc == "jellyfin":
                return
            accs = u["accounts"].get(svc, [])
            account = accs[0]["label"] if accs else "default"
            label = "Mediathek"
            cfg.add_source(name, svc, "mediathek", label, "", account)
            refresh()
            q_log_append(f"→ Sync '{label}'…")
            src_id = u["sources"][-1]["id"]
            def worker():
                try:
                    sync_source(cfg, name, src_id, q_log_append)
                    write_user_m3u8s(cfg, name, q_log_append)
                    compute_and_save_state(cfg, name, q_log_append)
                except Exception as e:
                    q_log_append(f"✗ {e}")
                root.after(0, refresh_queue)
            threading.Thread(target=worker, daemon=True).start()

        def toggle_src():
            src = _sel()
            if not src:
                return
            src["active"] = not src.get("active", True)
            cfg.save()
            refresh()

        def remove_src():
            src = _sel()
            if not src:
                return
            if not messagebox.askyesno("Entfernen",
                f"'{src['label']}' entfernen?", parent=dlg):
                return
            u["sources"] = [s for s in u["sources"] if s["id"] != src["id"]]
            cfg.save()
            refresh()

        btn_row = ttk.Frame(dlg)
        btn_row.pack(fill="x", padx=20, pady=(0, 10))
        ttk.Button(btn_row, text="➕ Playlist",
                   command=add_playlist).pack(side="left")
        ttk.Button(btn_row, text="➕ Profil",
                   command=add_profile).pack(side="left", padx=(6, 0))
        ttk.Button(btn_row, text="➕ Mediathek",
                   command=add_mediathek).pack(side="left", padx=(6, 0))
        ttk.Button(btn_row, text="☑/☐ Aktiv",
                   command=toggle_src).pack(side="right")
        ttk.Button(btn_row, text="🗑 Entfernen",
                   command=remove_src).pack(side="right", padx=(0, 6))

        ttk.Button(dlg, text="Schließen", command=dlg.destroy).pack(pady=10)
        refresh()
        root.wait_window(dlg)

    def manage_accounts():
        name = _sel_user()
        if not name:
            messagebox.showinfo("Info", "Nutzer auswählen.")
            return
        u = cfg.get_user(name)
        if not u:
            return

        dlg = tk.Toplevel(root)
        dlg.title(f"Accounts — {name}")
        dlg.geometry("700x500")
        dlg.configure(bg=BG_MAIN)
        dlg.transient(root)
        dlg.grab_set()

        nb = ttk.Notebook(dlg)
        nb.pack(fill="both", expand=True, padx=10, pady=10)

        for svc in ("spotify", "apple"):
            tab = ttk.Frame(nb, padding=10)
            nb.add(tab, text=SERVICES[svc]["label"])
            tr = ttk.Treeview(tab, columns=("label", "mask"),
                              show="headings", height=8)
            tr.heading("label", text="Label")
            tr.column("label", width=150)
            tr.heading("mask", text=SERVICES[svc]["cred_kind"])
            tr.column("mask", width=350)
            tr.pack(fill="both", expand=True)

            def refresh_tab(svc=svc, tr=tr):
                tr.delete(*tr.get_children())
                for acc in u["accounts"].get(svc, []):
                    v = acc.get("token" if svc == "apple" else "cookies", "")
                    tr.insert("", "end", iid=acc["label"],
                              values=(acc["label"], (v[:16] + "…") if v else ""))

            def add_acc(svc=svc, tr=tr):
                label = simpledialog.askstring("Account", "Label:", parent=dlg)
                if not label:
                    return
                value = simpledialog.askstring("Account",
                    f"{SERVICES[svc]['cred_kind']}:", parent=dlg,
                    show="*" if svc == "apple" else None)
                if not value:
                    return
                cfg.add_account(name, svc, label, value)
                refresh_tab()

            def rm_acc(svc=svc, tr=tr):
                sel = tr.selection()
                if not sel:
                    return
                if not messagebox.askyesno("Löschen",
                    f"Account '{sel[0]}' löschen?", parent=dlg):
                    return
                u["accounts"][svc] = [a for a in u["accounts"].get(svc, [])
                                      if a["label"] != sel[0]]
                cfg.save()
                refresh_tab()

            bb = ttk.Frame(tab)
            bb.pack(fill="x", pady=(8, 0))
            ttk.Button(bb, text="➕", command=add_acc).pack(side="left")
            ttk.Button(bb, text="🗑", command=rm_acc).pack(side="left", padx=(6, 0))
            refresh_tab()

        ttk.Button(dlg, text="Schließen", command=dlg.destroy).pack(pady=10)
        root.wait_window(dlg)

    # ============ EINSTELLUNGEN ============
    f_s = ttk.Frame(content, padding=24)
    views["settings"] = f_s

    ttk.Label(f_s, text="Einstellungen", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_s, text="Jellyfin-Server, Ordner, Cron, Tools.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 12))

    sub_nb = ttk.Notebook(f_s)
    sub_nb.pack(fill="both", expand=True)

    # -- Jellyfin
    tab_jf = ttk.Frame(sub_nb, padding=12)
    sub_nb.add(tab_jf, text="Jellyfin")
    ttk.Label(tab_jf, text="Server-Konfiguration", style="Bold.TLabel").pack(anchor="w", pady=(0, 8))
    jf_url_var = tk.StringVar(value=cfg.settings.get("jellyfin_url", ""))
    jf_key_var = tk.StringVar(value=cfg.settings.get("jellyfin_api_key", ""))
    row = ttk.Frame(tab_jf)
    row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Server-URL:", width=14).pack(side="left")
    ttk.Entry(row, textvariable=jf_url_var).pack(side="left", fill="x", expand=True)
    row = ttk.Frame(tab_jf)
    row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="API-Key:", width=14).pack(side="left")
    ttk.Entry(row, textvariable=jf_key_var, show="*").pack(side="left", fill="x", expand=True)

    jf_status_lbl = ttk.Label(tab_jf, text="", style="Muted.TLabel")
    jf_status_lbl.pack(anchor="w", pady=(6, 0))

    def test_jf():
        url = jf_url_var.get().strip()
        key = jf_key_var.get().strip()
        if not url or not key:
            messagebox.showinfo("Info", "Server + Key eingeben.")
            return
        try:
            c = JellyfinClient(url, key)
            users = c.list_users()
            names = [u["Name"] for u in users]
            jf_status_lbl.config(text=f"✓ Verbunden — {len(users)} User: {', '.join(names[:8])}")
        except Exception as e:
            jf_status_lbl.config(text=f"✗ {e}")

    def save_jf():
        cfg.settings["jellyfin_url"] = jf_url_var.get().strip()
        cfg.settings["jellyfin_api_key"] = jf_key_var.get().strip()
        cfg.save()
        messagebox.showinfo("Gespeichert", "Jellyfin-Konfiguration gespeichert.")

    row = ttk.Frame(tab_jf)
    row.pack(fill="x", pady=(10, 12))
    ttk.Button(row, text="💾 Speichern", command=save_jf).pack(side="left")
    ttk.Button(row, text="🔄 Testen", command=test_jf).pack(side="left", padx=(6, 0))

    ttk.Separator(tab_jf, orient="horizontal").pack(fill="x", pady=12)

    ttk.Label(tab_jf, text="Admin-Jellyfin-User (nicht als Sammel-Ziel)",
              style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    ttk.Label(tab_jf,
              text="Diese Jellyfin-User werden besonders behandelt — "
                   "sie können als Vaultune-Nutzer dienen aber nicht als Sammel-Ziel.",
              style="Muted.TLabel", wraplength=800, justify="left").pack(anchor="w", pady=(0, 6))
    admin_list = ttk.Treeview(tab_jf, columns=("name",), show="headings", height=4)
    admin_list.heading("name", text="Admin-Jellyfin-User")
    admin_list.column("name", width=200)
    admin_list.pack(fill="x", pady=(0, 8))

    def refresh_admin():
        admin_list.delete(*admin_list.get_children())
        for i, name in enumerate(cfg.settings.get("admin_jellyfin_users", [])):
            admin_list.insert("", "end", iid=str(i), values=(name,))

    def add_admin():
        n = simpledialog.askstring("Admin-User", "Jellyfin-Username:", parent=root)
        if not n:
            return
        admins = cfg.settings.setdefault("admin_jellyfin_users", [])
        if n not in admins:
            admins.append(n)
            cfg.save()
            refresh_admin()

    def rm_admin():
        sel = admin_list.selection()
        if not sel:
            return
        idx = int(sel[0])
        admins = cfg.settings.get("admin_jellyfin_users", [])
        if 0 <= idx < len(admins):
            del admins[idx]
            cfg.save()
            refresh_admin()

    ab = ttk.Frame(tab_jf)
    ab.pack(fill="x")
    ttk.Button(ab, text="➕ Admin hinzufügen", command=add_admin).pack(side="left")
    ttk.Button(ab, text="🗑 Entfernen", command=rm_admin).pack(side="left", padx=(6, 0))
    refresh_admin()

    # -- Pfade
    tab_paths = ttk.Frame(sub_nb, padding=12)
    sub_nb.add(tab_paths, text="Ordner & Verhalten")

    ttk.Label(tab_paths, text="Musikordner", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    music_var = tk.StringVar(value=cfg.settings.get("music_root", ""))
    row = ttk.Frame(tab_paths)
    row.pack(fill="x", pady=(0, 6))
    ttk.Entry(row, textvariable=music_var).pack(side="left", fill="x", expand=True)

    def pick_music():
        d = filedialog.askdirectory(initialdir=music_var.get(), parent=root)
        if d:
            music_var.set(d)

    ttk.Button(row, text="📂", width=3, command=pick_music).pack(side="left", padx=(4, 0))
    ttk.Label(tab_paths, text="Struktur: <root>/<user>/songs/ + /playlists/",
              style="Muted.TLabel").pack(anchor="w", pady=(0, 12))

    ttk.Label(tab_paths, text="Sammel-Nutzer (default: _archive)",
              style="Bold.TLabel").pack(anchor="w", pady=(6, 6))
    sammel_var = tk.StringVar(value=cfg.settings.get("sammel_user", "_archive"))
    ttk.Entry(tab_paths, textvariable=sammel_var, width=30).pack(anchor="w", pady=(0, 8))
    ttk.Label(tab_paths,
              "Files die aus einer Source entfernt werden landen hier "
              "(wenn User-Setting 'move_to_sammel' aktiv ist).",
              style="Muted.TLabel", wraplength=700, justify="left").pack(anchor="w", pady=(0, 12))

    def save_paths():
        cfg.settings["music_root"] = music_var.get().strip()
        cfg.settings["sammel_user"] = sammel_var.get().strip() or "_archive"
        cfg.save()
        messagebox.showinfo("Gespeichert", "Ordner-Einstellungen gespeichert.")

    ttk.Button(tab_paths, text="💾 Speichern", style="Accent.TButton",
               command=save_paths).pack(anchor="w", pady=(14, 0))

    # -- Cron
    tab_cron = ttk.Frame(sub_nb, padding=12)
    sub_nb.add(tab_cron, text="Cron")
    ttk.Label(tab_cron, text="Automatischer Sync",
              style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    cur = current_cron()
    cron_status = ttk.Label(tab_cron,
        text=f"Aktuell: {cur or 'nicht aktiv'}",
        style="Muted.TLabel", wraplength=600)
    cron_status.pack(anchor="w", pady=(0, 10))

    f = ttk.Frame(tab_cron)
    f.pack(fill="x", pady=(0, 8))
    ttk.Label(f, text="Alle").pack(side="left")
    cron_min_var = tk.StringVar(value=str(cfg.settings.get("cron_minutes", 5)))
    ttk.Entry(f, textvariable=cron_min_var, width=4).pack(side="left", padx=(4, 4))
    ttk.Label(f, text="Minuten").pack(side="left")

    def set_cron():
        try:
            m = int(cron_min_var.get())
            if m < 1:
                raise ValueError()
        except ValueError:
            messagebox.showerror("Fehler", "Ungültige Minuten.")
            return
        cfg.settings["cron_minutes"] = m
        cfg.save()
        line = build_cron_line(m)
        if install_cron(line):
            messagebox.showinfo("OK", f"Cronjob installiert (alle {m} Min)")
            cron_status.config(text=f"Aktuell: {line}")
        else:
            messagebox.showerror("Fehler", "Konnte nicht gesetzt werden.")

    def del_cron():
        if remove_cron():
            messagebox.showinfo("OK", "Cronjob entfernt.")
            cron_status.config(text="Aktuell: nicht aktiv")
        else:
            messagebox.showerror("Fehler", "Konnte nicht entfernt werden.")

    bc = ttk.Frame(tab_cron)
    bc.pack(fill="x", pady=(4, 0))
    ttk.Button(bc, text="Cronjob setzen", command=set_cron).pack(side="left")
    ttk.Button(bc, text="Cronjob entfernen", command=del_cron).pack(side="left", padx=(6, 0))

    # -- Tools
    tab_tools = ttk.Frame(sub_nb, padding=12)
    sub_nb.add(tab_tools, text="Tools & Setup")
    ttk.Label(tab_tools, text="Abhängigkeiten", style="Bold.TLabel").pack(anchor="w", pady=(0, 8))
    for tool in ("gamdl", "spotdl", "yt-dlp"):
        ttk.Label(tab_tools,
                  text=f"{'✓' if tool_installed(tool) else '✗'} {tool}").pack(anchor="w")
    ttk.Label(tab_tools,
              text=f"{'✓' if which('ffmpeg') else '✗'} ffmpeg/ffprobe").pack(anchor="w")
    ttk.Label(tab_tools,
              text=f"{'✓' if picard_ok() else '✗'} MusicBrainz Picard").pack(anchor="w")
    ttk.Separator(tab_tools, orient="horizontal").pack(fill="x", pady=12)

    def rerun_setup():
        if messagebox.askyesno("Einrichtung",
            "Einrichtung erneut starten?\nBestehende Konfiguration bleibt erhalten."):
            gui_setup_wizard(root, cfg)
            refresh_users()
            refresh_queue()

    ttk.Button(tab_tools, text="🧙 Einrichtung erneut starten",
               command=rerun_setup).pack(anchor="w")

    # Initial
    refresh_users()
    refresh_queue()
    show_view("queue")

    root.protocol("WM_DELETE_WINDOW", lambda: root.destroy())
    root.mainloop()
    return 0

# ============================================================
# CLI
# ============================================================
def cli_main(argv=None):
    p = argparse.ArgumentParser(prog=APP_NAME, description=f"{APP_NAME} {VERSION}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup")
    sub.add_parser("gui")
    sub.add_parser("list-users")

    pu = sub.add_parser("update", help="Vollständiger Sync")
    pu.add_argument("user", nargs="?")
    pu.add_argument("--all", action="store_true")

    ps = sub.add_parser("sync", help="Alias für update")
    ps.add_argument("user", nargs="?")
    ps.add_argument("--all", action="store_true")

    pc = sub.add_parser("state")
    pc.add_argument("user", nargs="?")
    pc.add_argument("--all", action="store_true")

    args = p.parse_args(argv)
    cfg = Config()

    if args.cmd == "setup":
        if not sys.stdin.isatty():
            print("✗ setup braucht Terminal.")
            return 1
        cli_setup(cfg)
        return 0
    if args.cmd == "gui":
        if needs_setup(cfg):
            if not sys.stdin.isatty():
                print("✗ Ersteinrichtung braucht Terminal.")
                return 1
            cli_setup(cfg)
        return run_gui()
    if args.cmd == "list-users":
        for name, u in cfg.users.items():
            jf = u.get("jellyfin_user") or "—"
            print(f"- {name} (folder={u.get('folder_name', name)}, "
                  f"jellyfin={jf}): {len(u.get('sources', []))} Quellen")
        return 0
    if args.cmd in ("update", "sync"):
        names = [args.user] if args.user else (
            list(cfg.users.keys()) if args.all else [])
        if not names:
            print("Nutzer angeben oder --all.")
            return 1
        queue = Queue(cfg, on_log=print)
        queue.run(names)
        while queue.running:
            time.sleep(0.3)
        return 0
    if args.cmd == "state":
        names = [args.user] if args.user else (
            list(cfg.users.keys()) if args.all else [])
        if not names:
            print("Nutzer angeben oder --all.")
            return 1
        for name in names:
            st = load_user_state(cfg, name)
            print(f"\n=== {name} ===")
            if not st:
                print("  Kein State — noch nicht gesynct.")
                continue
            for sid, src in st.get("sources", {}).items():
                print(f"  {src['label']} ({src['service']}): "
                      f"{src['loaded']}/{src['in_source']} geladen, "
                      f"{len(src['missing'])} fehlend")
            print(f"  Nur lokal: {len(st.get('local_only', []))}")
        return 0
    p.print_help()
    return 0

def main():
    cfg = Config()
    if len(sys.argv) > 1 and sys.argv[1] == "--setup":
        if not sys.stdin.isatty():
            print("✗ --setup braucht Terminal.")
            return 1
        cli_setup(cfg)
        return 0
    if len(sys.argv) == 1:
        if needs_setup(cfg):
            if sys.platform == "win32" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
                try:
                    return run_gui()
                except Exception as e:
                    print("GUI-Fehler:", e)
                    if sys.stdin.isatty():
                        cli_setup(cfg)
                        return run_gui()
                    return 1
            elif sys.stdin.isatty():
                cli_setup(cfg)
            else:
                print("✗ Setup braucht Terminal.")
                return 1
        if sys.platform == "win32" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            try:
                return run_gui()
            except Exception as e:
                print("GUI-Fehler:", e)
                return cli_main(["--help"])
        return cli_main(["--help"])
    return cli_main(sys.argv[1:])

if __name__ == "__main__":
    sys.exit(main())
