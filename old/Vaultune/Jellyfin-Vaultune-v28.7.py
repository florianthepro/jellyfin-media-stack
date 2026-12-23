#!/usr/bin/env python3
"""
Vaultune v28.7 - Jellyfin Music Sync (single file, single window)
"""
import os, sys, json, re, time, shutil, hashlib, threading, subprocess
import tempfile, html, sqlite3, unicodedata
import urllib.request, urllib.parse, urllib.error
from pathlib import Path
from datetime import datetime
from collections import defaultdict

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    HAS_TK = True
except ImportError:
    HAS_TK = False

SCRIPT_DIR   = Path(__file__).resolve().parent
CFG_FILE     = SCRIPT_DIR / "vaultune-config.json"
STATE_FILE   = SCRIPT_DIR / "vaultune-state.json"
LOG_FILE     = SCRIPT_DIR / "vaultune.log"
DB_FILE      = SCRIPT_DIR / "vaultune.sqlite"
LOCK_FILE    = SCRIPT_DIR / "vaultune.lock"
GUI_LOCK     = SCRIPT_DIR / "vaultune.gui"

for _p in [str(Path.home() / ".local" / "bin"), str(Path.home() / "bin")]:
    if _p not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _p + os.pathsep + os.environ.get("PATH", "")

APP, VERSION = "Vaultune", "28.7"

BG_MAIN, BG_SIDE, BG_CARD = "#F8FAFC", "#0F172A", "#FFFFFF"
BG_ENTRY, BG_HOVER, ACCENT = "#F1F5F9", "#EFF6FF", "#0D9488"
TEXT, TEXT_MUTED, TEXT_LIGHT = "#0F172A", "#64748B", "#F8FAFC"
BORDER, SUCCESS, WARN, ERROR = "#E2E8F0", "#16A34A", "#F59E0B", "#DC2626"

TAG_SOURCE, TAG_SOURCE_ID, TAG_SOURCE_KEY = "VAULTUNE_SOURCE", "VAULTUNE_SOURCE_ID", "VAULTUNE_SOURCE_KEY"
TAG_USER, TAG_PLAYLIST, TAG_LOCAL_ONLY = "VAULTUNE_USER", "VAULTUNE_PLAYLIST", "VAULTUNE_LOCAL_ONLY"
TAG_ADDED, TAG_SYNCED, TAG_TITLE = "VAULTUNE_ADDED", "VAULTUNE_SYNCED", "VAULTUNE_TITLE"
TAG_PREFIX = "VAULTUNE_"

AUDIO_EXTS = {".mp3",".m4a",".flac",".ogg",".opus",".wav",".aac",".wma"}
INTERNAL_FOLDERS = {"_incoming", "_local_only", "_vaultune"}
LOCAL_ONLY_PLAYLIST = "Local Only"

SERVICES = {
    "ytmusic":    {"label": "YouTube Music", "tool": "yt-dlp"},
    "soundcloud": {"label": "SoundCloud",    "tool": "yt-dlp"},
    "spotify":    {"label": "Spotify",       "tool": "spotdl"},
    "applemusic": {"label": "Apple Music",   "tool": "gamdl"},
}

REMOVAL_FILE_ACTIONS     = ["delete", "tag_local_only", "move_to_user_local_only"]
REMOVAL_PLAYLIST_ACTIONS = ["move_to_local_only", "delete", "keep"]

DEFAULT_CFG = {
    "jellyfin_url": "", "jellyfin_api_key": "",
    "music_root": str(Path.home() / "Music" / "Vaultune"),
    "vaultune_path": "",
    "cron_enabled": True, "cron_schedule": "0 4 * * *",
    "admin_user": None,
    "users": [], "setup_complete": False,
    "jellyfin_scan_wait": 10,
}
DEPS_REQUIRED = [("ffmpeg","ffmpeg","apt"),("ffprobe","ffmpeg","apt"),
                 ("yt-dlp","yt-dlp","pip"),("mutagen","mutagen","pip")]
DEPS_OPTIONAL = [("spotdl","spotdl","pip"),("gamdl","gamdl","pip")]
CRON_MARKER = "# VAULTUNE_CRON"

PIP_FLAG_VARIANTS = [
    ["--break-system-packages", "--user", "--upgrade"],
    ["--user", "--upgrade"],
    ["--break-system-packages", "--upgrade"],
    ["--upgrade"],
]
APT_FALLBACK = {"yt-dlp": "yt-dlp", "mutagen": "python3-mutagen"}

CRON_SCHEDULES = [
    ("",             "Aus"),
    ("*/5 * * * *",  "Alle 5 Minuten"),
    ("*/15 * * * *", "Alle 15 Minuten"),
    ("0 * * * *",    "Stuendlich"),
    ("0 4 * * *",    "Taeglich um 04:00"),
    ("0 4 * * 0",    "Woechentlich (So 04:00)"),
]

# ═════════════════════════════════════════════════════════════════════════════
# Utils
# ═════════════════════════════════════════════════════════════════════════════
_log_lock = threading.Lock()

def log(msg, lvl="INFO"):
    with _log_lock:
        try:
            SCRIPT_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{lvl}] {msg}\n")
        except Exception: pass

def run_cmd(cmd, timeout=300):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired: return False, "", "Timeout"
    except FileNotFoundError: return False, "", f"Befehl nicht gefunden: {cmd[0]}"
    except Exception as e: return False, "", str(e)

def which(name): return shutil.which(name) is not None

def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or ""))
    return s.strip(" .")[:120] or "Unknown"

def _unique_path(target):
    target = Path(target)
    if not target.exists(): return target
    base, ext = target.stem, target.suffix
    for n in range(2, 1000):
        alt = target.with_name(f"{base} ({n}){ext}")
        if not alt.exists(): return alt
    return target.with_name(f"{base} ({int(time.time())}){ext}")

def _has_internal(path):
    try:
        return any(p in INTERNAL_FOLDERS or p.startswith("_incoming")
                   for p in Path(path).parts)
    except Exception: return False

def source_key(url, src_type):
    return hashlib.md5(f"{src_type}:{url}".encode("utf-8")).hexdigest()[:10]

def _norm_playlist_name(name):
    return unicodedata.normalize("NFC", str(name or "")).strip().lower()

def safe_destroy(w):
    try: w.destroy()
    except Exception: pass

# ═════════════════════════════════════════════════════════════════════════════
# Locks
# ═════════════════════════════════════════════════════════════════════════════
def _is_pid_alive(pid):
    try:
        os.kill(int(pid), 0); return True
    except ProcessLookupError: return False
    except PermissionError: return True
    except Exception: return False

def _read_lock_pid(path):
    try: return int(path.read_text().strip())
    except Exception: return None

def acquire_sync_lock():
    if LOCK_FILE.exists():
        pid = _read_lock_pid(LOCK_FILE)
        if pid and _is_pid_alive(pid) and pid != os.getpid(): return False
        try: LOCK_FILE.unlink()
        except Exception: pass
    try:
        LOCK_FILE.write_text(str(os.getpid())); return True
    except Exception: return False

def release_sync_lock():
    try: LOCK_FILE.unlink()
    except Exception: pass

def is_sync_locked():
    if not LOCK_FILE.exists(): return False
    pid = _read_lock_pid(LOCK_FILE)
    return bool(pid and _is_pid_alive(pid) and pid != os.getpid())

def mark_gui_open():
    try: GUI_LOCK.write_text(str(os.getpid()))
    except Exception: pass

def mark_gui_closed():
    try: GUI_LOCK.unlink()
    except Exception: pass

def is_gui_open():
    if not GUI_LOCK.exists(): return False
    pid = _read_lock_pid(GUI_LOCK)
    return bool(pid and _is_pid_alive(pid) and pid != os.getpid())

# ═════════════════════════════════════════════════════════════════════════════
# History
# ═════════════════════════════════════════════════════════════════════════════
_history_lock = threading.Lock()

def _history_db():
    conn = sqlite3.connect(str(DB_FILE), timeout=5)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            user TEXT, action TEXT NOT NULL,
            source_name TEXT, source_url TEXT,
            service TEXT, count INTEGER DEFAULT 0, detail TEXT
        )
    """)
    conn.commit()
    return conn

def history_log(user, action, source_name=None, source_url=None,
                service=None, count=0, detail=None):
    with _history_lock:
        try:
            conn = _history_db()
            conn.execute(
                "INSERT INTO history "
                "(ts, user, action, source_name, source_url, service, count, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (datetime.now().isoformat(), user, action, source_name,
                 source_url, service, int(count), detail))
            conn.commit(); conn.close()
        except Exception as e: log(f"history_log: {e}", "WARN")

def history_get(limit=200):
    try:
        conn = _history_db()
        cur = conn.execute(
            "SELECT ts, user, action, source_name, service, count, detail "
            "FROM history ORDER BY id DESC LIMIT ?", (limit,))
        rows = cur.fetchall(); conn.close()
        return rows
    except Exception: return []

# ═════════════════════════════════════════════════════════════════════════════
# Config / State
# ═════════════════════════════════════════════════════════════════════════════
def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if CFG_FILE.exists():
        try:
            with open(CFG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e: log(f"Config: {e}", "ERROR")
    if not cfg.get("vaultune_path"):
        cfg["vaultune_path"] = str(Path(cfg["music_root"]) / "_vaultune")
    return cfg

def save_cfg(cfg):
    SCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CFG_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    tmp.replace(CFG_FILE)

def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            s.setdefault("last_sync", None)
            s.setdefault("last_summary", None)
            s.setdefault("pending_conflicts", [])
            return s
        except Exception: pass
    return {"last_sync": None, "last_summary": None, "pending_conflicts": []}

def save_state(state):
    SCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    tmp.replace(STATE_FILE)

# ═════════════════════════════════════════════════════════════════════════════
# Tags
# ═════════════════════════════════════════════════════════════════════════════
_tag_cache = {}
_tag_cache_lock = threading.Lock()

def read_tags(path):
    try:
        from mutagen import File as MF
        f = MF(str(path))
        if f is None or f.tags is None: return {}
    except Exception: return {}
    out = {}
    try:
        for fr in f.tags.getall("TXXX"):
            desc = getattr(fr, "desc", "")
            if desc.startswith(TAG_PREFIX):
                out[desc] = str(fr.text[0]) if fr.text else ""
        if out: return out
    except Exception: pass
    try:
        for k, v in f.tags.items():
            if k.startswith("----:com.apple.iTunes:VAULTUNE_"):
                name = k.split(":")[-1]
                if isinstance(v, list) and v:
                    val = v[0]
                    out[name] = val.decode("utf-8","ignore") if isinstance(val, bytes) else str(val)
                else: out[name] = str(v)
        if out: return out
    except Exception: pass
    try:
        for k in f.tags.keys():
            if str(k).upper().startswith(TAG_PREFIX):
                v = f.tags[k]
                out[str(k).upper()] = str(v[0]) if isinstance(v, list) else str(v)
    except Exception: pass
    return out

def read_tags_cached(path):
    try:
        st = os.stat(path)
        key = (str(path), st.st_mtime, st.st_size)
        with _tag_cache_lock:
            if key in _tag_cache: return _tag_cache[key]
        tags = read_tags(path)
        with _tag_cache_lock: _tag_cache[key] = tags
        return tags
    except Exception: return read_tags(path)

def invalidate_tag_cache(path=None):
    with _tag_cache_lock:
        if path is None: _tag_cache.clear()
        else:
            for k in list(_tag_cache.keys()):
                if k[0] == str(path): del _tag_cache[k]

def write_tags(path, new_tags):
    clean = {k: str(v) for k, v in new_tags.items()
             if k.startswith(TAG_PREFIX) and v is not None}
    try:
        from mutagen import File as MF
        f = MF(str(path))
        if f is None: return False
        if f.tags is None: f.add_tags()
    except Exception: return False
    try:
        from mutagen.id3 import TXXX
        if hasattr(f.tags, "getall"):
            for key in list(f.tags.keys()):
                if key.startswith("TXXX:VAULTUNE_"): del f.tags[key]
            for k, v in clean.items():
                f.tags.add(TXXX(encoding=3, desc=k, text=[v]))
            f.save(); invalidate_tag_cache(path); return True
    except Exception: pass
    try:
        from mutagen.mp4 import MP4
        if isinstance(f, MP4):
            for key in list(f.tags.keys()):
                if key.startswith("----:com.apple.iTunes:VAULTUNE_"): del f.tags[key]
            for k, v in clean.items():
                f.tags[f"----:com.apple.iTunes:{k}"] = [v.encode("utf-8")]
            f.save(); invalidate_tag_cache(path); return True
    except Exception: pass
    try:
        for key in list(f.tags.keys()):
            if str(key).upper().startswith(TAG_PREFIX): del f.tags[key]
        for k, v in clean.items(): f.tags[k] = v
        f.save(); invalidate_tag_cache(path); return True
    except Exception: return False

def scan_folder(folder):
    p = Path(folder)
    if not p.exists(): return 0, 0, []
    total = tagged = 0
    untagged = []
    for f in p.rglob("*"):
        if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
        total += 1
        if read_tags_cached(f).get(TAG_SOURCE_ID): tagged += 1
        else: untagged.append(str(f))
    return total, tagged, untagged

# ═════════════════════════════════════════════════════════════════════════════
# Jellyfin
# ═════════════════════════════════════════════════════════════════════════════
class Jellyfin:
    def __init__(self, url, key):
        self.url = (url or "").rstrip("/")
        self.key = (key or "").strip()
        self._audio_cache = {}

    def _req(self, method, path, data=None, params=None, timeout=30):
        if not self.url or not self.key:
            return False, "Konfiguration fehlt"
        u = self.url + path
        if params: u += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f'MediaBrowser Token="{self.key}"',
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(u, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
                return True, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            msgs = {401:"API-Key ungueltig",403:"Zugriff verweigert",404:"Nicht gefunden"}
            return False, f"HTTP {e.code}: {msgs.get(e.code, e.reason)}"
        except urllib.error.URLError as e:
            return False, f"Netzwerkfehler: {e.reason}"
        except Exception as e:
            return False, str(e)

    def test(self): return self._req("GET", "/System/Info")
    def users(self):
        ok, d = self._req("GET", "/Users")
        return d if ok and isinstance(d, list) else []
    def playlists(self, uid):
        ok, d = self._req("GET", f"/Users/{uid}/Items",
                          params={"Recursive":"true","IncludeItemTypes":"Playlist"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []
    def playlist_items(self, pid):
        ok, d = self._req("GET", f"/Playlists/{pid}/Items", params={"Fields":"Path"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []
    def create_playlist(self, name, uid):
        ok, d = self._req("POST", "/Playlists",
                          data={"Name":name,"UserId":uid,"IsPublic":False})
        if ok and isinstance(d, dict) and d.get("Id"): return d["Id"], None
        return None, str(d)
    def add_to_playlist(self, pid, ids):
        if not ids: return True, None
        ok, d = self._req("POST", f"/Playlists/{pid}/Items", params={"Ids": ",".join(ids)})
        return ok, (None if ok else str(d))
    def remove_from_playlist(self, pid, eids):
        if not eids: return True, None
        ok, d = self._req("DELETE", f"/Playlists/{pid}/Items", params={"EntryIds": ",".join(eids)})
        return ok, (None if ok else str(d))
    def delete_item(self, item_id):
        """Delete a Jellyfin item (works for playlists)."""
        if not self.url or not self.key:
            return False, "Konfiguration fehlt"
        u = self.url + f"/Items/{item_id}"
        headers = {"Authorization": f'MediaBrowser Token="{self.key}"'}
        req = urllib.request.Request(u, headers=headers, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return True, None
        except urllib.error.HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except Exception as e:
            return False, str(e)
    def scan(self):
        ok, _ = self._req("POST", "/Library/Refresh")
        return ok
    def all_audio(self, uid):
        if uid in self._audio_cache: return self._audio_cache[uid]
        ok, d = self._req("GET", f"/Users/{uid}/Items",
                          params={"Recursive":"true","IncludeItemTypes":"Audio","Fields":"Path"})
        items = d.get("Items", []) if ok and isinstance(d, dict) else []
        self._audio_cache[uid] = items
        return items
    def invalidate_cache(self, uid=None):
        if uid is None: self._audio_cache.clear()
        else: self._audio_cache.pop(uid, None)
    def item_by_path(self, uid, path, retries=4, wait=2):
        for i in range(retries):
            for it in self.all_audio(uid):
                if it.get("Path") == path: return it
            if i < retries - 1:
                time.sleep(wait)
                self.invalidate_cache(uid)
        return None

# ═════════════════════════════════════════════════════════════════════════════
# URL detection
# ═════════════════════════════════════════════════════════════════════════════
def detect_url(url):
    url = (url or "").strip()
    if not url: return None
    u = url.lower()

    if u.startswith("spotify:"):
        m = re.match(r"spotify:user:([^:]+):playlist:([A-Za-z0-9]+)", u)
        if m:
            return {"service":"spotify","type":"playlist","id":m.group(2),
                    "url": f"https://open.spotify.com/playlist/{m.group(2)}"}
        if u == "spotify:collection:tracks":
            return {"service":"spotify","type":"playlist","id":"liked",
                    "url":"https://open.spotify.com/collection/tracks",
                    "name":"Liked Songs"}
        parts = url.split(":")
        if len(parts) >= 3:
            kind, id_ = parts[1].lower(), parts[2]
            if kind == "track":
                return {"service":"spotify","type":"single","id":id_,
                        "url": f"https://open.spotify.com/track/{id_}"}
            if kind in ("playlist","album"):
                return {"service":"spotify","type":"playlist","id":id_,
                        "url": f"https://open.spotify.com/{kind}/{id_}"}
            if kind == "artist":
                return {"error":"Spotify Artist-URLs nicht unterstuetzt"}
            if kind == "user":
                return {"service":"spotify","type":"profile","id":id_,"url":url}
        return None

    if "youtube.com" in u or "youtu.be" in u:
        if "list=" in u:
            m = re.search(r"list=([A-Za-z0-9_-]+)", url)
            if m: return {"service":"ytmusic","type":"playlist","id":m.group(1),"url":url}
        if "/watch" in u:
            m = re.search(r"[?&]v=([A-Za-z0-9_-]+)", url)
            if m: return {"service":"ytmusic","type":"single","id":m.group(1),"url":url}
        if "youtu.be/" in u:
            m = re.search(r"youtu\.be/([A-Za-z0-9_-]+)", url)
            if m: return {"service":"ytmusic","type":"single","id":m.group(1),"url":url}
        if "/@" in u or "/channel/" in u or "/c/" in u:
            return {"error":"YouTube-Kanaele nicht unterstuetzt"}
        return None

    if "spotify.com" in u:
        if "/collection/tracks" in u:
            return {"service":"spotify","type":"playlist","id":"liked",
                    "url":"https://open.spotify.com/collection/tracks",
                    "name":"Liked Songs"}
        m = re.search(r"/user/[^/]+/playlist/([A-Za-z0-9]+)", url)
        if m:
            return {"service":"spotify","type":"playlist","id":m.group(1),"url":url}
        m = re.search(r"/(playlist|album|track)/([A-Za-z0-9]+)", url)
        if m:
            kind, id_ = m.group(1), m.group(2)
            t = "single" if kind == "track" else "playlist"
            return {"service":"spotify","type":t,"id":id_,"url":url}
        m = re.search(r"/user/([^/?#]+)", url)
        if m:
            return {"service":"spotify","type":"profile","id":m.group(1),"url":url}
        if "/artist/" in u:
            return {"error":"Spotify Artist-URLs nicht unterstuetzt"}
        return None

    if "soundcloud.com" in u:
        if "/sets/" in u:
            id_ = url.rstrip("/").split("/")[-1].split("?")[0]
            return {"service":"soundcloud","type":"playlist","id":id_,"url":url}
        parts = url.split("soundcloud.com", 1)
        if len(parts) == 2:
            path = parts[1].strip("/").split("?")[0]
            segs = [s for s in path.split("/") if s]
            if len(segs) >= 2:
                return {"service":"soundcloud","type":"single","id":segs[1],"url":url}
            return {"error":"SoundCloud-Profil-URLs nicht unterstuetzt"}
        return None

    if "music.apple.com" in u:
        if "/song/" in u:
            id_ = url.rstrip("/").split("/")[-1].split("?")[0]
            return {"service":"applemusic","type":"single","id":id_,"url":url}
        if "/playlist/" in u:
            m = re.search(r"/playlist/[^/]+/(pl\.[a-z0-9]+)", url)
            if m:
                return {"service":"applemusic","type":"playlist",
                        "id":m.group(1),"url":url}
            return {"error":"Apple Music Playlist-URL nicht erkannt"}
        if "/album/" in u:
            m = re.search(r"/album/[^/]+/(\d+)", url)
            if m:
                return {"service":"applemusic","type":"playlist",
                        "id":m.group(1),"url":url}
            return {"error":"Apple Music Album-URL nicht erkannt"}
        if "/artist/" in u:
            return {"error":"Apple Music Artist-URLs nicht unterstuetzt"}
        return None

    return None

# ═════════════════════════════════════════════════════════════════════════════
# Playlist merge / delete
# ═════════════════════════════════════════════════════════════════════════════
def delete_jellyfin_playlist(jf, playlist_id):
    """Delete a playlist from Jellyfin. Returns True on success."""
    ok, err = jf.delete_item(playlist_id)
    if not ok:
        log(f"delete_jellyfin_playlist {playlist_id}: {err}", "WARN")
    return ok

def merge_playlists(cfg, user_name, playlist_names, target_name):
    """Merge Jellyfin playlists into target.

    - Moves items from each source playlist → target (creating if needed)
    - Deletes source playlists from Jellyfin
    - Renames Vaultune sources pointing to old names → target
    - Updates TAG_PLAYLIST in local files
    Returns (ok, detail_str).
    """
    if not cfg.get("jellyfin_url") or not cfg.get("jellyfin_api_key"):
        return False, "Jellyfin nicht konfiguriert"
    jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
    user = next((u for u in cfg["users"] if u["name"] == user_name), None)
    if not user: return False, f"Nutzer '{user_name}' fehlt"

    jf_users = jf.users()
    jfu = next((u for u in jf_users if u["Name"] == user["jellyfin_user"]), None)
    if not jfu: return False, f"Jellyfin-User '{user['jellyfin_user']}' fehlt"
    uid = jfu["Id"]

    jf_playlists = {_norm_playlist_name(pl["Name"]): pl["Id"]
                    for pl in jf.playlists(uid)}

    target_norm = _norm_playlist_name(target_name)
    target_pid = jf_playlists.get(target_norm)
    if not target_pid:
        target_pid, err = jf.create_playlist(target_name, uid)
        if not target_pid:
            return False, f"Ziel-Playlist anlegen: {err}"
        jf_playlists[target_norm] = target_pid

    target_items = {it["Id"] for it in jf.playlist_items(target_pid)}

    merged = 0
    deleted = 0
    for pl_name in playlist_names:
        if _norm_playlist_name(pl_name) == target_norm:
            continue
        pid = jf_playlists.get(_norm_playlist_name(pl_name))
        if not pid: continue
        items = jf.playlist_items(pid)
        ids_to_add = [it["Id"] for it in items if it["Id"] not in target_items]
        if ids_to_add:
            ok, _ = jf.add_to_playlist(target_pid, ids_to_add)
            if ok:
                merged += len(ids_to_add)
                target_items.update(ids_to_add)
        if delete_jellyfin_playlist(jf, pid):
            deleted += 1

    # Update Vaultune sources
    old_norms = {_norm_playlist_name(n) for n in playlist_names}
    old_norms.discard(target_norm)
    src_updated = 0
    for src in user.get("sources", []):
        if _norm_playlist_name(src.get("playlist_name", "")) in old_norms:
            src["playlist_name"] = target_name
            src_updated += 1

    # Update local file tags
    folder = Path(user["path"])
    files_updated = 0
    if folder.exists() and old_norms:
        for f in folder.rglob("*"):
            if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
            tags = read_tags_cached(f)
            old_pl = tags.get(TAG_PLAYLIST, "")
            if old_pl and _norm_playlist_name(old_pl) in old_norms:
                tags[TAG_PLAYLIST] = target_name
                if write_tags(str(f), tags):
                    files_updated += 1

    save_cfg(cfg)

    history_log(user_name, "playlist_merge",
                source_name=f"{len(playlist_names)} → {target_name}",
                service=None, count=merged,
                detail=(f"{merged} Tracks, {deleted} geloescht, "
                        f"{src_updated} Quellen, {files_updated} Dateien"))

    detail = (f"Merge fertig:\n"
              f"  {merged} Titel zur Ziel-Playlist hinzugefuegt\n"
              f"  {deleted} Quell-Playlist(s) geloescht\n"
              f"  {src_updated} Vaultune-Quelle(n) umgestellt\n"
              f"  {files_updated} Datei(en) neu getaggt")
    return True, detail

# ═════════════════════════════════════════════════════════════════════════════
# Spotify profile scraper
# ═════════════════════════════════════════════════════════════════════════════
def spotify_list_user_playlists(user_id):
    url = f"https://open.spotify.com/embed/user/{user_id}"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            page = r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        if e.code == 404: return False, [], f"Spotify-User '{user_id}' nicht gefunden"
        return False, [], f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return False, [], f"Netzwerkfehler: {e}"

    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        page, re.DOTALL)
    if not m: return False, [], "Seitenstruktur unerwartet - kein __NEXT_DATA__"

    try: next_data = json.loads(html.unescape(m.group(1)))
    except Exception as e: return False, [], f"JSON-Parsing: {e}"

    candidate_paths = [
        ["props","pageProps","state","data","entity","playlistList","items"],
        ["props","pageProps","state","data","entity","publicPlaylists","items"],
        ["props","pageProps","state","data","playlistList","items"],
        ["props","pageProps","data","entity","playlistList","items"],
    ]
    items = []
    for path in candidate_paths:
        cur = next_data
        try:
            for key in path: cur = cur[key]
            if isinstance(cur, list) and cur:
                items = cur; break
        except (KeyError, TypeError):
            continue
    if not items:
        return False, [], "Keine oeffentlichen Playlists gefunden."

    playlists = []
    for item in items:
        pl_data = item.get("data") if isinstance(item, dict) else None
        if not isinstance(pl_data, dict): continue
        uri = pl_data.get("uri", "")
        if not uri.startswith("spotify:playlist:"): continue
        playlists.append({
            "id": uri.split(":")[-1],
            "name": pl_data.get("name", "(unbenannt)"),
            "tracks_count": pl_data.get("trackCount", 0),
        })
    if not playlists:
        return False, [], "Playlists gefunden, aber keine verwertbaren Daten"
    return True, playlists, None

# ═════════════════════════════════════════════════════════════════════════════
# Sources
# ═════════════════════════════════════════════════════════════════════════════
def fetch_playlist_name(url, src_type, hint_name=None):
    if hint_name: return hint_name, None
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"): return "", "yt-dlp nicht installiert"
        ok, out, err = run_cmd(
            ["yt-dlp","--no-warnings","--skip-download","--dump-single-json",
             "--flat-playlist", url], timeout=120)
        if not ok: return "", (err.strip()[:100] or "yt-dlp Fehler")
        try: return json.loads(out).get("title", ""), None
        except Exception as e: return "", f"JSON: {e}"
    if src_type == "spotify":
        if "/collection/tracks" in url or url == "spotify:collection:tracks":
            return "Liked Songs", None
        try:
            enc = urllib.parse.quote(url, safe="")
            with urllib.request.urlopen(
                f"https://open.spotify.com/oembed?url={enc}", timeout=10) as r:
                return json.loads(r.read().decode("utf-8")).get("title", ""), None
        except Exception as e: return "", str(e)
    if src_type == "applemusic":
        ok, _items, name, err = _fetch_apple_playlist(url)
        if ok and name: return name, None
        return "", (err or "Apple Music: Name nicht ableitbar")
    return "", f"Unbekannter Dienst: {src_type}"

def fetch_items(url, src_type, item_type):
    url = (url or "").strip()
    if not url: return False, [], "", "URL leer"
    if src_type in ("ytmusic","soundcloud"): return _fetch_ytdlp(url, item_type)
    if src_type == "spotify": return _fetch_spotify(url)
    if src_type == "applemusic":
        if item_type == "single": return _fetch_apple_single(url)
        return _fetch_apple_playlist(url)
    return False, [], "", f"Unbekannter Dienst: {src_type}"

def _fetch_ytdlp(url, item_type):
    if not which("yt-dlp"): return False, [], "", "yt-dlp nicht installiert"
    mode = "--no-playlist" if item_type == "single" else "--flat-playlist"
    ok, out, err = run_cmd(
        ["yt-dlp","--no-warnings","--skip-download","--dump-single-json",mode,url],
        timeout=180)
    if not ok: return False, [], "", (err.strip()[:200] or "yt-dlp Fehler")
    try: data = json.loads(out)
    except Exception as e: return False, [], "", f"JSON: {e}"
    if item_type == "playlist":
        pname = data.get("title", "")
        entries = data.get("entries") or []
        items = []
        for e in entries:
            iu = e.get("url") or e.get("webpage_url") or ""
            if not iu and e.get("id") and "youtube" in (e.get("extractor") or "").lower():
                iu = f"https://www.youtube.com/watch?v={e['id']}"
            if not iu: continue
            items.append({
                "id": e.get("id") or iu, "url": iu,
                "title": e.get("title",""),
                "artist": e.get("artist") or e.get("uploader") or e.get("channel",""),
                "album": e.get("album",""),
            })
        if not items: return False, [], pname, "Keine Eintraege gefunden"
        return True, items, pname, None
    iu = data.get("url") or data.get("webpage_url") or ""
    if not iu and data.get("id") and "youtube" in (data.get("extractor") or "").lower():
        iu = f"https://www.youtube.com/watch?v={data['id']}"
    if not iu: return False, [], "", "Keine URL ableitbar"
    return True, [{
        "id": data.get("id") or iu, "url": iu,
        "title": data.get("title",""),
        "artist": data.get("artist") or data.get("uploader") or data.get("channel",""),
        "album": data.get("album",""),
    }], "", None

def _fetch_spotify(url):
    if not which("spotdl"): return False, [], "", "spotdl nicht installiert"
    fd, tmp = tempfile.mkstemp(suffix=".spotdl", prefix="vaultune_")
    os.close(fd)
    try:
        ok, out, err = run_cmd(["spotdl","save",url,"--save-file",tmp], timeout=180)
        if not ok:
            err_l = (err or "").lower()
            if "collection/tracks" in url or "liked" in err_l or "user-auth" in err_l:
                return False, [], "Liked Songs", (
                    "Liked Songs benoetigt spotdl Login. Bitte einmalig "
                    "'spotdl --user-auth' im Terminal ausfuehren.")
            return False, [], "", (err.strip()[:200] or "spotdl Fehler")
        if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            return False, [], "", "spotdl lieferte keine Daten"
        with open(tmp, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return False, [], "", f"spotdl save: {e}"
    finally:
        try: os.unlink(tmp)
        except Exception: pass
    if isinstance(data, list):
        tracks, pname = data, ""
    elif isinstance(data, dict):
        tracks = data.get("tracks") or []
        pname = data.get("name", "")
    else:
        return False, [], "", "spotdl save Format unbekannt"
    items = []
    for t in tracks:
        tu = t.get("url") or ""
        m = re.search(r"/track/([A-Za-z0-9]+)", tu)
        tid = m.group(1) if m else (tu[:20] if tu else "")
        if not tid: continue
        artists = t.get("artists") or []
        artist = ", ".join(str(a) for a in artists) if isinstance(artists, list) else str(artists)
        items.append({
            "id": tid, "url": tu, "title": t.get("name",""),
            "artist": artist, "album": t.get("album_name",""),
        })
    if not items: return False, [], pname, "Keine Tracks gefunden"
    return True, items, pname, None

def _fetch_apple_single(url):
    parts = url.split("/")
    title = ""
    for i, p in enumerate(parts):
        if p == "song" and i + 1 < len(parts):
            title = parts[i+1].replace("-", " ").title()
            break
    tid = parts[-1].split("?")[0] if parts else url
    return True, [{"id":tid,"url":url,"title":title,"artist":"","album":""}], "", None

def _fetch_apple_playlist(url):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            page = r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return False, [], "", f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return False, [], "", f"Netzwerk: {e}"

    scripts = re.findall(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
        page, re.DOTALL)

    playlist_name = ""
    tracks = []
    for sc in scripts:
        try: d = json.loads(sc)
        except Exception: continue
        if not isinstance(d, dict): continue
        t = d.get("@type", "")
        if t == "MusicPlaylist":
            playlist_name = d.get("name", "")
            tracks = _extract_apple_tracks(d.get("track", []))
            if tracks: break
        elif t == "MusicAlbum":
            playlist_name = d.get("name", "")
            td = d.get("track", {})
            if isinstance(td, dict): td = [td]
            tracks = _extract_apple_tracks(td)
            if tracks: break

    if not tracks:
        return False, [], playlist_name, (
            "Playlist-Seite geladen, aber keine Track-Daten gefunden")

    items = []
    for t in tracks:
        item_url = t.get("url", "")
        if not item_url: continue
        m = re.search(r"/song/([^/]+)/(\d+)", item_url)
        tid = m.group(2) if m else item_url[:20]
        items.append({
            "id": tid, "url": item_url,
            "title": t.get("name", ""),
            "artist": t.get("artist", ""),
            "album": t.get("album", ""),
        })
    if not items:
        return False, [], playlist_name, "Keine Tracks in der Playlist"
    return True, items, playlist_name, None

def _extract_apple_tracks(track_data):
    if not isinstance(track_data, list): return []
    out = []
    for t in track_data:
        if not isinstance(t, dict): continue
        by_artist = t.get("byArtist")
        if isinstance(by_artist, dict): artist = by_artist.get("name", "")
        elif isinstance(by_artist, list) and by_artist:
            first = by_artist[0]
            artist = first.get("name", "") if isinstance(first, dict) else str(first)
        else: artist = str(by_artist or "")
        in_album = t.get("inAlbum")
        album = in_album.get("name", "") if isinstance(in_album, dict) else ""
        out.append({
            "name": t.get("name", ""),
            "url": t.get("url", ""),
            "artist": artist,
            "album": album,
        })
    return out

def download_track(url, src_type, per_track_dir, progress=None):
    d = Path(per_track_dir)
    try: d.mkdir(parents=True, exist_ok=True)
    except Exception as e: return False, None, f"Ordner: {e}"
    if src_type in ("ytmusic","soundcloud"):
        if not which("yt-dlp"): return False, None, "yt-dlp nicht installiert"
        ok, out, err = run_cmd(
            ["yt-dlp","-x","--audio-format","mp3","--audio-quality","0",
             "--no-playlist","--no-warnings",
             "-o", str(d / "%(title)s.%(ext)s"), url], timeout=600)
        if not ok: return False, None, (err.strip()[:200] or "Download fehlgeschlagen")
    elif src_type == "spotify":
        if not which("spotdl"): return False, None, "spotdl nicht installiert"
        ok, out, err = run_cmd(
            ["spotdl","download",url,"--output",str(d/"{title}.{ext}"),
             "--format","mp3"], timeout=600)
        if not ok: return False, None, (err.strip()[:200] or "spotdl Fehler")
    elif src_type == "applemusic":
        if not which("gamdl"): return False, None, "gamdl nicht installiert"
        ok, out, err = run_cmd(
            ["gamdl",url,"-o",str(d/"{title}.{ext}")], timeout=600)
        if not ok: return False, None, (err.strip()[:200] or "gamdl Fehler")
    else: return False, None, f"Unbekannter Dienst: {src_type}"
    files = [f for f in d.rglob("*") if f.suffix.lower() in AUDIO_EXTS]
    if not files: return False, None, "Keine Audiodatei nach Download"
    if len(files) > 1:
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        if progress: progress(f"{len(files)} Dateien - nehme neueste")
    return True, str(files[0]), None

# ═════════════════════════════════════════════════════════════════════════════
# Queue Engine
# ═════════════════════════════════════════════════════════════════════════════
def _user_action(user, field, default):
    v = user.get(field)
    if v and v not in ("__use_global__", ""): return v
    return default

def admin_target_path(cfg):
    admin_user = cfg.get("admin_user")
    if admin_user:
        u = next((u for u in cfg["users"] if u["name"] == admin_user), None)
        if u: return Path(u["path"]) / "_local_only"
    return Path(cfg["vaultune_path"])

def build_queue(cfg, progress=None):
    def p(m):
        if progress: progress(m)
    ops = []
    for user in cfg.get("users", []):
        uname = user["name"]
        folder = Path(user["path"])
        if not folder.exists():
            p(f"Nutzer {uname}: Ordner fehlt"); continue
        if not user.get("sources"): continue
        existing = {}
        for f in folder.rglob("*"):
            if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
            tags = read_tags_cached(f)
            sid = tags.get(TAG_SOURCE_ID)
            if sid: existing[sid] = {"path": str(f), "tags": tags}
        current_ids, skipped = set(), set()
        for src in user["sources"]:
            skey = source_key(src["url"], src["type"])
            label = SERVICES.get(src["type"], {}).get("label", src["type"])
            p(f"Quelle: {label}")
            ok, items, _title, err = fetch_items(src["url"], src["type"], src["item_type"])
            if not ok:
                p(f"  Fehler: {str(err)[:100]}"); skipped.add(skey); continue
            p(f"  {len(items)} Eintraege")
            for it in items:
                sid = f"{src['type']}:{it['id']}"
                current_ids.add(sid)
                if sid not in existing:
                    ops.append({
                        "type":"fetch","user":uname,"source_type":src["type"],
                        "source_id":sid,"source_key":skey,"url":it["url"],
                        "title":it.get("title",""),"artist":it.get("artist",""),
                        "album":it.get("album",""),
                        "playlist":(src.get("playlist_name") or "").strip(),
                        "local_only": src["item_type"] == "single",
                    })
        for sid, meta in existing.items():
            if sid in current_ids: continue
            tags = meta["tags"]
            if tags.get(TAG_USER) != uname: continue
            skey = tags.get(TAG_SOURCE_KEY, "")
            if skey in skipped: continue
            ops.append({
                "type":"remove","user":uname,"path":meta["path"],"source_id":sid,
                "title":tags.get(TAG_TITLE) or Path(meta["path"]).stem,
                "playlist":tags.get(TAG_PLAYLIST,""),
                "local_only":tags.get(TAG_LOCAL_ONLY) == "1",
                "file_action": _user_action(user, "removal_file_action", "tag_local_only"),
                "playlist_action": _user_action(user, "removal_playlist_action", "move_to_local_only"),
            })
    pl_updates = defaultdict(set)
    for op in ops:
        if op["type"] == "fetch" and op.get("playlist"):
            pl_updates[op["user"]].add(op["playlist"])
    for uname, pls in pl_updates.items():
        for pl in sorted(pls):
            ops.append({"type":"playlist_update","user":uname,"playlist":pl,
                        "display_only":True})
    return ops

def _do_playlist_removal(cfg, jf, jf_users, op, p):
    user = next((u for u in cfg["users"] if u["name"] == op["user"]), None)
    if not user: return
    pl_name = op.get("playlist","")
    pa = op.get("playlist_action","keep")
    if not pl_name or pa == "keep": return
    jfu = jf_users.get(user["jellyfin_user"])
    if not jfu: return
    uid = jfu["Id"]
    pls = {_norm_playlist_name(pl["Name"]): pl["Id"] for pl in jf.playlists(uid)}
    pid = pls.get(_norm_playlist_name(pl_name))
    if not pid: return
    items = jf.playlist_items(pid)
    target = next((it for it in items if it.get("Path") == op["path"]), None)
    if not target: return
    if pa == "delete":
        ok, _ = jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
        if ok: p(f"  entfernt aus {pl_name}")
    elif pa == "move_to_local_only":
        jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
        if not user.get("local_only"):
            p("  Local-Only aus - nur aus Playlist entfernt"); return
        lo_pid = pls.get(_norm_playlist_name(LOCAL_ONLY_PLAYLIST))
        if not lo_pid:
            lo_pid, _ = jf.create_playlist(LOCAL_ONLY_PLAYLIST, uid)
        if lo_pid:
            jf.add_to_playlist(lo_pid, [target["Id"]])
            p(f"  verschoben nach {LOCAL_ONLY_PLAYLIST}")

def _do_file_action(cfg, op, p):
    path = Path(op["path"])
    if not path.exists():
        p("  Datei fehlt"); return True, False
    fa = op["file_action"]
    if fa == "delete":
        try: path.unlink(); p("  geloescht"); return True, True
        except Exception as e:
            p(f"  Loeschen: {e}", "ERROR"); return False, False
    if fa == "tag_local_only":
        tags = read_tags_cached(path)
        tags[TAG_LOCAL_ONLY] = "1"
        tags[TAG_SYNCED] = datetime.now().isoformat()
        if write_tags(str(path), tags):
            p("  als Local-Only getaggt"); return True, True
        p("  Tag fehlgeschlagen", "ERROR"); return False, False
    if fa == "move_to_user_local_only":
        dest_dir = admin_target_path(cfg)
        try:
            if str(dest_dir) in str(path):
                tags = read_tags_cached(path)
                tags[TAG_LOCAL_ONLY] = "1"
                tags[TAG_SYNCED] = datetime.now().isoformat()
                write_tags(str(path), tags)
                p("  bereits im Admin-Pfad"); return True, True
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique_path(dest_dir / path.name)
            shutil.move(str(path), str(dest))
            tags = read_tags_cached(dest)
            tags[TAG_LOCAL_ONLY] = "1"
            tags[TAG_SYNCED] = datetime.now().isoformat()
            tags[TAG_USER] = cfg["admin_user"] if cfg.get("admin_user") else ""
            write_tags(str(dest), tags)
            p("  verschoben"); return True, True
        except Exception as e:
            p(f"  Verschieben: {e}", "ERROR"); return False, False
    return False, False

def _do_playlist_adds(cfg, jf, jf_users, p):
    total_added = 0
    for user in cfg.get("users", []):
        jfu = jf_users.get(user["jellyfin_user"])
        if not jfu:
            p(f"Jellyfin-User fehlt: {user['jellyfin_user']}", "WARN"); continue
        uid = jfu["Id"]
        up = Path(user["path"])
        if not up.exists(): continue
        groups = defaultdict(list); local_only = []
        for f in up.rglob("*"):
            if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
            tags = read_tags_cached(f)
            if tags.get(TAG_USER) != user["name"]: continue
            if tags.get(TAG_LOCAL_ONLY) == "1": local_only.append(str(f))
            elif tags.get(TAG_PLAYLIST):
                pl_clean = tags[TAG_PLAYLIST].strip()
                groups[pl_clean].append(str(f))
        if local_only and user.get("local_only"):
            groups[LOCAL_ONLY_PLAYLIST].extend(local_only)
        existing = {_norm_playlist_name(pl["Name"]): pl["Id"]
                    for pl in jf.playlists(uid)}
        jf.invalidate_cache(uid); jf.all_audio(uid)
        for pl_name, files in groups.items():
            norm = _norm_playlist_name(pl_name)
            pid = existing.get(norm)
            if not pid:
                pid, err = jf.create_playlist(pl_name.strip(), uid)
                if not pid:
                    p(f"Playlist {pl_name} Fehler: {err}", "ERROR"); continue
                p(f"Playlist {pl_name} angelegt")
                existing[norm] = pid
                history_log(user["name"], "playlist_created",
                            source_name=pl_name.strip(), service=None, count=0)
            existing_ids = set(it["Id"] for it in jf.playlist_items(pid))
            added = 0
            for fp in files:
                it = jf.item_by_path(uid, fp, retries=2)
                if it and it["Id"] not in existing_ids:
                    ok, _ = jf.add_to_playlist(pid, [it["Id"]])
                    if ok: added += 1; existing_ids.add(it["Id"])
            if added:
                p(f"  Playlist {pl_name}: {added} Titel"); total_added += added
    return total_added

def process_queue(cfg, state, progress=None):
    def p(msg, lvl="INFO", current=None, total=None):
        log(msg, lvl)
        if progress:
            try: progress(msg, lvl, current, total)
            except TypeError:
                try: progress(msg, lvl)
                except Exception: pass
    summary = {"fetched":0,"failed":0,"removed":0,"moved":0,
               "skipped":0,"conflicts":0,"playlists_added":0}
    try: ops = build_queue(cfg, progress=lambda m: p(m))
    except Exception as e:
        p(f"Queue-Aufbau: {e}", "ERROR"); return False, summary
    executable = [o for o in ops if not o.get("display_only")]
    fetches = [o for o in executable if o["type"] == "fetch"]
    removals = [o for o in executable if o["type"] == "remove"]
    jf = None
    if cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
    jf_users = {u["Name"]: u for u in jf.users()} if jf else {}
    if not executable:
        p("Keine Operationen - alles synchron.")
        state["last_sync"] = datetime.now().isoformat()
        state["last_summary"] = summary; save_state(state)
        return True, summary
    p(f"Queue: {len(fetches)} Downloads, {len(removals)} Entfernungen")
    total_ops = len(fetches) + len(removals); cur = 0
    fetched_by_source = defaultdict(int)
    for op in fetches:
        cur += 1
        p(f"[{cur}/{total_ops}] {op['title'] or op['source_id']}",
          current=cur, total=total_ops)
        user = next((u for u in cfg["users"] if u["name"] == op["user"]), None)
        if not user:
            p(f"  Nutzer fehlt: {op['user']}", "ERROR")
            summary["failed"] += 1; continue
        dl_hash = hashlib.md5(op["source_id"].encode()).hexdigest()[:12]
        dl_dir = Path(user["path"]) / "_incoming" / dl_hash
        ok, fp, err = download_track(op["url"], op["source_type"], str(dl_dir),
                                     progress=lambda m: p(m))
        if not ok:
            p(f"  {err}", "ERROR"); summary["failed"] += 1
            shutil.rmtree(dl_dir, ignore_errors=True); continue
        title = op.get("title") or Path(fp).stem
        artist = op.get("artist") or "Unknown Artist"
        album = op.get("album") or ""
        final_dir = Path(user["path"]) / safe_name(artist)
        if album: final_dir = final_dir / safe_name(album)
        final_path = final_dir / Path(fp).name
        if final_path.exists():
            ex_tags = read_tags_cached(final_path)
            if ex_tags.get(TAG_SOURCE_ID) == op["source_id"]:
                p(f"  bereits vorhanden: {final_path.name}")
                summary["skipped"] += 1
                shutil.rmtree(dl_dir, ignore_errors=True); continue
            conflict_dir = Path(user["path"]) / "_incoming" / "conflicts" / dl_hash
            conflict_dir.mkdir(parents=True, exist_ok=True)
            conflict_file = conflict_dir / Path(fp).name
            try:
                shutil.move(fp, conflict_file)
                shutil.rmtree(dl_dir, ignore_errors=True)
            except Exception as e:
                p(f"  Konflikt-Ablage: {e}", "ERROR"); summary["failed"] += 1; continue
            conflict = {
                "id":dl_hash,"source_id":op["source_id"],"source_type":op["source_type"],
                "source_key":op["source_key"],"user":op["user"],
                "temp_path":str(conflict_file),"proposed_path":str(final_path),
                "existing_source_id":ex_tags.get(TAG_SOURCE_ID,""),
                "title":op.get("title",""),"artist":op.get("artist",""),
                "album":op.get("album",""),"playlist":op.get("playlist",""),
                "local_only":op.get("local_only",False),
                "detected":datetime.now().isoformat(),
            }
            state.setdefault("pending_conflicts", []).append(conflict)
            p(f"  Konflikt: {final_path.name}"); summary["conflicts"] += 1
            history_log(op["user"], "conflict",
                        source_name=op.get("playlist") or op["source_id"],
                        service=op["source_type"], count=1,
                        detail=f"Konflikt: {final_path.name}")
            continue
        try:
            final_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(fp, final_path)
            shutil.rmtree(dl_dir, ignore_errors=True)
        except Exception as e:
            p(f"  Move: {e}", "ERROR"); summary["failed"] += 1; continue
        tags = {
            TAG_SOURCE:op["source_type"], TAG_SOURCE_ID:op["source_id"],
            TAG_SOURCE_KEY:op["source_key"], TAG_USER:op["user"],
            TAG_TITLE:title, TAG_ADDED:datetime.now().isoformat(),
            TAG_SYNCED:datetime.now().isoformat(),
        }
        if op["local_only"]: tags[TAG_LOCAL_ONLY] = "1"
        elif op.get("playlist"): tags[TAG_PLAYLIST] = op["playlist"].strip()
        if write_tags(str(final_path), tags):
            p(f"  {final_path.name}"); summary["fetched"] += 1
            fetched_by_source[f"{op['user']}::{op['source_key']}"] += 1
        else:
            p(f"  Tags nicht geschrieben: {final_path.name}", "WARN")
            summary["fetched"] += 1
            fetched_by_source[f"{op['user']}::{op['source_key']}"] += 1
    for combined, count in fetched_by_source.items():
        try:
            uname, skey = combined.split("::", 1)
            user = next((u for u in cfg["users"] if u["name"] == uname), None)
            if not user: continue
            src = next((s for s in user.get("sources", [])
                        if source_key(s["url"], s["type"]) == skey), None)
            if not src: continue
            history_log(uname, "sync_fetch",
                        source_name=(src.get("playlist_name") or "Einzelsong").strip(),
                        source_url=src["url"], service=src["type"], count=count)
        except Exception: pass
    for op in removals:
        if jf and op.get("playlist") and op.get("playlist_action","keep") != "keep":
            _do_playlist_removal(cfg, jf, jf_users, op, p)
    for op in removals:
        cur += 1
        p(f"[{cur}/{total_ops}] {op['title']}", current=cur, total=total_ops)
        ok, changed = _do_file_action(cfg, op, p)
        if not ok: summary["failed"] += 1
        elif changed:
            if op["file_action"] == "move_to_user_local_only": summary["moved"] += 1
            else: summary["removed"] += 1
    if jf:
        if jf.scan():
            wait = int(cfg.get("jellyfin_scan_wait", 10))
            p(f"Jellyfin-Scan - warte {wait}s"); time.sleep(wait)
        else:
            p("Jellyfin-Scan fehlgeschlagen", "WARN"); jf = None
    if jf:
        try:
            added = _do_playlist_adds(cfg, jf, jf_users, p)
            summary["playlists_added"] = added
        except Exception as e: p(f"Playlist-Update: {e}", "ERROR")
    state["last_sync"] = datetime.now().isoformat()
    state["last_summary"] = summary; save_state(state)
    if summary["failed"] > 0: p(f"Sync mit {summary['failed']} Fehler(n)")
    elif summary["conflicts"] > 0: p(f"Sync fertig - {summary['conflicts']} Konflikt(e) warten")
    else: p("Sync erfolgreich")
    return summary["failed"] == 0, summary

def apply_conflict_decisions(cfg, state, decisions, progress=None):
    def p(msg):
        log(msg, "INFO")
        if progress: progress(msg)
    conflicts = state.get("pending_conflicts", [])
    affected = set(); remaining = []
    for c in conflicts:
        decision = decisions.get(c["id"])
        if decision is None or decision == "later":
            remaining.append(c); continue
        temp = Path(c["temp_path"]); proposed = Path(c["proposed_path"])
        if not temp.exists():
            p(f"Temp fehlt: {temp}"); continue
        if decision in ("replace", "keep_both"):
            try:
                if decision == "replace" and proposed.exists(): proposed.unlink()
                target = proposed if decision == "replace" else _unique_path(proposed)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(temp), str(target))
                tags = {
                    TAG_SOURCE:c["source_type"], TAG_SOURCE_ID:c["source_id"],
                    TAG_SOURCE_KEY:c["source_key"], TAG_USER:c["user"],
                    TAG_TITLE:c["title"], TAG_ADDED:c["detected"],
                    TAG_SYNCED:datetime.now().isoformat(),
                }
                if c["local_only"]: tags[TAG_LOCAL_ONLY] = "1"
                elif c.get("playlist"): tags[TAG_PLAYLIST] = c["playlist"].strip()
                write_tags(str(target), tags); affected.add(c["user"])
                p(f"{'Ersetzt' if decision=='replace' else 'Behalten'}: {target.name}")
            except Exception as e:
                p(f"{decision}: {e}"); remaining.append(c)
        elif decision == "skip_new":
            try: temp.unlink(); p(f"Uebersprungen: {c['title']}")
            except Exception as e: p(f"Ueberspringen: {e}")
        try:
            if temp.parent.exists(): shutil.rmtree(temp.parent, ignore_errors=True)
        except Exception: pass
    state["pending_conflicts"] = remaining; save_state(state)
    if affected and cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        try:
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            if jf.scan(): time.sleep(int(cfg.get("jellyfin_scan_wait", 10)))
            jf_users = {u["Name"]: u for u in jf.users()}
            _do_playlist_adds(cfg, jf, jf_users, p)
        except Exception as e: p(f"Jellyfin-Update: {e}")
    return True

# ═════════════════════════════════════════════════════════════════════════════
# Cron
# ═════════════════════════════════════════════════════════════════════════════
def cron_write(schedule, enabled):
    try:
        ok, out, _ = run_cmd(["crontab", "-l"], timeout=15)
        lines = out.splitlines() if ok else []
    except Exception: lines = []
    lines = [l for l in lines if CRON_MARKER not in l]
    if enabled and schedule and schedule.strip():
        script = str(Path(sys.argv[0]).resolve())
        lines.append(f"{schedule} {sys.executable} {script} --cron {CRON_MARKER}")
    try:
        r = subprocess.run(["crontab","-"], input="\n".join(lines)+"\n",
                           text=True, capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception: return False

def _schedule_to_label(sched, enabled):
    if not enabled or not sched: return "Aus"
    for s, desc in CRON_SCHEDULES:
        if s == sched: return desc
    return "Aus"

def _label_to_schedule(label):
    for s, desc in CRON_SCHEDULES:
        if desc == label: return s
    return ""

# ═════════════════════════════════════════════════════════════════════════════
# Deps
# ═════════════════════════════════════════════════════════════════════════════
def check_dep(name):
    if name == "tkinter": return HAS_TK
    if name == "mutagen":
        try: import mutagen; return True
        except ImportError: return False
    return which(name)

def _pip_available():
    ok, _, _ = run_cmd([sys.executable, "-m", "pip", "--version"], timeout=10)
    return ok

def _ensure_pip():
    if _pip_available(): return True, "OK"
    try:
        r = subprocess.run(
            ["pkexec", "apt-get", "install", "-y", "python3-pip"],
            capture_output=True, text=True, timeout=300)
        if r.returncode == 0 and _pip_available():
            return True, "OK (python3-pip via apt)"
        err = (r.stderr or r.stdout).strip()[:200]
        return False, err or "python3-pip nicht installierbar"
    except FileNotFoundError:
        return False, "pkexec fehlt - manuell: sudo apt install python3-pip"
    except Exception as e: return False, str(e)

def install_dep(name, callback=None):
    dep = next((d for d in DEPS_REQUIRED + DEPS_OPTIONAL if d[0] == name), None)
    if not dep: return False, "unbekannt"
    _, pkg, kind = dep
    if callback: callback(f"Installiere {pkg} ({kind})...")
    if kind == "apt":
        try:
            r = subprocess.run(["pkexec","apt-get","install","-y",pkg],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0: return True, "OK"
            err = (r.stderr or r.stdout).strip()
            return False, err[:300] or f"apt install {pkg} fehlgeschlagen"
        except FileNotFoundError:
            return False, f"pkexec fehlt - manuell: sudo apt install {pkg}"
        except subprocess.TimeoutExpired: return False, "Timeout (apt)"
        except Exception as e: return False, f"apt: {e}"
    pip_ok, pip_msg = _ensure_pip()
    if not pip_ok: return False, f"pip nicht verfuegbar: {pip_msg}"
    errors = []
    for flags in PIP_FLAG_VARIANTS:
        try:
            r = subprocess.run(
                [sys.executable,"-m","pip","install"] + flags + [pkg],
                capture_output=True, text=True, timeout=600)
            if r.returncode == 0: return True, "OK"
            err = (r.stderr or r.stdout).strip()
            if err:
                last_line = err.split("\n")[-1].strip()
                errors.append(f"{flags[0] if flags else 'plain'}: {last_line[:120]}")
        except Exception as e: errors.append(f"pip: {e}")
    if pkg in APT_FALLBACK:
        apt_pkg = APT_FALLBACK[pkg]
        try:
            r = subprocess.run(["pkexec","apt-get","install","-y",apt_pkg],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0: return True, "OK (apt)"
            err = (r.stderr or r.stdout).strip()[:150]
            errors.append(f"apt {apt_pkg}: {err}")
        except Exception as e: errors.append(f"apt: {e}")
    return False, " | ".join(errors[-2:]) if errors else "unbekannt"

# ═════════════════════════════════════════════════════════════════════════════
# GUI
# ═════════════════════════════════════════════════════════════════════════════
if HAS_TK:
    def center(win, w, h):
        win.update_idletasks()
        x = max(0, (win.winfo_screenwidth() - w) // 2)
        y = max(0, (win.winfo_screenheight() - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")

    class MainGUI(tk.Tk):
        SETUP_STEPS = ["Abhaengigkeiten", "Jellyfin", "Pfade", "Cron"]

        def __init__(self, cfg):
            super().__init__()
            self.cfg = cfg
            self.state = load_state()
            self.title(f"{APP} {VERSION}")
            self.configure(bg=BG_MAIN)
            center(self, 1220, 820)
            self.minsize(1000, 640)

            self._queue_gen = 0
            self._sync_running = False
            self._setup_step = 0
            self._setup_first_run = not cfg.get("setup_complete")
            self._setup_deps_started = False
            self._setup_deps_done = False
            self._jf_tested = bool(cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"))
            self._scan_gen = 0
            self._sf_profile_playlists = []
            self._sf_selected_playlist = None

            self._pl_user_var = None
            self._pl_target_var = None
            self._pl_checkboxes = []
            self._pl_merge_btn = None
            self._pl_frame = None
            self._pl_gen = 0

            self._build_sidebar()
            self.main = tk.Frame(self, bg=BG_MAIN)
            self.main.pack(side="right", fill="both", expand=True)

            if not cfg.get("setup_complete"):
                self._show_setup()
            else:
                self._show_queue()

            self.protocol("WM_DELETE_WINDOW", self._on_close)

        def _build_sidebar(self):
            self.side = tk.Frame(self, bg=BG_SIDE, width=240)
            self.side.pack(side="left", fill="y")
            self.side.pack_propagate(False)
            tk.Label(self.side, text="♪", fg="#2DD4BF", bg=BG_SIDE,
                     font=("Helvetica", 32)).pack(pady=(28, 4))
            tk.Label(self.side, text=APP, fg=TEXT_LIGHT, bg=BG_SIDE,
                     font=("Helvetica", 18, "bold")).pack()
            tk.Label(self.side, text=f"v{VERSION}", fg="#94A3B8", bg=BG_SIDE,
                     font=("Helvetica", 9)).pack(pady=(2, 32))
            self.nav_buttons = {}
            for lbl, cb in [("Queue", self._show_queue),
                            ("Nutzer", self._show_users),
                            ("Playlists", self._show_playlists),
                            ("Verlauf", self._show_history),
                            ("Einstellungen", self._show_settings)]:
                b = tk.Button(self.side, text=lbl, command=cb, bg=BG_SIDE,
                              fg=TEXT_LIGHT, relief="flat", anchor="w",
                              padx=28, pady=14, font=("Helvetica", 11),
                              activebackground=ACCENT, activeforeground="white",
                              disabledforeground="#475569", bd=0,
                              highlightthickness=0)
                b.pack(fill="x", pady=1)
                self.nav_buttons[lbl] = b

        def _set_nav_enabled(self, enabled):
            st = "normal" if enabled else "disabled"
            for b in self.nav_buttons.values(): b.config(state=st)

        def _set_active_nav(self, label):
            for lbl, b in self.nav_buttons.items():
                if lbl == label: b.config(bg=ACCENT, fg="white")
                else: b.config(bg=BG_SIDE, fg=TEXT_LIGHT)

        def _show_sidebar(self):
            try:
                if not self.side.winfo_ismapped():
                    self.side.pack(side="left", fill="y")
            except Exception: pass

        def _hide_sidebar(self):
            try: self.side.pack_forget()
            except Exception: pass

        def _clear(self):
            for w in self.main.winfo_children(): safe_destroy(w)

        def _header(self, title, subtitle="", back_cb=None, right_widget=None):
            h = tk.Frame(self.main, bg=BG_MAIN)
            h.pack(fill="x", padx=40, pady=(32, 16))
            if back_cb:
                bk = tk.Button(h, text="←", command=back_cb, bg=BG_MAIN,
                               fg=TEXT_MUTED, relief="flat",
                               font=("Helvetica", 18), padx=4, pady=0,
                               activebackground=BG_MAIN, activeforeground=TEXT)
                bk.pack(side="left", padx=(0, 16))
            left = tk.Frame(h, bg=BG_MAIN); left.pack(side="left")
            tk.Label(left, text=title, bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica", 22, "bold")).pack(anchor="w")
            if subtitle:
                tk.Label(left, text=subtitle, bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica", 10)).pack(anchor="w", pady=(2, 0))
            if right_widget:
                right_widget.pack(side="right", pady=8)
            return h

        def _on_close(self):
            if self._sync_running:
                if not messagebox.askyesno("Beenden", "Sync laeuft. Beenden?"):
                    return
            self.destroy()

        # ─── SETUP SCREEN ───
        def _show_setup(self, reset=True):
            if reset:
                self._setup_step = 0
                self._setup_deps_started = False
                self._setup_deps_done = False
            self._set_nav_enabled(False)
            self._hide_sidebar()
            self._render_setup()

        def _render_setup(self):
            self._clear()
            hdr = tk.Frame(self.main, bg=BG_SIDE, height=76)
            hdr.pack(fill="x"); hdr.pack_propagate(False)
            tk.Label(hdr, text=f"{APP} Setup", fg=TEXT_LIGHT, bg=BG_SIDE,
                     font=("Helvetica", 17, "bold")).pack(side="left", padx=28, pady=20)
            tk.Label(hdr, text=f"Schritt {self._setup_step+1}/{len(self.SETUP_STEPS)}: "
                               f"{self.SETUP_STEPS[self._setup_step]}",
                     fg="#94A3B8", bg=BG_SIDE,
                     font=("Helvetica", 11)).pack(side="right", padx=28)

            self.body = tk.Frame(self.main, bg=BG_MAIN)
            self.body.pack(fill="both", expand=True, padx=40, pady=28)
            self._render_setup_step()

            ft = tk.Frame(self.main, bg=BG_MAIN)
            ft.pack(fill="x", padx=40, pady=20)
            if self._setup_step > 0:
                tk.Button(ft, text="← Zurueck", command=self._setup_prev,
                          bg=BG_ENTRY, fg=TEXT, relief="flat",
                          padx=18, pady=10, font=("Helvetica", 10)).pack(side="left")
            if not self._setup_first_run:
                tk.Button(ft, text="Abbrechen", command=self._setup_cancel,
                          bg=BG_ENTRY, fg=TEXT, relief="flat",
                          padx=18, pady=10, font=("Helvetica", 10)).pack(side="left", padx=8)
            txt = "Fertig" if self._setup_step == len(self.SETUP_STEPS)-1 else "Weiter →"
            self.setup_next_btn = tk.Button(ft, text=txt, command=self._setup_next,
                                            bg=ACCENT, fg="white", relief="flat",
                                            padx=24, pady=10,
                                            font=("Helvetica", 10, "bold"))
            self.setup_next_btn.pack(side="right")
            self._validate_setup()
            if self._setup_step == 0:
                self._run_setup_deps()

        def _render_setup_step(self):
            if self._setup_step == 0: self._setup_step_0()
            elif self._setup_step == 1: self._setup_step_1()
            elif self._setup_step == 2: self._setup_step_2()
            elif self._setup_step == 3: self._setup_step_3()

        def _validate_setup(self):
            ok = True
            if self._setup_step == 0:
                ok = (self._setup_deps_done and
                      all(check_dep(n) for n,_,_ in DEPS_REQUIRED) and HAS_TK)
            elif self._setup_step == 1:
                ok = bool(self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"))
            elif self._setup_step == 2:
                ok = bool(self.cfg.get("music_root"))
            self.setup_next_btn.config(state=("normal" if ok else "disabled"))

        def _setup_persist(self):
            try:
                if self._setup_step == 1:
                    self.cfg["jellyfin_url"] = self.su_url_e.get().strip()
                    self.cfg["jellyfin_api_key"] = self.su_key_e.get().strip()
                elif self._setup_step == 2:
                    self.cfg["music_root"] = self.su_mr_e.get().strip() or self.cfg["music_root"]
                    vp = self.su_vp_e.get().strip()
                    self.cfg["vaultune_path"] = vp or str(Path(self.cfg["music_root"]) / "_vaultune")
                elif self._setup_step == 3:
                    label = self.su_sched_label.get()
                    sched = _label_to_schedule(label)
                    if sched:
                        self.cfg["cron_enabled"] = True
                        self.cfg["cron_schedule"] = sched
                    else:
                        self.cfg["cron_enabled"] = False
                save_cfg(self.cfg)
            except Exception as e: log(f"persist: {e}", "WARN")

        def _setup_prev(self):
            self._setup_persist()
            if self._setup_step > 0:
                self._setup_step -= 1
                self._render_setup()

        def _setup_next(self):
            self._setup_persist()
            if self._setup_step == len(self.SETUP_STEPS)-1:
                self._setup_finish(); return
            self._setup_step += 1
            self._render_setup()

        def _setup_finish(self):
            self.cfg["setup_complete"] = True
            save_cfg(self.cfg)
            cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            self._setup_first_run = False
            self._set_nav_enabled(True)
            self._show_sidebar()
            self._show_queue()

        def _setup_cancel(self):
            self._set_nav_enabled(True)
            self._show_sidebar()
            self._show_settings()

        def _setup_step_0(self):
            tk.Label(self.body, text="Abhaengigkeiten", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica", 16, "bold")).pack(anchor="w")
            tk.Label(self.body, text="Fehlende Tools werden automatisch installiert.",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(4, 16))
            self.su_dep_rows = {}
            f1 = tk.Frame(self.body, bg=BG_CARD, highlightthickness=1,
                          highlightbackground=BORDER)
            f1.pack(fill="x")
            for name, pkg, kind in DEPS_REQUIRED:
                self._setup_dep_row(name, pkg, kind, f1)
            tk.Label(self.body, text="Optional (Spotify / Apple Music):",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(anchor="w", pady=(14, 4))
            f2 = tk.Frame(self.body, bg=BG_CARD, highlightthickness=1,
                          highlightbackground=BORDER)
            f2.pack(fill="x")
            for name, pkg, kind in DEPS_OPTIONAL:
                self._setup_dep_row(name, pkg, kind, f2)
            tk.Label(self.body, text="tkinter: " + ("OK" if HAS_TK else "FEHLT"),
                     bg=BG_MAIN, fg=(SUCCESS if HAS_TK else ERROR),
                     font=("Helvetica", 10)).pack(anchor="w", pady=(14, 4))
            self.su_log = tk.Text(self.body, height=9, bg="#0F172A", fg="#94A3B8",
                                   relief="flat", font=("Monospace", 9))
            self.su_log.pack(fill="x", pady=(10, 0))

        def _setup_dep_row(self, name, pkg, kind, parent):
            row = tk.Frame(parent, bg=BG_CARD); row.pack(fill="x", padx=14, pady=7)
            tk.Label(row, text=name, width=12, anchor="w", bg=BG_CARD, fg=TEXT,
                     font=("Helvetica", 10)).pack(side="left")
            tk.Label(row, text=f"({kind}: {pkg})", anchor="w", bg=BG_CARD,
                     fg=TEXT_MUTED, font=("Helvetica", 9)).pack(side="left")
            lbl = tk.Label(row, text="...", bg=BG_CARD, fg=TEXT_MUTED,
                           font=("Helvetica", 10))
            lbl.pack(side="right")
            self.su_dep_rows[name] = lbl
            if check_dep(name): lbl.config(text="OK", fg=SUCCESS)

        def _run_setup_deps(self):
            if self._setup_deps_started: return
            self._setup_deps_started = True
            self._setup_deps_done = False
            def ui(fn):
                try: self.after(0, fn)
                except tk.TclError: pass
            def cb(msg):
                def do():
                    try:
                        self.su_log.insert("end", msg + "\n"); self.su_log.see("end")
                    except tk.TclError: pass
                ui(do)
            def work():
                for name, pkg, kind in DEPS_REQUIRED + DEPS_OPTIONAL:
                    lbl = self.su_dep_rows.get(name)
                    if lbl is None: continue
                    ui(lambda l=lbl: l.config(text="pruefe...", fg=TEXT_MUTED))
                    if check_dep(name):
                        ui(lambda l=lbl: l.config(text="OK", fg=SUCCESS)); continue
                    ui(lambda l=lbl: l.config(text="installiere...", fg=WARN))
                    ok, msg = install_dep(name, callback=cb)
                    if ok: ui(lambda l=lbl: l.config(text="OK", fg=SUCCESS))
                    else:
                        ui(lambda l=lbl, m=msg: l.config(
                            text=f"FEHLER: {str(m)[:120]}", fg=ERROR))
                        cb(f"{name}: {msg}")
                self._setup_deps_done = True
                ui(self._validate_setup)
            threading.Thread(target=work, daemon=True).start()

        def _setup_step_1(self):
            tk.Label(self.body, text="Jellyfin-Verbindung", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica", 16, "bold")).pack(anchor="w")
            tk.Label(self.body, text="Server-URL und API-Key (Dashboard -> API-Keys).",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(4, 16))
            tk.Label(self.body, text="Server-URL", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            self.su_url_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                     font=("Helvetica", 12))
            self.su_url_e.insert(0, self.cfg.get("jellyfin_url", ""))
            self.su_url_e.pack(fill="x", pady=(4, 14), ipady=6)
            tk.Label(self.body, text="API-Key", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            self.su_key_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                     font=("Helvetica", 12))
            self.su_key_e.insert(0, self.cfg.get("jellyfin_api_key", ""))
            self.su_key_e.pack(fill="x", pady=(4, 14), ipady=6)
            self.su_status = tk.Label(self.body, text="", bg=BG_MAIN, fg=TEXT_MUTED,
                                      font=("Helvetica", 10))
            self.su_status.pack(anchor="w", pady=10)
            tk.Button(self.body, text="Verbindung testen", command=self._test_jf,
                      bg=ACCENT, fg="white", relief="flat",
                      padx=18, pady=8, font=("Helvetica", 10, "bold")).pack(anchor="w")
            if self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"):
                self.after(300, self._test_jf)

        def _test_jf(self):
            url = self.su_url_e.get().strip()
            key = self.su_key_e.get().strip()
            if not url or not key:
                self.su_status.config(text="✗ URL und Key erforderlich", fg=ERROR); return
            self.su_status.config(text="Teste...", fg=TEXT_MUTED)
            self.update_idletasks()
            ok, d = Jellyfin(url, key).test()
            if ok:
                self.cfg["jellyfin_url"] = url
                self.cfg["jellyfin_api_key"] = key
                self.su_status.config(
                    text=f"✓ {d.get('ServerName','?')} {d.get('Version','')}",
                    fg=SUCCESS)
            else:
                self.su_status.config(text=f"✗ {d}", fg=ERROR)
            self._validate_setup()

        def _setup_step_2(self):
            tk.Label(self.body, text="Pfade", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica", 16, "bold")).pack(anchor="w")
            tk.Label(self.body,
                     text="Musik-Root: nur Audio. Vaultune-Pfad: Admin-Ablage. "
                          "Pfad direkt eintippen oder einfuegen.",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(4, 16))
            tk.Label(self.body, text="Musik-Root", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10, "bold")).pack(anchor="w")
            self.su_mr_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                    font=("Helvetica", 12))
            self.su_mr_e.insert(0, self.cfg["music_root"])
            self.su_mr_e.pack(fill="x", pady=(4, 20), ipady=8)
            tk.Label(self.body, text="Vaultune-Pfad (Admin-Ablage)",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10, "bold")).pack(anchor="w")
            self.su_vp_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                    font=("Helvetica", 12))
            self.su_vp_e.insert(0, self.cfg["vaultune_path"])
            self.su_vp_e.pack(fill="x", pady=(4, 8), ipady=8)
            tk.Label(self.body,
                     text="Beispiele:  ~/Music/Vaultune    oder    /mnt/data/music",
                     bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9)).pack(anchor="w")

        def _setup_step_3(self):
            tk.Label(self.body, text="Cron", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica", 16, "bold")).pack(anchor="w")
            tk.Label(self.body,
                     text="Automatischer Sync (gleicher Lauf wie Button). "
                          "Bei offenem Fenster wird Cron uebersprungen.",
                     bg=BG_MAIN, fg=TEXT_MUTED, wraplength=600,
                     justify="left").pack(anchor="w", pady=(4, 16))
            tk.Label(self.body, text="Intervall", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10, "bold")).pack(anchor="w")
            current_label = _schedule_to_label(
                self.cfg.get("cron_schedule", "0 4 * * *"),
                self.cfg.get("cron_enabled", True))
            self.su_sched_label = tk.StringVar(value=current_label)
            labels = [desc for _, desc in CRON_SCHEDULES]
            cb = ttk.Combobox(self.body, textvariable=self.su_sched_label,
                              values=labels, state="readonly",
                              font=("Helvetica", 11))
            cb.pack(fill="x", pady=(4, 8), ipady=6)
            self._su_cb = cb

        # ─── QUEUE SCREEN ───
        def _show_queue(self):
            if self._sync_running: return
            if not self.cfg.get("setup_complete"): return
            self._clear()
            self._set_active_nav("Queue")
            self._queue_gen += 1; gen = self._queue_gen
            btn = tk.Button(self.main, text="Jetzt synchronisieren",
                            command=self._sync, bg=ACCENT, fg="white",
                            relief="flat", padx=22, pady=10,
                            font=("Helvetica", 11, "bold"))
            self._header("Queue", "Ausstehende Operationen", right_widget=btn)
            self._conflict_banner()
            self.queue_frame = tk.Frame(self.main, bg=BG_CARD,
                                        highlightthickness=1,
                                        highlightbackground=BORDER)
            self.queue_frame.pack(fill="both", expand=True, padx=40, pady=(0, 16))
            tk.Label(self.queue_frame, text="Lade Quellen...", bg=BG_CARD,
                     fg=TEXT_MUTED, font=("Helvetica", 11)).pack(pady=60)
            self.log_box = tk.Text(self.main, height=7, bg="#0F172A",
                                    fg="#94A3B8", relief="flat",
                                    font=("Monospace", 9))
            self.log_box.pack(fill="x", padx=40, pady=(0, 24))
            last = self.state.get("last_sync", "-")
            self.log_box.insert("end", f"Bereit. Letzter Sync: {last}\n")
            threading.Thread(target=self._build_queue_bg, args=(gen,),
                             daemon=True).start()

        def _conflict_banner(self):
            if not self.state.get("pending_conflicts"): return
            n = len(self.state["pending_conflicts"])
            banner = tk.Frame(self.main, bg=WARN)
            banner.pack(fill="x", padx=40, pady=(0, 12))
            tk.Label(banner, text=f"⚠ {n} Konflikt(e) ausstehend", bg=WARN,
                     fg="white", font=("Helvetica", 10, "bold")).pack(
                side="left", padx=16, pady=10)
            tk.Button(banner, text="Aufloesen", command=self._show_conflicts_screen,
                      bg="white", fg=TEXT, relief="flat",
                      padx=14, pady=5).pack(side="right", padx=16, pady=8)

        def _build_queue_bg(self, gen):
            try: ops = build_queue(self.cfg)
            except Exception as e:
                log(f"build_queue: {e}", "ERROR")
                try: self.after(0, lambda: self._queue_error(gen, str(e)))
                except tk.TclError: pass
                return
            try: self.after(0, lambda: self._render_queue(gen, ops))
            except tk.TclError: pass

        def _queue_error(self, gen, msg):
            if gen != self._queue_gen: return
            try:
                if not self.queue_frame.winfo_exists(): return
            except Exception: return
            for w in self.queue_frame.winfo_children(): safe_destroy(w)
            tk.Label(self.queue_frame, text=f"✗ Queue-Fehler: {msg}",
                     bg=BG_CARD, fg=ERROR).pack(pady=40)

        def _render_queue(self, gen, ops):
            if gen != self._queue_gen: return
            try:
                if not self.queue_frame.winfo_exists(): return
            except Exception: return
            for w in self.queue_frame.winfo_children(): safe_destroy(w)
            if not ops:
                tk.Label(self.queue_frame,
                         text="✓ Keine ausstehenden Operationen - alles synchron.",
                         bg=BG_CARD, fg=SUCCESS,
                         font=("Helvetica", 12)).pack(pady=60)
                return
            fetches = [o for o in ops if o["type"] == "fetch"]
            removes = [o for o in ops if o["type"] == "remove"]
            pl_upd = [o for o in ops if o["type"] == "playlist_update"]
            tk.Label(self.queue_frame,
                     text=f"{len(fetches)} Download(s), {len(removes)} "
                          f"Entfernung(en), {len(pl_upd)} Playlist-Update(s)",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w", padx=20, pady=(14, 8))
            lb = tk.Frame(self.queue_frame, bg=BG_CARD)
            lb.pack(fill="both", expand=True, padx=10, pady=4)
            for op in ops[:200]:
                row = tk.Frame(lb, bg=BG_CARD)
                row.pack(fill="x", padx=10, pady=4)
                if op["type"] == "fetch":
                    icon, color = "⬇", ACCENT
                    title = op.get("title") or op.get("source_id")
                elif op["type"] == "remove":
                    icon, color = "✖", WARN
                    title = op.get("title") or Path(op.get("path","?")).name
                else:
                    icon, color = "↻", SUCCESS
                    title = f"Playlist: {op.get('playlist','?')}"
                tk.Label(row, text=icon, bg=BG_CARD, fg=color,
                         font=("Helvetica", 14), width=2).pack(side="left")
                tk.Label(row, text=title, bg=BG_CARD, fg=TEXT,
                         font=("Helvetica", 10), anchor="w").pack(
                    side="left", padx=8, fill="x", expand=True)
                tk.Label(row, text=op["user"], bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica", 9)).pack(side="right")
            if len(ops) > 200:
                tk.Label(lb, text=f"... und {len(ops)-200} weitere",
                         bg=BG_CARD, fg=TEXT_MUTED).pack(pady=8)

        def _sync(self):
            if self._sync_running: return
            if not acquire_sync_lock():
                messagebox.showwarning("Sync laeuft bereits",
                    "Ein Sync laeuft gerade (evtl. durch Cron). Bitte warten.")
                return
            self._sync_running = True
            self._set_nav_enabled(False)
            self._clear()
            self._header("Sync laeuft", "Bitte warten...")
            pf = tk.Frame(self.main, bg=BG_MAIN)
            pf.pack(fill="x", padx=40, pady=(0, 12))
            self.progress_bar = ttk.Progressbar(pf, mode="determinate", maximum=100)
            self.progress_bar.pack(fill="x")
            self.progress_label = tk.Label(pf, text="Vorbereitung...", bg=BG_MAIN,
                                           fg=TEXT_MUTED, font=("Helvetica", 9))
            self.progress_label.pack(anchor="w", pady=(6, 0))
            self.progress = tk.Text(self.main, bg="#0F172A", fg="#94A3B8",
                                    relief="flat", font=("Monospace", 10))
            self.progress.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            def cb(msg, lvl="INFO", current=None, total=None):
                def do():
                    try:
                        if not self.progress.winfo_exists(): return
                        self.progress.insert("end", msg + "\n")
                        self.progress.see("end")
                        if lvl == "ERROR":
                            self.progress.tag_add("err","end-2l","end-1c")
                            self.progress.tag_config("err", foreground=ERROR)
                        if current is not None and total:
                            self.progress_bar["maximum"] = total
                            self.progress_bar["value"] = current
                            self.progress_label.config(text=f"{current} / {total}")
                    except Exception: pass
                try: self.after(0, do)
                except tk.TclError: pass
            def work():
                try: process_queue(self.cfg, self.state, cb)
                except Exception as e:
                    log(f"process_queue: {e}", "ERROR")
                    cb(f"Fehler: {e}", "ERROR")
                finally:
                    release_sync_lock()
                try: self.after(0, self._sync_done)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _sync_done(self):
            self._sync_running = False
            self._set_nav_enabled(True)
            self.state = load_state()
            if self.state.get("pending_conflicts"):
                self._show_conflicts_screen()
            else:
                self._show_queue()

        # ─── USERS SCREEN ───
        def _show_users(self):
            if self._sync_running: return
            self._clear()
            self._set_active_nav("Nutzer")
            b = tk.Button(self.main, text="+ Nutzer hinzufuegen",
                          command=self._show_user_form, bg=ACCENT, fg="white",
                          relief="flat", padx=22, pady=10,
                          font=("Helvetica", 11, "bold"))
            self._header("Nutzer", "Jellyfin-Benutzer + Pfad + Quellen",
                         right_widget=b)
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            if not self.cfg["users"]:
                tk.Label(wrap, text="Noch keine Nutzer angelegt.",
                         bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica", 12)).pack(pady=60)
                return
            for u in self.cfg["users"]:
                self._render_user_row(wrap, u)

        def _render_user_row(self, parent, user):
            row = tk.Frame(parent, bg=BG_CARD)
            row.pack(fill="x", padx=20, pady=10)
            tk.Label(row, text=user["name"], width=18, anchor="w",
                     bg=BG_CARD, fg=TEXT,
                     font=("Helvetica", 11, "bold")).pack(side="left")
            tk.Label(row, text=f"{len(user.get('sources',[]))} Quelle(n)",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(side="left", padx=10)
            tk.Label(row, text=user["path"], bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(side="left", padx=10)
            tk.Button(row, text="Loeschen", bg=BG_ENTRY, fg=ERROR,
                      relief="flat", padx=12, pady=4,
                      command=lambda uu=user: self._del_user(uu)).pack(side="right", padx=4)
            tk.Button(row, text="Quellen", bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=12, pady=4,
                      command=lambda uu=user: self._show_user_sources(uu["name"])
                      ).pack(side="right")

        def _del_user(self, user):
            if not messagebox.askyesno("Loeschen",
                    f"Nutzer {user['name']} entfernen? Dateien bleiben auf Platte."):
                return
            self.cfg["users"] = [u for u in self.cfg["users"]
                                 if u["name"] != user["name"]]
            save_cfg(self.cfg); self._show_users()

        def _show_user_form(self):
            if not self.cfg.get("jellyfin_url"):
                messagebox.showwarning("Jellyfin",
                    "Zuerst Jellyfin in Einstellungen konfigurieren."); return
            jf = Jellyfin(self.cfg["jellyfin_url"], self.cfg["jellyfin_api_key"])
            ok, d = jf.test()
            if not ok:
                messagebox.showerror("Jellyfin", f"Verbindung: {d}"); return
            jf_users = jf.users()
            if not jf_users:
                messagebox.showwarning("Jellyfin","Keine Benutzer gefunden."); return
            self._jf_users_cache = jf_users
            self._clear()
            self._scan_gen += 1

            self._header("Nutzer hinzufuegen",
                         "Jellyfin-Benutzer + Pfad + Aktionen", back_cb=self._show_users)

            wrap = tk.Frame(self.main, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))

            tk.Label(wrap, text="Jellyfin-Benutzer", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            self.uf_jf_v = tk.StringVar()
            cb = ttk.Combobox(wrap, textvariable=self.uf_jf_v,
                              values=[u["Name"] for u in jf_users],
                              state="readonly", font=("Helvetica", 10))
            cb.pack(fill="x", pady=(4, 16), ipady=4)
            cb.bind("<<ComboboxSelected>>", self._uf_on_user)

            tk.Label(wrap, text="Lokaler Pfad", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            pr = tk.Frame(wrap, bg=BG_MAIN); pr.pack(fill="x", pady=(4, 8))
            self.uf_path_e = tk.Entry(pr, bg=BG_CARD, fg=TEXT, relief="flat",
                                      font=("Helvetica", 11))
            self.uf_path_e.pack(side="left", fill="x", expand=True, ipady=6)
            tk.Button(pr, text="Waehlen", command=self._uf_pick,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=14, pady=6).pack(side="left", padx=8)
            self.uf_detect_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.uf_detect_frame.pack(fill="x", pady=8)

            self.uf_lo_v = tk.BooleanVar(value=True)
            tk.Checkbutton(wrap, text="Local-Only-Playlist aktiv",
                           variable=self.uf_lo_v, bg=BG_MAIN, fg=TEXT,
                           font=("Helvetica", 11),
                           activebackground=BG_MAIN).pack(anchor="w", pady=(6, 12))

            tk.Label(wrap, text="Datei-Aktion bei Entfernung",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10, "bold")).pack(anchor="w", pady=(8, 4))
            self.uf_rf_v = tk.StringVar(value="tag_local_only")
            ttk.Combobox(wrap, textvariable=self.uf_rf_v,
                         values=REMOVAL_FILE_ACTIONS,
                         state="readonly", font=("Helvetica", 10)).pack(
                fill="x", ipady=4)

            tk.Label(wrap, text="Playlist-Aktion bei Entfernung",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10, "bold")).pack(anchor="w", pady=(14, 4))
            self.uf_rp_v = tk.StringVar(value="move_to_local_only")
            ttk.Combobox(wrap, textvariable=self.uf_rp_v,
                         values=REMOVAL_PLAYLIST_ACTIONS,
                         state="readonly", font=("Helvetica", 10)).pack(
                fill="x", ipady=4)

            bt = tk.Frame(wrap, bg=BG_MAIN)
            bt.pack(fill="x", pady=20)
            tk.Button(bt, text="Abbrechen", command=self._show_users,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=18, pady=10, font=("Helvetica", 10)).pack(side="left")
            tk.Button(bt, text="Nutzer anlegen", command=self._uf_save,
                      bg=ACCENT, fg="white", relief="flat",
                      padx=22, pady=10,
                      font=("Helvetica", 11, "bold")).pack(side="right")

        def _uf_on_user(self, e=None):
            name = self.uf_jf_v.get()
            base = Path(self.cfg["music_root"]) / name
            self.uf_path_e.delete(0, "end"); self.uf_path_e.insert(0, str(base))
            self._uf_detect()

        def _uf_pick(self):
            d = filedialog.askdirectory(
                initialdir=self.uf_path_e.get() or str(Path.home()))
            if d:
                self.uf_path_e.delete(0, "end"); self.uf_path_e.insert(0, d)
                self._uf_detect()

        def _uf_detect(self):
            for w in self.uf_detect_frame.winfo_children(): safe_destroy(w)
            p = self.uf_path_e.get().strip()
            if not p or not Path(p).exists(): return
            self._scan_gen += 1; gen = self._scan_gen
            tk.Label(self.uf_detect_frame, text="Scanne Ordner...", bg=BG_MAIN,
                     fg=TEXT_MUTED, font=("Helvetica", 9)).pack(anchor="w")
            def work():
                try: result = scan_folder(p)
                except Exception: result = None
                try: self.after(0, lambda: self._uf_render_detect(result, gen))
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _uf_render_detect(self, result, gen):
            if gen != self._scan_gen: return
            try:
                if not self.uf_detect_frame.winfo_exists(): return
            except Exception: return
            for w in self.uf_detect_frame.winfo_children(): safe_destroy(w)
            if result is None:
                tk.Label(self.uf_detect_frame, text="✗ Scan fehlgeschlagen",
                         bg=BG_MAIN, fg=ERROR).pack(anchor="w"); return
            total, tagged, untagged = result
            if total == 0: return
            tk.Label(self.uf_detect_frame,
                     text=f"⚠ {total} Datei(en): {tagged} getaggt, "
                          f"{len(untagged)} ohne Tags",
                     bg=BG_MAIN, fg=WARN,
                     font=("Helvetica", 10, "bold")).pack(anchor="w")
            self.uf_handle_v = tk.StringVar(value="keep")
            for val, lbl in [("keep","Behalten und zuordnen"),
                             ("ignore","Ignorieren"),
                             ("localonly","Zu Local-Only verschieben")]:
                tk.Radiobutton(self.uf_detect_frame, text=lbl, value=val,
                               variable=self.uf_handle_v, bg=BG_MAIN,
                               fg=TEXT, font=("Helvetica", 10),
                               activebackground=BG_MAIN).pack(anchor="w")

        def _uf_save(self):
            name = self.uf_jf_v.get().strip()
            path = self.uf_path_e.get().strip()
            if not name or not path:
                messagebox.showwarning("Fehler",
                    "Jellyfin-Benutzer und Pfad erforderlich."); return
            if any(u["name"] == name for u in self.cfg["users"]):
                messagebox.showwarning("Fehler",
                    f"Nutzer {name} existiert."); return
            jfu = next((u for u in self._jf_users_cache if u["Name"] == name), None)
            is_admin = bool(jfu and jfu.get("Policy", {}).get("IsAdministrator"))
            if is_admin and self.cfg.get("admin_user") == name:
                if not messagebox.askyesno("Admin-Konflikt",
                        f"{name} ist Jellyfin-Admin und aktuell Vaultune-Admin. Fortfahren?"):
                    return
            try: Path(path).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                messagebox.showerror("Fehler", f"Ordner: {e}"); return
            handling = getattr(self, "uf_handle_v", None)
            handling = handling.get() if handling else "keep"
            user = {
                "name": name, "jellyfin_user": name, "path": path,
                "local_only": self.uf_lo_v.get(),
                "removal_file_action": self.uf_rf_v.get(),
                "removal_playlist_action": self.uf_rp_v.get(),
                "sources": [],
            }
            self.cfg["users"].append(user)
            if handling == "localonly":
                try:
                    dest = admin_target_path(self.cfg)
                    dest.mkdir(parents=True, exist_ok=True)
                    moved = 0
                    for f in Path(path).rglob("*"):
                        if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
                        if not read_tags_cached(f).get(TAG_SOURCE_ID):
                            shutil.move(str(f), str(_unique_path(dest / f.name)))
                            moved += 1
                    messagebox.showinfo("Fertig", f"{moved} Datei(en) verschoben.")
                except Exception as e:
                    messagebox.showwarning("Warnung", f"Verschieben: {e}")
            save_cfg(self.cfg)
            self._show_users()

        # ─── SOURCES SCREEN ───
        def _show_user_sources(self, user_name):
            user = next((u for u in self.cfg["users"] if u["name"] == user_name), None)
            if not user:
                self._show_users(); return
            self._clear()
            b = tk.Button(self.main, text="+ Quelle hinzufuegen",
                          command=lambda: self._show_source_form(user_name),
                          bg=ACCENT, fg="white", relief="flat",
                          padx=22, pady=10,
                          font=("Helvetica", 11, "bold"))
            self._header(f"Quellen - {user_name}",
                         "Verwaltete Quellen", back_cb=self._show_users,
                         right_widget=b)
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            if not user.get("sources"):
                tk.Label(wrap, text="Keine Quellen.", bg=BG_CARD,
                         fg=TEXT_MUTED, font=("Helvetica", 12)).pack(pady=60)
                return
            for idx, s in enumerate(user["sources"]):
                self._render_source_row(wrap, user_name, idx, s)

        def _render_source_row(self, parent, user_name, idx, s):
            row = tk.Frame(parent, bg=BG_CARD)
            row.pack(fill="x", padx=20, pady=8)
            icon = "♫" if s["item_type"] == "playlist" else "♪"
            tk.Label(row, text=icon, bg=BG_CARD, fg=ACCENT,
                     font=("Helvetica", 18), width=2).pack(side="left", pady=4)
            display = s.get("playlist_name") or "(ohne Namen)"
            tk.Label(row, text=display, bg=BG_CARD, fg=TEXT,
                     font=("Helvetica", 11, "bold"),
                     anchor="w").pack(side="left", padx=10,
                                       fill="x", expand=True)
            svc_label = SERVICES.get(s["type"], {}).get("label", s["type"])
            tk.Label(row, text=svc_label, bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(side="left", padx=6)
            tk.Button(row, text="×", bg=BG_CARD, fg=ERROR,
                      relief="flat", padx=8, pady=0,
                      font=("Helvetica", 16, "bold"),
                      activebackground=BG_CARD,
                      command=lambda i=idx: self._remove_source(user_name, i)
                      ).pack(side="right")

        def _remove_source(self, user_name, idx):
            if not messagebox.askyesno("Entfernen","Quelle wirklich entfernen?"):
                return
            user = next((u for u in self.cfg["users"] if u["name"] == user_name), None)
            if not user or idx >= len(user["sources"]): return
            src = user["sources"][idx]
            user["sources"].pop(idx)
            save_cfg(self.cfg)
            history_log(user_name, "source_removed",
                        source_name=(src.get("playlist_name") or "Einzelsong").strip(),
                        source_url=src["url"], service=src["type"], count=0)
            self._show_user_sources(user_name)

        def _show_source_form(self, user_name):
            user = next((u for u in self.cfg["users"] if u["name"] == user_name), None)
            if not user:
                self._show_users(); return
            self._clear()
            self._sf_detected = None
            self._sf_name_var = tk.StringVar()
            self._sf_name_fetch_gen = 0
            self._sf_profile_playlists = []
            self._sf_profile_gen = 0

            self._header(f"Quelle hinzufuegen - {user_name}",
                         "URL einfuegen - Rest wird erkannt",
                         back_cb=lambda: self._show_user_sources(user_name))

            wrap = tk.Frame(self.main, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))

            tk.Label(wrap, text="URL der Quelle (YouTube, Spotify, SoundCloud, Apple Music)",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            self.sf_url_e = tk.Entry(wrap, bg=BG_CARD, fg=TEXT, relief="flat",
                                     font=("Helvetica", 12))
            self.sf_url_e.pack(fill="x", pady=(6, 4), ipady=8)
            self.sf_url_e.bind("<FocusOut>", lambda e: self._sf_on_url())
            self.sf_url_e.bind("<Return>", lambda e: self._sf_on_url())

            self.sf_result_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.sf_result_frame.pack(fill="x", pady=(10, 0))
            self.sf_name_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.sf_name_frame.pack(fill="x", pady=(10, 0))

            bt = tk.Frame(wrap, bg=BG_MAIN)
            bt.pack(fill="x", pady=24)
            tk.Button(bt, text="Abbrechen",
                      command=lambda: self._show_user_sources(user_name),
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=18, pady=10, font=("Helvetica", 10)).pack(side="left")
            self.sf_save_btn = tk.Button(bt, text="Speichern",
                                          command=lambda: self._sf_save(user_name),
                                          bg=ACCENT, fg="white", relief="flat",
                                          padx=22, pady=10,
                                          font=("Helvetica", 11, "bold"),
                                          state="disabled")
            self.sf_save_btn.pack(side="right")

        def _prefix_service_name(self, name, service):
            svc_label = SERVICES.get(service, {}).get("label", "")
            if not name: return name
            if not svc_label: return name
            if name.lower().startswith(svc_label.lower()): return name
            return f"{svc_label} - {name}"

        def _sf_on_url(self):
            for w in self.sf_result_frame.winfo_children(): safe_destroy(w)
            for w in self.sf_name_frame.winfo_children(): safe_destroy(w)
            self._sf_detected = None
            self._sf_name_var.set("")
            self._sf_profile_playlists = []
            self.sf_save_btn.config(state="disabled")
            url = self.sf_url_e.get().strip()
            if not url: return
            result = detect_url(url)
            if not result:
                tk.Label(self.sf_result_frame,
                         text="URL nicht erkannt. Unterstuetzte Muster: "
                              "YouTube, Spotify (Playlist/Track/Album/Profil), "
                              "SoundCloud, Apple Music (Playlist/Album/Song).",
                         bg=BG_MAIN, fg=ERROR, wraplength=600,
                         justify="left", font=("Helvetica", 10)).pack(anchor="w")
                return
            if "error" in result:
                tk.Label(self.sf_result_frame, text=result["error"],
                         bg=BG_MAIN, fg=ERROR, wraplength=600,
                         justify="left", font=("Helvetica", 10)).pack(anchor="w")
                return
            self._sf_detected = result
            svc = SERVICES.get(result["service"], {}).get("label", result["service"])
            if result["type"] == "profile": tl = "Profil (Playlists werden geladen)"
            elif result["type"] == "single": tl = "Einzelsong"
            else: tl = "Playlist"
            tk.Label(self.sf_result_frame, text=f"✓ Erkannt: {svc} - {tl}",
                     bg=BG_MAIN, fg=SUCCESS,
                     font=("Helvetica", 11, "bold")).pack(anchor="w")

            if result["type"] == "profile":
                tk.Label(self.sf_name_frame, text="Lade oeffentliche Playlists...",
                         bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica", 10)).pack(anchor="w")
                self._sf_profile_gen += 1
                gen = self._sf_profile_gen
                user_id = result["id"]
                def work():
                    ok, playlists, err = spotify_list_user_playlists(user_id)
                    def apply():
                        if gen != self._sf_profile_gen: return
                        try:
                            if not self.winfo_exists(): return
                        except Exception: return
                        self._sf_profile_playlists = playlists if ok else []
                        self._sf_render_profile_playlists(ok, playlists, err)
                    try: self.after(0, apply)
                    except tk.TclError: pass
                threading.Thread(target=work, daemon=True).start()
            elif result["type"] == "playlist":
                tk.Label(self.sf_name_frame, text="Playlist-Name (Jellyfin)",
                         bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica", 10)).pack(anchor="w")
                e = tk.Entry(self.sf_name_frame, textvariable=self._sf_name_var,
                             bg=BG_CARD, fg=TEXT, relief="flat",
                             font=("Helvetica", 11))
                e.pack(fill="x", pady=(4, 0), ipady=6)
                self._sf_name_fetch_gen += 1; gen2 = self._sf_name_fetch_gen
                hint_name = result.get("name")
                svc_type = result["service"]
                def work2():
                    name, err = fetch_playlist_name(result["url"],
                                                     result["service"],
                                                     hint_name=hint_name)
                    def apply2():
                        if gen2 != self._sf_name_fetch_gen: return
                        try:
                            if not self.winfo_exists(): return
                        except Exception: return
                        if name and not self._sf_name_var.get().strip():
                            name = self._prefix_service_name(name, svc_type)
                            self._sf_name_var.set(name)
                        self._sf_validate()
                    try: self.after(0, apply2)
                    except tk.TclError: pass
                threading.Thread(target=work2, daemon=True).start()
                self._sf_name_var.trace_add("write", lambda *a: self._sf_validate())
            else:
                self._sf_validate()

        def _sf_render_profile_playlists(self, ok, playlists, err):
            for w in self.sf_name_frame.winfo_children(): safe_destroy(w)
            if not ok:
                tk.Label(self.sf_name_frame, text=f"Fehler: {err}",
                         bg=BG_MAIN, fg=ERROR, wraplength=600,
                         justify="left", font=("Helvetica", 10)).pack(anchor="w")
                tk.Label(self.sf_name_frame,
                         text="Tipp: Oeffne die Playlist direkt in Spotify, "
                              "kopiere die Playlist-URL und fuege sie oben ein.",
                         bg=BG_MAIN, fg=TEXT_MUTED, wraplength=600,
                         justify="left", font=("Helvetica", 9)).pack(anchor="w", pady=(8, 0))
                self._sf_validate(); return
            if not playlists:
                tk.Label(self.sf_name_frame,
                         text="Keine oeffentlichen Playlists gefunden.",
                         bg=BG_MAIN, fg=WARN, wraplength=600,
                         justify="left", font=("Helvetica", 10)).pack(anchor="w")
                self._sf_validate(); return
            tk.Label(self.sf_name_frame,
                     text=f"{len(playlists)} oeffentliche Playlist(s) - waehle eine aus:",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w")
            labels = [f"{p['name']} ({p['tracks_count']} Tracks)"
                      for p in playlists]
            self._sf_selected_playlist = tk.StringVar(value=labels[0])
            cb = ttk.Combobox(self.sf_name_frame,
                              textvariable=self._sf_selected_playlist,
                              values=labels, state="readonly",
                              font=("Helvetica", 10))
            cb.pack(fill="x", pady=(4, 0), ipady=4)
            cb.bind("<<ComboboxSelected>>", lambda e: self._sf_validate())
            self._sf_validate()

        def _sf_validate(self):
            if not self._sf_detected:
                self.sf_save_btn.config(state="disabled"); return
            t = self._sf_detected["type"]
            if t == "playlist":
                if self._sf_name_var.get().strip():
                    self.sf_save_btn.config(state="normal")
                else:
                    self.sf_save_btn.config(state="disabled")
            elif t == "profile":
                if (self._sf_profile_playlists
                        and hasattr(self, "_sf_selected_playlist")
                        and self._sf_selected_playlist
                        and self._sf_selected_playlist.get()):
                    self.sf_save_btn.config(state="normal")
                else:
                    self.sf_save_btn.config(state="disabled")
            else:
                self.sf_save_btn.config(state="normal")

        def _sf_save(self, user_name):
            if not self._sf_detected: return
            url = self.sf_url_e.get().strip()
            result = detect_url(url)
            if not result or "error" in result:
                messagebox.showerror("Fehler", "URL ungueltig."); return

            if result["type"] == "profile":
                if (not self._sf_profile_playlists
                        or not self._sf_selected_playlist):
                    messagebox.showwarning("Fehler",
                        "Bitte eine Playlist auswaehlen."); return
                label = self._sf_selected_playlist.get()
                selected = None
                for p in self._sf_profile_playlists:
                    if f"{p['name']} ({p['tracks_count']} Tracks)" == label:
                        selected = p; break
                if not selected:
                    messagebox.showwarning("Fehler",
                        "Auswahl ungueltig."); return
                svc = "spotify"
                itype = "playlist"
                url = f"https://open.spotify.com/playlist/{selected['id']}"
                pl = self._prefix_service_name(selected["name"], "spotify")
            else:
                svc = result["service"]; itype = result["type"]
                pl = self._sf_name_var.get().strip() if itype == "playlist" else ""
                if itype == "playlist" and not pl:
                    messagebox.showwarning("Fehler",
                        "Playlist-Name erforderlich."); return

            user = next((u for u in self.cfg["users"]
                         if u["name"] == user_name), None)
            if not user: return
            us = user.setdefault("sources", [])
            if any(s["url"] == url and s["type"] == svc for s in us):
                messagebox.showwarning("Fehler",
                    "Quelle existiert bereits."); return
            entry = {"type":svc, "item_type":itype, "url":url,
                     "playlist_name":pl.strip() if pl else ""}
            us.append(entry)
            save_cfg(self.cfg)
            history_log(user_name, "source_added",
                        source_name=(pl or "Einzelsong").strip(),
                        source_url=url, service=svc, count=0)
            self._show_user_sources(user_name)

        # ─── PLAYLISTS SCREEN (NEW) ───
        def _show_playlists(self):
            if self._sync_running: return
            self._clear()
            self._set_active_nav("Playlists")

            if not self.cfg.get("jellyfin_url") or not self.cfg.get("jellyfin_api_key"):
                self._header("Playlists", "Jellyfin-Playlists verwalten und mergen")
                tk.Label(self.main, text="Jellyfin nicht konfiguriert.",
                         bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica", 12)).pack(pady=60)
                return
            if not self.cfg["users"]:
                self._header("Playlists", "Jellyfin-Playlists verwalten und mergen")
                tk.Label(self.main, text="Keine Nutzer angelegt.",
                         bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica", 12)).pack(pady=60)
                return

            refresh_btn = tk.Button(self.main, text="↻ Aktualisieren",
                                    command=self._pl_refresh,
                                    bg=BG_ENTRY, fg=TEXT, relief="flat",
                                    padx=14, pady=6,
                                    font=("Helvetica", 10))
            self._header("Playlists",
                         "Jellyfin-Playlists verwalten und mergen",
                         right_widget=refresh_btn)

            # User selector
            sel_frame = tk.Frame(self.main, bg=BG_MAIN)
            sel_frame.pack(fill="x", padx=40, pady=(0, 12))
            tk.Label(sel_frame, text="Nutzer:", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(side="left")
            self._pl_user_var = tk.StringVar(
                value=self.cfg["users"][0]["name"] if self.cfg["users"] else "")
            cb = ttk.Combobox(sel_frame, textvariable=self._pl_user_var,
                              values=[u["name"] for u in self.cfg["users"]],
                              state="readonly", font=("Helvetica", 10), width=25)
            cb.pack(side="left", padx=8)
            cb.bind("<<ComboboxSelected>>", lambda e: self._pl_refresh())

            # Playlist list
            self._pl_frame = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                                      highlightbackground=BORDER)
            self._pl_frame.pack(fill="both", expand=True, padx=40, pady=(0, 12))

            # Footer
            foot = tk.Frame(self.main, bg=BG_MAIN)
            foot.pack(fill="x", padx=40, pady=(0, 24))
            tk.Label(foot, text="Ziel-Name:", bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(side="left")
            self._pl_target_var = tk.StringVar()
            self._pl_target_e = tk.Entry(foot, textvariable=self._pl_target_var,
                                         bg=BG_CARD, fg=TEXT, relief="flat",
                                         font=("Helvetica", 11), width=40)
            self._pl_target_e.pack(side="left", padx=8, ipady=6)
            self._pl_target_e.bind("<KeyRelease>",
                                   lambda e: self._pl_update_merge_btn())
            self._pl_merge_btn = tk.Button(
                foot, text="Mergen", command=self._do_merge,
                bg=ACCENT, fg="white", relief="flat",
                padx=22, pady=10, font=("Helvetica", 11, "bold"),
                state="disabled")
            self._pl_merge_btn.pack(side="right")

            tk.Label(self.main,
                     text="Hinweis: Mergen verschiebt alle Tracks in die "
                          "Ziel-Playlist und loescht die Quell-Playlists. "
                          "Vaultune-Quellen werden auf den Ziel-Namen umgestellt.",
                     bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9),
                     wraplength=900, justify="left").pack(
                anchor="w", padx=40, pady=(0, 16))

            self._pl_refresh()

        def _pl_refresh(self):
            for w in self._pl_frame.winfo_children(): safe_destroy(w)
            self._pl_checkboxes = []
            self._pl_merge_btn.config(state="disabled")
            self._pl_gen += 1
            gen = self._pl_gen

            user_name = self._pl_user_var.get()
            user = next((u for u in self.cfg["users"] if u["name"] == user_name), None)
            if not user:
                tk.Label(self._pl_frame, text="Kein Nutzer ausgewaehlt.",
                         bg=BG_CARD, fg=TEXT_MUTED).pack(pady=60)
                return

            tk.Label(self._pl_frame, text="Lade Playlists...", bg=BG_CARD,
                     fg=TEXT_MUTED, font=("Helvetica", 11)).pack(pady=60)

            def work():
                jf = Jellyfin(self.cfg["jellyfin_url"], self.cfg["jellyfin_api_key"])
                jf_users = jf.users()
                jfu = next((u for u in jf_users
                            if u["Name"] == user["jellyfin_user"]), None)
                if not jfu:
                    self.after(0, lambda: self._pl_render_error(
                        gen, f"Jellyfin-User '{user['jellyfin_user']}' fehlt"))
                    return
                playlists = jf.playlists(jfu["Id"])
                counts = {}
                for pl in playlists:
                    try: counts[pl["Id"]] = len(jf.playlist_items(pl["Id"]))
                    except Exception: counts[pl["Id"]] = pl.get("ChildCount", 0)
                self.after(0, lambda: self._pl_render(gen, user, playlists, counts))
            threading.Thread(target=work, daemon=True).start()

        def _pl_render_error(self, gen, msg):
            if gen != self._pl_gen: return
            try:
                if not self._pl_frame.winfo_exists(): return
            except Exception: return
            for w in self._pl_frame.winfo_children(): safe_destroy(w)
            tk.Label(self._pl_frame, text=f"✗ {msg}", bg=BG_CARD,
                     fg=ERROR, font=("Helvetica", 11)).pack(pady=60)

        def _pl_render(self, gen, user, playlists, counts):
            if gen != self._pl_gen: return
            try:
                if not self._pl_frame.winfo_exists(): return
            except Exception: return
            for w in self._pl_frame.winfo_children(): safe_destroy(w)

            if not playlists:
                tk.Label(self._pl_frame, text="Keine Playlists.",
                         bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica", 12)).pack(pady=60)
                return

            # Source count per playlist name
            src_counts = defaultdict(int)
            for src in user.get("sources", []):
                pln = (src.get("playlist_name") or "").strip()
                if pln: src_counts[_norm_playlist_name(pln)] += 1

            for pl in playlists:
                name = pl["Name"]
                norm = _norm_playlist_name(name)
                cnt = counts.get(pl["Id"], 0)
                src_cnt = src_counts.get(norm, 0)
                row = tk.Frame(self._pl_frame, bg=BG_CARD)
                row.pack(fill="x", padx=16, pady=6)

                cb_var = tk.BooleanVar(value=False)
                self._pl_checkboxes.append((cb_var, name, pl["Id"]))

                cb = tk.Checkbutton(row, variable=cb_var, bg=BG_CARD,
                                    activebackground=BG_CARD,
                                    command=self._pl_update_merge_btn)
                cb.pack(side="left")

                name_frame = tk.Frame(row, bg=BG_CARD)
                name_frame.pack(side="left", padx=8, fill="x", expand=True)
                tk.Label(name_frame, text=name, bg=BG_CARD, fg=TEXT,
                         font=("Helvetica", 11, "bold"),
                         anchor="w").pack(anchor="w")
                if src_cnt:
                    tk.Label(name_frame, text=f"{src_cnt} Vaultune-Quelle(n)",
                             bg=BG_CARD, fg=SUCCESS,
                             font=("Helvetica", 9)).pack(anchor="w")
                else:
                    tk.Label(name_frame, text="manuell",
                             bg=BG_CARD, fg=TEXT_MUTED,
                             font=("Helvetica", 9)).pack(anchor="w")

                tk.Label(row, text=f"{cnt} Tracks", bg=BG_CARD,
                         fg=TEXT_MUTED, font=("Helvetica", 10)).pack(
                    side="left", padx=12)

                tk.Button(row, text="×", bg=BG_CARD, fg=ERROR, relief="flat",
                          padx=8, pady=0, font=("Helvetica", 16, "bold"),
                          command=lambda pid=pl["Id"], n=name: self._delete_single_playlist(pid, n)
                          ).pack(side="right")

        def _pl_update_merge_btn(self):
            checked = [(n, pid) for cbv, n, pid in self._pl_checkboxes
                       if cbv.get()]
            target = self._pl_target_var.get().strip()
            if len(checked) >= 2:
                self._pl_merge_btn.config(state="normal")
                if not target:
                    self._pl_target_var.set(checked[0][0])
            elif (len(checked) == 1 and target
                  and _norm_playlist_name(target) != _norm_playlist_name(checked[0][0])):
                self._pl_merge_btn.config(state="normal")
            else:
                self._pl_merge_btn.config(state="disabled")

        def _do_merge(self):
            selected = [(n, pid) for cbv, n, pid in self._pl_checkboxes
                        if cbv.get()]
            if not selected:
                messagebox.showwarning("Fehler", "Mindestens 1 Playlist auswaehlen.")
                return
            target = self._pl_target_var.get().strip()
            if not target:
                if len(selected) == 1: target = selected[0][0]
                else:
                    messagebox.showwarning("Fehler", "Ziel-Name erforderlich.")
                    return
            if (len(selected) == 1
                    and _norm_playlist_name(target) == _norm_playlist_name(selected[0][0])):
                messagebox.showwarning("Fehler", "Ziel-Name = Quell-Name (nichts zu tun).")
                return

            names = [n for n, _ in selected]
            is_rename = len(selected) == 1
            if is_rename:
                msg = f"Playlist umbenennen:\n  '{names[0]}' → '{target}'\n\n" \
                      f"Alte Playlist wird geloescht, neue angelegt."
            else:
                msg = f"Merge {len(selected)} Playlists → '{target}'\n\n" \
                      f"Quell-Playlists werden geloescht.\n" \
                      f"Vaultune-Quellen werden auf '{target}' umgestellt."
            if not messagebox.askyesno("Mergen", msg): return

            user_name = self._pl_user_var.get()
            self._pl_merge_btn.config(state="disabled", text="Laeuft...")
            self.update_idletasks()

            def work():
                ok, detail = merge_playlists(self.cfg, user_name, names, target)
                def apply():
                    self._pl_merge_btn.config(text="Mergen")
                    if ok:
                        messagebox.showinfo("Fertig", detail)
                    else:
                        messagebox.showerror("Fehler", detail)
                    self._pl_refresh()
                try: self.after(0, apply)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _delete_single_playlist(self, pid, name):
            if not messagebox.askyesno("Playlist loeschen",
                    f"'{name}' aus Jellyfin loeschen?\n"
                    f"Vaultune-Quellen bleiben unveraendert — beim naechsten Sync "
                    f"wird die Playlist neu angelegt."):
                return
            def work():
                jf = Jellyfin(self.cfg["jellyfin_url"], self.cfg["jellyfin_api_key"])
                ok = delete_jellyfin_playlist(jf, pid)
                def apply():
                    if ok:
                        messagebox.showinfo("Geloescht", f"'{name}' entfernt.")
                    else:
                        messagebox.showerror("Fehler", "Loeschen fehlgeschlagen.")
                    self._pl_refresh()
                try: self.after(0, apply)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        # ─── HISTORY SCREEN ───
        def _show_history(self):
            if self._sync_running: return
            self._clear()
            self._set_active_nav("Verlauf")
            self._header("Verlauf", "Letzte Aktionen (aus SQLite)")
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            rows = history_get(200)
            if not rows:
                tk.Label(wrap, text="Keine Eintraege.", bg=BG_CARD,
                         fg=TEXT_MUTED, font=("Helvetica", 12)).pack(pady=60)
                return
            cv = tk.Frame(wrap, bg=BG_CARD); cv.pack(fill="both", expand=True,
                                                      padx=8, pady=8)
            canvas = tk.Canvas(cv, bg=BG_CARD, highlightthickness=0)
            scroll = ttk.Scrollbar(cv, orient="vertical", command=canvas.yview)
            inner = tk.Frame(canvas, bg=BG_CARD)
            inner.bind("<Configure>",
                       lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.create_window((0, 0), window=inner, anchor="nw")
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            action_icons = {
                "source_added": ("+", SUCCESS),
                "source_removed": ("-", ERROR),
                "sync_fetch": ("⬇", ACCENT),
                "playlist_created": ("♫", SUCCESS),
                "playlist_merge": ("⊕", ACCENT),
                "conflict": ("⚠", WARN),
            }
            for (ts, user, action, source_name, service, count, detail) in rows:
                row = tk.Frame(inner, bg=BG_CARD)
                row.pack(fill="x", padx=8, pady=3)
                try:
                    dt = datetime.fromisoformat(ts)
                    ts_short = dt.strftime("%m-%d %H:%M")
                except Exception: ts_short = ts[:16]
                tk.Label(row, text=ts_short, bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Monospace", 9), width=12,
                         anchor="w").pack(side="left")
                icon, color = action_icons.get(action, ("•", TEXT_MUTED))
                tk.Label(row, text=icon, bg=BG_CARD, fg=color,
                         font=("Helvetica", 12, "bold"),
                         width=2).pack(side="left")
                tk.Label(row, text=user or "-", bg=BG_CARD, fg=TEXT,
                         font=("Helvetica", 10, "bold"), width=14,
                         anchor="w").pack(side="left", padx=4)
                if action == "source_added":
                    desc = f"Quelle hinzugefuegt: {source_name}"
                    if service: desc += f" ({service})"
                elif action == "source_removed":
                    desc = f"Quelle entfernt: {source_name}"
                elif action == "sync_fetch":
                    desc = f"{count} Song(s) von '{source_name}' geladen"
                elif action == "playlist_created":
                    desc = f"Playlist '{source_name}' angelegt"
                elif action == "playlist_merge":
                    desc = f"Merge {source_name}: {count} Tracks"
                    if detail: desc += f" ({detail[:60]})"
                elif action == "conflict":
                    desc = detail or "Konflikt"
                else:
                    desc = f"{action}: {source_name or ''}"
                tk.Label(row, text=desc, bg=BG_CARD, fg=TEXT,
                         font=("Helvetica", 10), anchor="w").pack(
                    side="left", padx=4, fill="x", expand=True)

        # ─── SETTINGS SCREEN ───
        def _show_settings(self):
            if self._sync_running: return
            self._clear()
            self._set_active_nav("Einstellungen")
            self._header("Einstellungen", "Konfiguration und Wartung")
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            def section(title):
                tk.Label(wrap, text=title, bg=BG_CARD, fg=TEXT,
                         font=("Helvetica", 11, "bold")).pack(
                    anchor="w", padx=24, pady=(18, 4))
            def field(label, key, show=None):
                tk.Label(wrap, text=label, bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica", 10)).pack(anchor="w", padx=24,
                                                       pady=(6, 2))
                e = tk.Entry(wrap, bg=BG_ENTRY, fg=TEXT, relief="flat",
                             font=("Helvetica", 11), show=show or "")
                e.insert(0, str(self.cfg.get(key, "")))
                e.pack(fill="x", padx=24, ipady=6)
                return e
            section("Jellyfin")
            self.f_url = field("Jellyfin-URL", "jellyfin_url")
            self.f_key = field("API-Key", "jellyfin_api_key", show="•")
            section("Pfade")
            self.f_mr = field("Musik-Root", "music_root")
            self.f_vp = field("Vaultune-Pfad", "vaultune_path")
            section("Cron")
            tk.Label(wrap, text="Automatischer Sync (aus = deaktiviert)",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w", padx=24, pady=(6, 4))
            current_label = _schedule_to_label(
                self.cfg.get("cron_schedule", "0 4 * * *"),
                self.cfg.get("cron_enabled", True))
            self.f_cron_label = tk.StringVar(value=current_label)
            labels = [desc for _, desc in CRON_SCHEDULES]
            ttk.Combobox(wrap, textvariable=self.f_cron_label,
                         values=labels, state="readonly",
                         font=("Helvetica", 11)).pack(fill="x", padx=24, ipady=6)
            section("Admin")
            tk.Label(wrap, text="Admin-User (leer = Vaultune-Pfad)",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 10)).pack(anchor="w", padx=24, pady=(6, 4))
            users = [""] + [u["name"] for u in self.cfg["users"]]
            self.f_au = tk.StringVar(value=self.cfg.get("admin_user") or "")
            ttk.Combobox(wrap, textvariable=self.f_au, values=users,
                         state="readonly", font=("Helvetica", 10)).pack(
                fill="x", padx=24, ipady=4)
            btns = tk.Frame(wrap, bg=BG_CARD)
            btns.pack(fill="x", padx=24, pady=24)
            tk.Button(btns, text="Speichern", command=self._save_settings,
                      bg=ACCENT, fg="white", relief="flat",
                      padx=20, pady=10,
                      font=("Helvetica", 11, "bold")).pack(side="left")
            tk.Button(btns, text="Setup erneut", command=self._rerun_setup,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=18, pady=10, font=("Helvetica", 10)).pack(side="left", padx=8)
            tk.Button(btns, text="Abhaengigkeiten pruefen",
                      command=self._check_deps, bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=18, pady=10,
                      font=("Helvetica", 10)).pack(side="left")
            tk.Button(btns, text="Cron neu schreiben",
                      command=self._cron_rewrite, bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=18, pady=10,
                      font=("Helvetica", 10)).pack(side="left")

        def _save_settings(self):
            self.cfg["jellyfin_url"] = self.f_url.get().strip()
            self.cfg["jellyfin_api_key"] = self.f_key.get().strip()
            self.cfg["music_root"] = self.f_mr.get().strip()
            self.cfg["vaultune_path"] = (self.f_vp.get().strip()
                or str(Path(self.cfg["music_root"]) / "_vaultune"))
            label = self.f_cron_label.get()
            sched = _label_to_schedule(label)
            if sched:
                self.cfg["cron_enabled"] = True
                self.cfg["cron_schedule"] = sched
            else:
                self.cfg["cron_enabled"] = False
            self.cfg["admin_user"] = self.f_au.get() or None
            save_cfg(self.cfg)
            cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            messagebox.showinfo("Gespeichert", "Einstellungen gespeichert.")

        def _rerun_setup(self):
            self._setup_first_run = False
            self._show_setup(reset=True)

        def _check_deps(self):
            lines = []
            for name, pkg, kind in DEPS_REQUIRED + DEPS_OPTIONAL:
                lines.append(f"{'OK' if check_dep(name) else 'FEHLT'} {name} ({kind}: {pkg})")
            lines.append(f"{'OK' if HAS_TK else 'FEHLT'} tkinter")
            messagebox.showinfo("Abhaengigkeiten", "\n".join(lines))

        def _cron_rewrite(self):
            ok = cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            messagebox.showinfo("Cron", "OK" if ok else "Fehlgeschlagen")

        # ─── CONFLICTS SCREEN ───
        def _show_conflicts_screen(self):
            self.state = load_state()
            conflicts = self.state.get("pending_conflicts", [])
            self._clear()
            self._header(f"{len(conflicts)} Konflikt(e)",
                         "Dateien mit gleichem Namen existieren - Entscheidung pro Konflikt",
                         back_cb=self._show_queue)
            self._cf_decisions = {}
            if not conflicts:
                tk.Label(self.main, text="Keine Konflikte.", bg=BG_MAIN,
                         fg=TEXT_MUTED, font=("Helvetica", 12)).pack(pady=60)
                return
            cv = tk.Frame(self.main, bg=BG_MAIN)
            cv.pack(fill="both", expand=True, padx=40, pady=(0, 8))
            canvas = tk.Canvas(cv, bg=BG_MAIN, highlightthickness=0)
            scroll = ttk.Scrollbar(cv, orient="vertical", command=canvas.yview)
            inner = tk.Frame(canvas, bg=BG_MAIN)
            inner.bind("<Configure>",
                       lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.create_window((0, 0), window=inner, anchor="nw")
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            for c in conflicts: self._cf_row(inner, c)
            ft = tk.Frame(self.main, bg=BG_MAIN)
            ft.pack(fill="x", padx=40, pady=(8, 24))
            tk.Button(ft, text="Spaeter", command=self._show_queue,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=18, pady=10, font=("Helvetica", 10)).pack(side="left")
            tk.Button(ft, text="Anwenden", command=self._cf_apply,
                      bg=ACCENT, fg="white", relief="flat",
                      padx=22, pady=10,
                      font=("Helvetica", 11, "bold")).pack(side="right")

        def _cf_row(self, parent, c):
            card = tk.Frame(parent, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            card.pack(fill="x", pady=8, padx=4)
            tk.Label(card, text=str(c.get("title") or "Unbekannt"),
                     bg=BG_CARD, fg=TEXT,
                     font=("Helvetica", 11, "bold"),
                     anchor="w").pack(fill="x", padx=16, pady=(10, 4))
            tk.Label(card, text=f"Neu:  {c['source_type']} ({c['source_id'][:40]})",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(anchor="w", padx=16)
            tk.Label(card,
                     text=("Vorh: " + (c.get("existing_source_id") or "unbekannt"))[:120],
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(anchor="w", padx=16)
            tk.Label(card, text=f"Pfad: {Path(c['proposed_path']).name}",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica", 9)).pack(anchor="w", padx=16, pady=(0, 8))
            v = tk.StringVar(value="keep_both")
            self._cf_decisions[c["id"]] = v
            for val, lbl in [("replace", "Neu ersetzen (vorhandene loeschen)"),
                             ("keep_both", "Beide behalten (Neu mit (2)-Suffix)"),
                             ("skip_new", "Neu ueberspringen (vorhandene bleibt)")]:
                tk.Radiobutton(card, text=lbl, value=val, variable=v,
                               bg=BG_CARD, fg=TEXT,
                               font=("Helvetica", 10),
                               activebackground=BG_CARD).pack(
                    anchor="w", padx=24, pady=2)

        def _cf_apply(self):
            decisions = {cid: v.get() for cid, v in self._cf_decisions.items()}
            self._clear()
            self._header("Konflikte werden aufgeloest", "Bitte warten...")
            self.progress = tk.Text(self.main, bg="#0F172A", fg="#94A3B8",
                                    relief="flat", font=("Monospace", 10))
            self.progress.pack(fill="both", expand=True, padx=40, pady=(0, 24))
            def p(msg):
                def do():
                    try:
                        self.progress.insert("end", msg + "\n")
                        self.progress.see("end")
                    except Exception: pass
                try: self.after(0, do)
                except tk.TclError: pass
            def work():
                try:
                    cfg = self.cfg
                    state = load_state()
                    apply_conflict_decisions(cfg, state, decisions, progress=p)
                except Exception as e:
                    log(f"apply_conflicts: {e}", "ERROR")
                    p(f"Fehler: {e}")
                try: self.after(0, self._cf_done)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _cf_done(self):
            self.state = load_state()
            if self.state.get("pending_conflicts"):
                self._show_conflicts_screen()
            else:
                self._show_queue()


# ═════════════════════════════════════════════════════════════════════════════
# Entry point
# ═════════════════════════════════════════════════════════════════════════════
def main():
    if "--cron" in sys.argv:
        if is_gui_open():
            log("Cron: GUI ist offen - ueberspringe", "INFO")
            return
        if not acquire_sync_lock():
            log("Cron: anderer Sync laeuft - ueberspringe", "INFO")
            return
        try:
            cfg = load_cfg()
            state = load_state()
            ok, summary = process_queue(cfg, state)
            log(f"Cron: ok={ok} summary={summary}")
            if state.get("pending_conflicts"):
                log(f"Cron: {len(state['pending_conflicts'])} Konflikt(e)", "WARN")
        finally:
            release_sync_lock()
        return
    if not HAS_TK:
        print("tkinter fehlt - sudo apt install python3-tk", file=sys.stderr)
        sys.exit(1)
    cfg = load_cfg()
    mark_gui_open()
    try:
        app = MainGUI(cfg)
        app.mainloop()
    finally:
        mark_gui_closed()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FATAL: {e}", "CRITICAL")
        try:
            import tkinter.messagebox as mb
            mb.showerror("Fataler Fehler", str(e))
        except Exception:
            print(f"FATAL: {e}", file=sys.stderr)
        sys.exit(1)