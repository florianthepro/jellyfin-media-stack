#!/usr/bin/env python3
"""
Vaultune 21.0 — Final (Simple Synctool)
========================================
Ziel: Quellen holen, lokal ordnen, Jellyfin-Playlists verwalten (append-only).
      Nutzer und Quellen werden über die GUI verwaltet.
      Ein Button macht alles — Rest ist Konfiguration.

Setup (grafisch, beim ersten Start):
    → Tools installieren (apt: python3-tk, ffmpeg; pip: gamdl, spotdl, yt-dlp)
    → Jellyfin (optional): URL + API-Key + Test
    → Musikordner (Struktur: <root>/<user-folder>/songs/ + /playlists/)
    → Cron (default: alle 5 Minuten)
    → Fertig — Nutzer werden danach in der GUI angelegt

Nutzer anlegen (GUI):
    → Name + Folder-Name (default = Name) + Jellyfin-User (optional)
    → Bestehende Files im Ordner werden gescannt und getaggt
    → Bestehende Jellyfin-Playlists werden automatisch als Quellen erkannt
    → Files die matchen: vaultune | nicht matchen: local_only
    → Lokal.m3u8 wird mit allen local_only-Files erstellt

Nutzer hinzufügen einer Quelle:
    → URL eingeben → Service erkannt → hinzugefügt
    → Wenn local_only-Files matchen: Dialog "Übertragen? (Tag weg)"
    → Sync im Hintergrund

Sync-Logik (via GUI-Button oder Cron alle 5 Min):
    1. Profil-Discovery (öffentliche Playlists)
    2. Jellyfin-Playlist-Discovery (neue Playlists werden als Quellen erkannt)
    3. Source-Tracks holen
    4. Fehlende Tracks laden → in songs/ einsortieren (Picard-Naming)
    5. Removals: File mit vaultune-Tag aber nicht in Source → Aktion
       (keep / delete / move_to_sammel — default: move_to_sammel)
    6. Files ohne Tag → local_only
    7. M3U8 pro Source-Label
    8. Lokal.m3u8 (alle local_only-Files)
    9. Jellyfin append-only (nur neue Tracks hinzufügen, nie entfernen)
    10. State aktualisieren

GUI:
    🏠 Home      — Nutzer-Dropdown, Status, "▶ Jetzt synchronisieren", Log
    🔗 Quellen   — Quellen für aktiven Nutzer
    👤 Nutzer    — Nutzer-Liste + Hinzufügen (mit Folder-/Jellyfin-Auswahl)
    ⚙ Einstellungen — Cron, Verhalten, Jellyfin-Server, Tools, Setup neu

Aufruf:
    python3 Jellyfin-Vaultune.py                  → GUI
    python3 Jellyfin-Vaultune.py update --all     → Cron-Aufruf
    python3 Jellyfin-Vaultune.py state --all      → Status im Terminal
    python3 Jellyfin-Vaultune.py --setup          → Setup erneut (Terminal)
"""
import argparse, json, os, re, shutil, subprocess, sys, threading, time
import urllib.request, urllib.parse, urllib.error, uuid
from pathlib import Path

APP_NAME, VERSION = "Vaultune", "21.0"
ACCENT, BG_MAIN, BG_SIDE = "#0D9488", "#F8FAFC", "#0F172A"
TEXT_DARK, TEXT_MUTED = "#0F172A", "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
VTAG_KEY = "comment"
VTAG_RE = re.compile(r"\[VAULTUNE:(\w+)\]")
VAULTUNE_CRON_MARKER = "# VAULTUNE_CRON"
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
for d in (CONFIG_DIR, DATA_DIR, TMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ============================================================
# Helpers
# ============================================================
def which(name): return shutil.which(name)

def run_cmd(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError: return 127, "", f"Befehl nicht gefunden: {cmd[0]}"
    except Exception as e: return 1, "", str(e)

def hidden_popen(cmd, **kw):
    if sys.platform == "win32": kw.setdefault("creationflags", CREATE_NO_WINDOW)
    return subprocess.Popen(cmd, **kw)

def tool_installed(name):
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "show", name],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, timeout=10,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode == 0
    except Exception: return False

def picard_ok(): return which("picard") or which("MusicBrainzPicard") is not None

def sanitize(name, maxlen=80):
    if not name: return "Unknown"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name or "Unknown")[:maxlen]

def normalize(s):
    if not s: return ""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", s.lower())).strip()

def title_only(t):
    return t.split(" - ")[-1] if " - " in t else t

def scan_audio(folder):
    if not folder or not folder.exists(): return []
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                  and ".vtmp." not in p.name)

def detect_service(url):
    if not url: return None
    u = url.lower()
    if "music.apple.com" in u: return "apple"
    if "spotify.com" in u: return "spotify"
    if "youtube.com" in u or "youtu.be" in u: return "youtube"
    if "soundcloud.com" in u: return "soundcloud"
    return None

def _has_tkinter():
    try:
        r = subprocess.run([sys.executable, "-c", "import tkinter"],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception: return False

def _apt_install(*packages):
    if not packages: return True
    if not which("apt-get"): return False
    cmd = ["apt-get", "install", "-y"] + list(packages)
    if os.geteuid() != 0:
        if which("pkexec"): cmd = ["pkexec"] + cmd
        elif which("sudo"): cmd = ["sudo"] + cmd
        else: return False
    try: return subprocess.run(cmd, timeout=600).returncode == 0
    except Exception: return False

# ============================================================
# Crontab
# ============================================================
def _get_crontab():
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        return r.stdout if r.returncode == 0 else ""
    except Exception: return ""

def _set_crontab(content):
    try:
        r = subprocess.run(["crontab", "-"], input=content, text=True,
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception: return False

def _install_cron(line):
    existing = _get_crontab()
    lines = [l for l in existing.splitlines()
             if VAULTUNE_CRON_MARKER not in l and "Jellyfin-Vaultune.py update" not in l]
    lines.append(f"{line} {VAULTUNE_CRON_MARKER}")
    return _set_crontab("\n".join(lines) + "\n")

def _remove_cron():
    existing = _get_crontab()
    if not existing: return True
    lines = [l for l in existing.splitlines()
             if VAULTUNE_CRON_MARKER not in l and "Jellyfin-Vaultune.py update" not in l]
    return _set_crontab("\n".join(lines) + "\n")

def _current_cron():
    for l in _get_crontab().splitlines():
        if VAULTUNE_CRON_MARKER in l:
            return l.replace(VAULTUNE_CRON_MARKER, "").strip()
    return ""

def _build_cron_line(interval_minutes=5):
    script = Path(__file__).resolve()
    log = DATA_DIR / "cron.log"
    return f"*/{interval_minutes} * * * * {sys.executable} {script} update --all >> {log} 2>&1"

# ============================================================
# Metadata + Tagging
# ============================================================
_META_CACHE = {}

def get_tags_ffprobe(path, use_cache=True):
    if not which("ffprobe"): return {}
    key = str(path)
    if use_cache and key in _META_CACHE: return _META_CACHE[key]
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
        except Exception: pass
    _META_CACHE[key] = tags
    return tags

def write_vaultune_tag(path, origin="vaultune"):
    """Setzt Tag [VAULTUNE:origin]. Ersetzt existierende Tags."""
    if not which("ffmpeg"): return False
    path = Path(path)
    if not path.exists(): return False
    existing = get_tags_ffprobe(path, use_cache=False).get(VTAG_KEY, "")
    marker = f"[VAULTUNE:{origin}]"
    if marker in existing: return True
    # Alte VAULTUNE-Tags entfernen
    cleaned = re.sub(r'\s*\[VAULTUNE:\w+\]', '', existing).strip()
    new_comment = f"{cleaned} {marker}".strip() if cleaned else marker
    tmp = path.with_name(path.stem + ".vtmp" + path.suffix)
    cmd = ["ffmpeg", "-y", "-i", str(path), "-c", "copy",
           "-metadata", f"{VTAG_KEY}={new_comment}", str(tmp)]
    rc, _, _ = run_cmd(cmd, timeout=30)
    if rc != 0: tmp.unlink(missing_ok=True); return False
    try:
        tmp.replace(path); _META_CACHE.pop(str(path), None); return True
    except Exception: tmp.unlink(missing_ok=True); return False

def read_vaultune_tag(path):
    m = VTAG_RE.search(get_tags_ffprobe(path).get(VTAG_KEY, ""))
    return {"origin": m.group(1)} if m else None

def extract_meta(path):
    tags = get_tags_ffprobe(path)
    artist = tags.get("albumartist") or tags.get("artist") or "Unknown Artist"
    album = tags.get("album") or "Unknown Album"
    title = tags.get("title") or path.stem
    track = re.sub(r"[^0-9]", "", str(tags.get("track") or tags.get("tracknumber") or "0")) or "0"
    try: track = f"{int(track):02d}"
    except ValueError: track = "00"
    return artist, album, track, title

def picard_naming_path(path, songs_root):
    artist, album, track, title = extract_meta(path)
    return songs_root / sanitize(artist) / sanitize(album) / \
           f"{track}. {sanitize(title)}{path.suffix.lower()}"

def write_m3u8(files, out_path, base=None):
    out_path = Path(out_path); out_path.parent.mkdir(parents=True, exist_ok=True)
    base = Path(base) if base else out_path.parent
    lines = ["#EXTM3U"]
    for f in files:
        try: rel = os.path.relpath(f, base)
        except ValueError: rel = str(f)
        lines.append(f"#EXTINF:-1,{Path(f).stem}")
        lines.append(rel.replace("\\", "/"))
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path

# ============================================================
# Track Listing
# ============================================================
def list_tracks_ytdlp(url):
    rc, out, err = run_cmd(["yt-dlp", "--flat-playlist", "--print", "%(title)s", url], timeout=120)
    if rc != 0: return None, err or "yt-dlp Fehler"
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
                if artists: name = f"{artists[0]} - {name}"
                if name: titles.append(name)
        except Exception: pass
    tmp.unlink(missing_ok=True)
    if ck: ck.unlink(missing_ok=True)
    if rc != 0: return None, err or "spotdl Fehler"
    return titles, None

def list_tracks(service, url, cookies=""):
    if service in ("youtube", "soundcloud"): return list_tracks_ytdlp(url)
    if service == "spotify": return list_tracks_spotdl(url, cookies)
    return None, "Apple: kein Listing ohne Token"

# ============================================================
# Jellyfin Client
# ============================================================
class JellyfinClient:
    def __init__(self, url, api_key):
        self.url = url.rstrip("/"); self.api_key = api_key.strip()

    def _req(self, method, path, params=None, body=None, timeout=30):
        full = self.url + path
        if params: full += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(full, data=data, method=method)
        req.add_header("Authorization",
                       f'MediaBrowser Client="Vaultune", Device="script", '
                       f'DeviceId="vaultune", Version="{VERSION}", Token="{self.api_key}"')
        req.add_header("X-Emby-Token", self.api_key)
        req.add_header("Accept", "application/json")
        if data is not None: req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def list_users(self): return self._req("GET", "/Users") or []

    def find_user(self, name):
        for u in self.list_users():
            if u["Name"].lower() == name.lower(): return u
        return None

    def list_playlists(self, user_id):
        res = self._req("GET", "/Items", {"Recursive": "true",
            "IncludeItemTypes": "Playlist", "UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

    def find_playlist(self, user_id, name):
        for pl in self.list_playlists(user_id):
            if pl.get("Name", "").lower() == name.lower(): return pl
        return None

    def create_playlist(self, user_id, name, ids, is_public=False):
        body = {"Name": name, "Ids": ids[:100], "UserId": user_id,
                "MediaType": "Audio", "IsPublic": is_public}
        pl = self._req("POST", "/Playlists", body=body)
        pl_id = pl["Id"]
        for i in range(100, len(ids), 100):
            self._req("POST", f"/Playlists/{pl_id}/Items",
                      {"ids": ",".join(ids[i:i+100]), "userId": user_id})
        return pl_id

    def get_playlist_items(self, playlist_id, user_id):
        res = self._req("GET", f"/Playlists/{playlist_id}/Items",
                        {"UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

    def add_to_playlist(self, playlist_id, ids, user_id):
        for i in range(0, len(ids), 100):
            self._req("POST", f"/Playlists/{playlist_id}/Items",
                      {"ids": ",".join(ids[i:i+100]), "userId": user_id})

    def library_audio_paths(self, user_id):
        mapping = {}; start = 0
        while True:
            res = self._req("GET", "/Items", {"Recursive": "true",
                "IncludeItemTypes": "Audio", "Fields": "Path", "UserId": user_id,
                "StartIndex": start, "Limit": 2000})
            items = (res or {}).get("Items", [])
            for it in items:
                if it.get("Path"): mapping[it["Path"]] = it["Id"]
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
        except Exception: return False

    def trigger_library_scan(self):
        try:
            self._req("POST", "/Library/Refresh", timeout=15)
            return True
        except Exception: return False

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
        except Exception: return False, None, ""

class JellyfinScanService:
    def __init__(self, client, log=print):
        self.client = client; self.log = log
        self._lock = threading.Lock()
        self._scan_in_progress = False

    def scan_and_wait(self, timeout=300):
        with self._lock:
            if self._scan_in_progress: self.log("ℹ Scan läuft bereits")
            if self.client.is_scan_running():
                self.log("ℹ Library-Scan läuft — warte…")
            else:
                if not self.client.trigger_library_scan():
                    self.log("✗ Scan konnte nicht gestartet werden"); return False
                self.log("→ Library-Scan gestartet"); time.sleep(1.5)
            self._scan_in_progress = True
        start = time.time(); last = 0
        while time.time() - start < timeout:
            time.sleep(2)
            running, pct, name = self.client.scan_progress()
            if not running:
                self.log(f"✓ Scan fertig ({time.time()-start:.0f}s)")
                with self._lock: self._scan_in_progress = False
                return True
            if time.time() - last > 15:
                if pct is not None: self.log(f"⏳ Scan: {pct:.0f}%")
                else: self.log(f"⏳ Scan läuft")
                last = time.time()
        self.log(f"⚠ Scan-Timeout")
        with self._lock: self._scan_in_progress = False
        return False

# ============================================================
# M3U8 Matching
# ============================================================
def _segments(path):
    p = path.replace("\\", "/").lower()
    segs = [s for s in p.split("/") if s and s not in (".", "..")]
    if segs and re.fullmatch(r"[a-z]:", segs[0]): segs = segs[1:]
    return segs

def _read_m3u(path):
    try: lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except Exception: return []
    return [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]

def _build_index(lib):
    by_full, by_name = {}, {}
    for p, iid in lib.items():
        segs = _segments(p)
        if not segs: continue
        by_full.setdefault("/".join(segs), iid)
        by_name.setdefault(segs[-1], []).append((segs, iid, p))
    return by_full, by_name

def _common_suffix(a, b):
    n = 0
    while n < min(len(a), len(b)) and a[-1-n] == b[-1-n]: n += 1
    return n

def _find_match(line, index, allow_name_only=True):
    by_full, by_name = index
    segs = _segments(line)
    if not segs: return None
    key = "/".join(segs)
    if key in by_full: return by_full[key]
    candidates = by_name.get(segs[-1])
    if not candidates: return None
    best, best_id, tie = 0, None, False
    for c_segs, c_id, _ in candidates:
        n = _common_suffix(segs, c_segs)
        if n > best: best, best_id, tie = n, c_id, False
        elif n == best and n > 0: tie = True
    required = min(2, len(segs))
    if not tie and best >= required and (best >= 2 or len(candidates) == 1):
        return best_id
    if allow_name_only and len(candidates) == 1: return candidates[0][1]
    return None

# ============================================================
# Config
# ============================================================
def new_source(service, type_, label, url="", account="default",
               auto=False, from_profile=None, jellyfin_name=None):
    return {
        "id": str(uuid.uuid4())[:8], "service": service, "type": type_,
        "label": label, "url": url, "account": account, "active": True,
        "auto": auto, "from_profile": from_profile,
        "jellyfin_name": jellyfin_name,
        "last_tracks": [],
    }

class Config:
    def __init__(self):
        self.data = {
            "users": {},
            "settings": {
                "music_root": str(DATA_DIR / "library"),
                "jellyfin_url": "", "jellyfin_api_key": "",
                "on_track_removed": "move_to_sammel",   # keep|delete|move_to_sammel
                "sammel_user": "_archive",
                "manual_file_action": "keep",
                "scan_after_download": True,
                "scan_timeout": 300,
                "default_format": "mp3",
                "cron_minutes": 5,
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
            except Exception: pass

    def _migrate(self):
        s = self.data["settings"]
        if not s.get("music_root"): s["music_root"] = str(DATA_DIR / "library")
        # alte Keys die weg sollen
        for old in ("playlist_root", "jellyfin_user_map",
                    "on_track_removed_file",
                    "on_track_removed_from_local_playlist",
                    "on_track_removed_from_jellyfin_playlist",
                    "jellyfin_after_scan", "scan_per_download",
                    "opt_mediathek", "opt_playlists", "opt_check"):
            s.pop(old, None)
        s.setdefault("on_track_removed", "move_to_sammel")
        s.setdefault("sammel_user", "_archive")
        s.setdefault("cron_minutes", 5)
        for uname, u in self.data.get("users", {}).items():
            u.setdefault("folder_name", uname)  # default = Name
            u.setdefault("jellyfin_user", None)
            u.setdefault("sources", [])
            u.pop("jellyfin_sync_state", None)  # nicht mehr nötig

    def save(self):
        try: CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e: print(f"Warnung: {e}")

    @property
    def users(self): return self.data["users"]
    @property
    def settings(self): return self.data["settings"]
    def get_user(self, name): return self.users.get(name)

    def add_user(self, name, jellyfin_user=None, folder_name=None):
        if name not in self.users:
            self.users[name] = {
                "name": name,
                "folder_name": folder_name or name,
                "jellyfin_user": jellyfin_user,
                "accounts": {"spotify": [], "apple": []},
                "sources": [],
            }
            self.save()
        return self.users[name]

    def remove_user(self, name):
        if name in self.users:
            del self.users[name]; self.save(); return True
        return False

    def add_account(self, user, service, label, value):
        u = self.add_user(user)
        for acc in u["accounts"].get(service, []):
            if acc["label"] == label:
                acc["token" if service == "apple" else "cookies"] = value
                self.save(); return
        acc = {"label": label}
        acc["token" if service == "apple" else "cookies"] = value
        u["accounts"].setdefault(service, []).append(acc)
        self.save()

    def account_value(self, user, service, label):
        u = self.get_user(user)
        if not u: return ""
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

    def music_root(self): return Path(self.settings["music_root"])
    def user_dir(self, user_name):
        u = self.get_user(user_name)
        folder = u.get("folder_name", user_name) if u else user_name
        return self.music_root() / folder
    def songs_dir(self, user_name): return self.user_dir(user_name) / "songs"
    def playlists_dir(self, user_name): return self.user_dir(user_name) / "playlists"
    def state_file(self, user_name): return self.user_dir(user_name) / "state.json"

# ============================================================
# Profile Discovery
# ============================================================
def fetch_profile_playlists(service, url):
    if service == "spotify":
        m = re.search(r"/user/([^/?#]+)", url)
        if not m: return None, "Profil-URL ungültig"
        try:
            req = urllib.request.Request(f"https://open.spotify.com/user/{m.group(1)}",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                html = r.read().decode("utf-8", errors="replace")
            ids = re.findall(r"/playlist/([a-zA-Z0-9]+)", html)
            seen, out = set(), []
            for pid in ids:
                if pid in seen: continue
                seen.add(pid)
                purl = f"https://open.spotify.com/playlist/{pid}"
                name = f"Playlist-{pid}"
                try:
                    req2 = urllib.request.Request(purl, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req2, timeout=10) as r2:
                        h2 = r2.read().decode("utf-8", errors="replace")
                    mm = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', h2)
                    if mm: name = mm.group(1)
                except Exception: pass
                out.append((name, purl))
            return out, None
        except Exception as e: return None, str(e)
    return [], None

# ============================================================
# Jellyfin Playlist Discovery
# ============================================================
def discover_jellyfin_playlists(cfg, user_name, log=print):
    u = cfg.get_user(user_name)
    if not u: return 0
    jf_name = u.get("jellyfin_user")
    if not jf_name: return 0
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key: return 0
    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user: return 0
        pls = client.list_playlists(jf_user["Id"])
        existing = {s.get("jellyfin_name") or s["label"]
                    for s in u["sources"] if s["service"] == "jellyfin"}
        added = 0
        for pl in pls:
            if pl["Name"] in existing: continue
            cfg.add_source(user_name, "jellyfin", "jellyfin_playlist",
                           pl["Name"], "", "default",
                           jellyfin_name=pl["Name"])
            added += 1
        if added:
            cfg.save()
            log(f"✓ {added} Jellyfin-Playlist(s) erkannt")
        return added
    except Exception as e:
        log(f"⚠ {e}"); return 0

# ============================================================
# Jellyfin Playlist Tracks (via API)
# ============================================================
def get_jellyfin_playlist_tracks(cfg, user_name, src, log=print):
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key: return []
    u = cfg.get_user(user_name)
    jf_name = (u or {}).get("jellyfin_user")
    if not jf_name: return []
    jf_pl_name = src.get("jellyfin_name") or src["label"]
    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user: return []
        pl = client.find_playlist(jf_user["Id"], jf_pl_name)
        if not pl: return []
        items = client.get_playlist_items(pl["Id"], jf_user["Id"])
        titles = []
        for it in items:
            name = it.get("Name", "")
            artists = it.get("Artists") or []
            if artists: titles.append(f"{artists[0]} - {name}")
            elif name: titles.append(name)
        return titles
    except Exception as e:
        log(f"⚠ Jellyfin-Playlist '{jf_pl_name}': {e}")
        return []

# ============================================================
# Download Manager
# ============================================================
class Task:
    def __init__(self, user, service, kind, name, url, account_label="", fmt="mp3"):
        self.id = str(uuid.uuid4())[:8]
        self.user = user; self.service = service; self.kind = kind
        self.name = name; self.url = url; self.account_label = account_label
        self.format = fmt; self.status = "queued"; self.log = []
        self.expected = None; self.actual = 0; self.error = None
        self.token = ""; self.cookies = ""
        self.out_dir = TMP_DIR / f"job_{self.id}"
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def resolve(self, cfg):
        if self.service == "apple":
            self.token = cfg.account_value(self.user, "apple", self.account_label)
        elif self.service == "spotify":
            self.cookies = cfg.account_value(self.user, "spotify", self.account_label)

class DownloadManager:
    def __init__(self, cfg, on_log=None, on_done=None):
        self.cfg = cfg; self.tasks = []; self.current = None; self.proc = None
        self.lock = threading.Lock()
        self.on_log = on_log or (lambda t, l: None)
        self.on_done = on_done or (lambda t: None)

    def add_task(self, t):
        t.resolve(self.cfg)
        with self.lock: self.tasks.append(t)
        self._schedule()

    def _schedule(self):
        with self.lock:
            if self.current: return
            for t in self.tasks:
                if t.status == "queued": self._start(t); return

    def _start(self, t):
        self.current = t; t.status = "running"; t.log = []
        t.expected = None; t.actual = 0; t.error = None
        threading.Thread(target=self._worker, args=(t,), daemon=True).start()

    def _worker(self, t):
        try:
            if t.service == "apple":
                if not t.token: self._run_ytdlp(t)
                else: self._run_apple(t)
            elif t.service == "spotify": self._run_spotdl(t)
            elif t.service in ("youtube", "soundcloud"): self._run_ytdlp(t)
            else: raise ValueError(f"Unbekannter Service: {t.service}")

            if t.service != "apple" or t.token:
                titles, _ = list_tracks(t.service, t.url, t.cookies)
                if titles is not None: t.expected = len(titles)
            files = scan_audio(t.out_dir); t.actual = len(files)
            if t.status != "stopped":
                if t.expected is not None:
                    t.status = "done" if t.actual >= t.expected else "partial"
                else:
                    t.status = "done" if t.actual > 0 else "failed"
                    if t.status == "failed" and not t.error:
                        t.error = "Keine Dateien geladen"
        except Exception as e:
            t.status = "failed"; t.error = str(e); self._log(t, f"✗ {e}")
        finally:
            self.current = None; self.proc = None
            self.on_done(t); self._schedule()

    def _log(self, t, line):
        t.log.append(line)
        if len(t.log) > 2000: t.log = t.log[-2000:]
        self.on_log(t, line)

    def _run_proc(self, t, cmd):
        self._log(t, f"$ {' '.join(cmd)}")
        try:
            proc = hidden_popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        except FileNotFoundError:
            t.error = f"Tool nicht gefunden: {cmd[0]}"; return
        self.proc = proc
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line: self._log(t, line)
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
            ck = TMP_DIR / f"{t.id}_ck.txt"; ck.write_text(t.cookies, "utf-8")
            cmd += ["--cookie-file", str(ck)]
        try: self._run_proc(t, cmd)
        finally:
            if ck: ck.unlink(missing_ok=True)
            for f in TMP_DIR.glob(f"{t.id}_*"): f.unlink(missing_ok=True)

    def _run_apple(self, t):
        gamdl_conf = Path.home() / ".gamdl" / "config.yml"
        backup = gamdl_conf.read_text("utf-8") if gamdl_conf.exists() else None
        gamdl_conf.parent.mkdir(parents=True, exist_ok=True)
        lines = ["auth:", "  mode: media-user-token", f"  media_user_token: '{t.token}'"]
        lines += ["download:", "  song_codec_priority:", f"    - {t.format}",
                  "output:", f"  directory: '{t.out_dir.as_posix()}'",
                  "  save_playlist: true"]
        gamdl_conf.write_text("\n".join(lines) + "\n", "utf-8")
        try:
            cmd = ["gamdl", t.url] if t.url else ["gamdl", "--use-library"]
            self._run_proc(t, cmd)
        finally:
            if backup is not None: gamdl_conf.write_text(backup, "utf-8")
            else: gamdl_conf.unlink(missing_ok=True)

    def wait_all(self):
        while True:
            with self.lock:
                if not self.current and not any(t.status == "queued" for t in self.tasks):
                    break
            time.sleep(0.2)

# ============================================================
# File-Index Helpers
# ============================================================
def build_file_index(songs_dir):
    """Index: normalized title/artist-title/stem → Path."""
    idx = {}
    for f in scan_audio(songs_dir):
        artist, _, _, title = extract_meta(f)
        idx.setdefault(normalize(f"{artist} - {title}"), f)
        idx.setdefault(normalize(title), f)
        idx.setdefault(normalize(f.stem), f)
    return idx

def find_in_index(idx, title):
    """Findet Datei zu einem Titel (mit oder ohne Artist)."""
    hit = idx.get(normalize(title))
    if hit: return hit
    hit = idx.get(normalize(title_only(title)))
    if hit: return hit
    # Letzter Fall: stem-Match
    return idx.get(normalize(title_only(title)))

# ============================================================
# Sync Logic
# ============================================================
def apply_removal(cfg, user_name, files_to_remove, log=print):
    """Behandelt entfernte Tracks gemäß on_track_removed."""
    if not files_to_remove: return 0
    action = cfg.settings.get("on_track_removed", "move_to_sammel")
    removed_count = 0

    if action == "keep":
        for f in files_to_remove:
            if write_vaultune_tag(f, TAG_LOCAL):
                log(f"  ℹ bleibt: {f.name} (local_only)")
                removed_count += 1

    elif action == "delete":
        for f in files_to_remove:
            try:
                f.unlink()
                log(f"  🗑 {f.name}")
                removed_count += 1
            except Exception as e: log(f"  ✗ {e}")

    elif action == "move_to_sammel":
        sammel_name = cfg.settings.get("sammel_user", "_archive")
        if not cfg.get_user(sammel_name):
            cfg.add_user(sammel_name, jellyfin_user=None, folder_name=sammel_name)
            log(f"  ℹ Sammel-Nutzer '{sammel_name}' angelegt")
        sammel_songs = cfg.songs_dir(sammel_name)
        sammel_songs.mkdir(parents=True, exist_ok=True)
        for f in files_to_remove:
            dest = picard_naming_path(f, sammel_songs)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                log(f"  ℹ existiert schon: {dest.name}")
                try: f.unlink()
                except Exception: pass
                continue
            try:
                shutil.move(str(f), str(dest))
                write_vaultune_tag(dest, TAG_LOCAL)
                log(f"  → {f.name} → {sammel_name}")
                removed_count += 1
            except Exception as e:
                log(f"  ✗ {
