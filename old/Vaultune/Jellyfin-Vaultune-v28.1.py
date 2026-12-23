#!/usr/bin/env python3
"""
Vaultune v28.1 - Jellyfin Music Sync (single file)
Config/state/log in same folder as script.
"""
import os, sys, json, re, time, shutil, hashlib, threading, subprocess, tempfile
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

SCRIPT_DIR = Path(__file__).resolve().parent
CFG_FILE   = SCRIPT_DIR / "vaultune-config.json"
STATE_FILE = SCRIPT_DIR / "vaultune-state.json"
LOG_FILE   = SCRIPT_DIR / "vaultune.log"

# Ensure pip --user binaries are on PATH
for _p in [str(Path.home() / ".local" / "bin"),
           str(Path.home() / "bin")]:
    if _p not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _p + os.pathsep + os.environ.get("PATH", "")

APP, VERSION = "Vaultune", "28.1"

BG_MAIN, BG_SIDE, BG_CARD = "#F8FAFC", "#0F172A", "#FFFFFF"
BG_ENTRY, ACCENT = "#F1F5F9", "#0D9488"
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

USE_GLOBAL = "__use_global__"
REMOVAL_FILE_ACTIONS     = ["delete", "tag_local_only", "move_to_user_local_only"]
REMOVAL_PLAYLIST_ACTIONS = ["move_to_local_only", "delete", "keep"]

DEFAULT_CFG = {
    "jellyfin_url": "", "jellyfin_api_key": "",
    "music_root": str(Path.home() / "Music" / "Vaultune"),
    "vaultune_path": "",
    "removal_file_action": "tag_local_only",
    "removal_playlist_action": "move_to_local_only",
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
APT_FALLBACK = {
    "yt-dlp": "yt-dlp",
    "mutagen": "python3-mutagen",
}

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
        except Exception:
            pass

def run_cmd(cmd, timeout=300):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, "", "Timeout"
    except FileNotFoundError:
        return False, "", f"Befehl nicht gefunden: {cmd[0]}"
    except Exception as e:
        return False, "", str(e)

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
    except Exception:
        return False

def source_key(url, src_type):
    return hashlib.md5(f"{src_type}:{url}".encode("utf-8")).hexdigest()[:10]

def safe_destroy(w):
    try: w.destroy()
    except Exception: pass

# ═════════════════════════════════════════════════════════════════════════════
# Config / State
# ═════════════════════════════════════════════════════════════════════════════
def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if CFG_FILE.exists():
        try:
            with open(CFG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            log(f"Config: {e}", "ERROR")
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
        except Exception:
            pass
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
    except Exception:
        return {}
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
                else:
                    out[name] = str(v)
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
        with _tag_cache_lock:
            _tag_cache[key] = tags
        return tags
    except Exception:
        return read_tags(path)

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
            f.save()
            invalidate_tag_cache(path)
            return True
    except Exception: pass
    try:
        from mutagen.mp4 import MP4
        if isinstance(f, MP4):
            for key in list(f.tags.keys()):
                if key.startswith("----:com.apple.iTunes:VAULTUNE_"): del f.tags[key]
            for k, v in clean.items():
                f.tags[f"----:com.apple.iTunes:{k}"] = [v.encode("utf-8")]
            f.save()
            invalidate_tag_cache(path)
            return True
    except Exception: pass
    try:
        for key in list(f.tags.keys()):
            if str(key).upper().startswith(TAG_PREFIX): del f.tags[key]
        for k, v in clean.items(): f.tags[k] = v
        f.save()
        invalidate_tag_cache(path)
        return True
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
        self.key = key or ""
        self._audio_cache = {}

    def _req(self, method, path, data=None, params=None, timeout=30):
        if not self.url or not self.key:
            return False, "Konfiguration fehlt"
        u = self.url + path
        if params: u += "?" + urllib.parse.urlencode(params)
        h = {"Authorization": f'MediaBrowser Token="{self.key}"',
     "Content-Type": "application/json", "Accept": "application/json"}
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(u, data=body, headers=h, method=method)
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
    """Return {service, type, id, url} | {"error": str} | None."""
    url = (url or "").strip()
    if not url: return None
    u = url.lower()

    if u.startswith("spotify:"):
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
            return {"error":"YouTube-Kanaele nicht unterstuetzt - bitte Playlist/Video-URL"}
        return None

    if "spotify.com" in u:
        m = re.search(r"/(playlist|album|track)/([A-Za-z0-9]+)", url)
        if m:
            kind, id_ = m.group(1), m.group(2)
            t = "single" if kind == "track" else "playlist"
            return {"service":"spotify","type":t,"id":id_,"url":url}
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
        if "/playlist/" in u or "/album/" in u:
            return {"error":"Apple Music: nur Einzelsong unterstuetzt"}
        return None

    return None

# ═════════════════════════════════════════════════════════════════════════════
# Sources
# ═════════════════════════════════════════════════════════════════════════════
def fetch_playlist_name(url, src_type):
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"): return "", "yt-dlp nicht installiert"
        ok, out, err = run_cmd(
            ["yt-dlp","--no-warnings","--skip-download","--dump-single-json",
             "--flat-playlist", url], timeout=120)
        if not ok: return "", (err.strip()[:100] or "yt-dlp Fehler")
        try: return json.loads(out).get("title", ""), None
        except Exception as e: return "", f"JSON: {e}"
    if src_type == "spotify":
        try:
            enc = urllib.parse.quote(url, safe="")
            with urllib.request.urlopen(
                f"https://open.spotify.com/oembed?url={enc}", timeout=10) as r:
                return json.loads(r.read().decode("utf-8")).get("title", ""), None
        except Exception as e:
            return "", str(e)
    if src_type == "applemusic":
        return "", "Apple Music: Name nicht ableitbar"
    return "", f"Unbekannter Dienst: {src_type}"

def fetch_items(url, src_type, item_type):
    url = (url or "").strip()
    if not url: return False, [], "", "URL leer"
    if src_type in ("ytmusic","soundcloud"): return _fetch_ytdlp(url, item_type)
    if src_type == "spotify": return _fetch_spotify(url)
    if src_type == "applemusic": return _fetch_apple(url, item_type)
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
        if not ok: return False, [], "", (err.strip()[:200] or "spotdl Fehler")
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

def _fetch_apple(url, item_type):
    if item_type != "single":
        return False, [], "", "Apple Music: nur Einzelsong unterstuetzt"
    parts = url.split("/")
    title = ""
    for i, p in enumerate(parts):
        if p == "song" and i + 1 < len(parts):
            title = parts[i+1].replace("-", " ").title()
            break
    tid = parts[-1].split("?")[0] if parts else url
    return True, [{"id":tid,"url":url,"title":title,"artist":"","album":""}], "", None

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
def _resolve_removal(cfg, user, source, field):
    if source and source.get(field) and source[field] != USE_GLOBAL:
        return source[field]
    if user.get(field) and user[field] != USE_GLOBAL:
        return user[field]
    return cfg[field]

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
                        "playlist":src.get("playlist_name") or "",
                        "local_only": src["item_type"] == "single",
                    })
        for sid, meta in existing.items():
            if sid in current_ids: continue
            tags = meta["tags"]
            if tags.get(TAG_USER) != uname: continue
            skey = tags.get(TAG_SOURCE_KEY, "")
            if skey in skipped: continue
            src = next((s for s in user["sources"]
                        if source_key(s["url"], s["type"]) == skey), None)
            ops.append({
                "type":"remove","user":uname,"path":meta["path"],"source_id":sid,
                "title":tags.get(TAG_TITLE) or Path(meta["path"]).stem,
                "playlist":tags.get(TAG_PLAYLIST,""),
                "local_only":tags.get(TAG_LOCAL_ONLY) == "1",
                "file_action":_resolve_removal(cfg, user, src, "removal_file_action"),
                "playlist_action":_resolve_removal(cfg, user, src, "removal_playlist_action"),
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
    pls = {pl["Name"]: pl["Id"] for pl in jf.playlists(uid)}
    pid = pls.get(pl_name)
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
        lo_pid = pls.get(LOCAL_ONLY_PLAYLIST)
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
        try:
            path.unlink(); p("  geloescht"); return True, True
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
        groups = defaultdict(list)
        local_only = []
        for f in up.rglob("*"):
            if _has_internal(f) or f.suffix.lower() not in AUDIO_EXTS: continue
            tags = read_tags_cached(f)
            if tags.get(TAG_USER) != user["name"]: continue
            if tags.get(TAG_LOCAL_ONLY) == "1":
                local_only.append(str(f))
            elif tags.get(TAG_PLAYLIST):
                groups[tags[TAG_PLAYLIST]].append(str(f))
        if local_only and user.get("local_only"):
            groups[LOCAL_ONLY_PLAYLIST].extend(local_only)
        existing = {pl["Name"]: pl["Id"] for pl in jf.playlists(uid)}
        jf.invalidate_cache(uid); jf.all_audio(uid)
        for pl_name, files in groups.items():
            pid = existing.get(pl_name)
            if not pid:
                pid, err = jf.create_playlist(pl_name, uid)
                if not pid:
                    p(f"Playlist {pl_name} Fehler: {err}", "ERROR"); continue
                p(f"Playlist {pl_name} angelegt")
                existing[pl_name] = pid
            existing_ids = set(it["Id"] for it in jf.playlist_items(pid))
            added = 0
            for fp in files:
                it = jf.item_by_path(uid, fp, retries=2)
                if it and it["Id"] not in existing_ids:
                    ok, _ = jf.add_to_playlist(pid, [it["Id"]])
                    if ok:
                        added += 1
                        existing_ids.add(it["Id"])
            if added:
                p(f"  Playlist {pl_name}: {added} Titel")
                total_added += added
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
    try:
        ops = build_queue(cfg, progress=lambda m: p(m))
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
        state["last_summary"] = summary
        save_state(state)
        return True, summary
    p(f"Queue: {len(fetches)} Downloads, {len(removals)} Entfernungen")
    total_ops = len(fetches) + len(removals)
    cur = 0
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
                p(f"  Konflikt-Ablage: {e}", "ERROR")
                summary["failed"] += 1; continue
            conflict = {
                "id":dl_hash,"source_id":op["source_id"],
                "source_type":op["source_type"],"source_key":op["source_key"],
                "user":op["user"],"temp_path":str(conflict_file),
                "proposed_path":str(final_path),
                "existing_source_id":ex_tags.get(TAG_SOURCE_ID,""),
                "title":op.get("title",""),"artist":op.get("artist",""),
                "album":op.get("album",""),"playlist":op.get("playlist",""),
                "local_only":op.get("local_only",False),
                "detected":datetime.now().isoformat(),
            }
            state.setdefault("pending_conflicts", []).append(conflict)
            p(f"  Konflikt: {final_path.name}")
            summary["conflicts"] += 1; continue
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
        elif op.get("playlist"): tags[TAG_PLAYLIST] = op["playlist"]
        if write_tags(str(final_path), tags):
            p(f"  {final_path.name}"); summary["fetched"] += 1
        else:
            p(f"  Tags nicht geschrieben: {final_path.name}", "WARN")
            summary["fetched"] += 1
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
            p(f"Jellyfin-Scan - warte {wait}s")
            time.sleep(wait)
        else:
            p("Jellyfin-Scan fehlgeschlagen", "WARN"); jf = None
    if jf:
        try:
            added = _do_playlist_adds(cfg, jf, jf_users, p)
            summary["playlists_added"] = added
        except Exception as e:
            p(f"Playlist-Update: {e}", "ERROR")
    state["last_sync"] = datetime.now().isoformat()
    state["last_summary"] = summary
    save_state(state)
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
                if decision == "replace" and proposed.exists():
                    proposed.unlink()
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
                elif c.get("playlist"): tags[TAG_PLAYLIST] = c["playlist"]
                write_tags(str(target), tags)
                affected.add(c["user"])
                p(f"{'Ersetzt' if decision=='replace' else 'Behalten'}: {target.name}")
            except Exception as e:
                p(f"{decision}: {e}"); remaining.append(c)
        elif decision == "skip_new":
            try: temp.unlink(); p(f"Uebersprungen: {c['title']}")
            except Exception as e: p(f"Ueberspringen: {e}")
        try:
            if temp.parent.exists(): shutil.rmtree(temp.parent, ignore_errors=True)
        except Exception: pass
    state["pending_conflicts"] = remaining
    save_state(state)
    if affected and cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        try:
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            if jf.scan(): time.sleep(int(cfg.get("jellyfin_scan_wait", 10)))
            jf_users = {u["Name"]: u for u in jf.users()}
            _do_playlist_adds(cfg, jf, jf_users, p)
        except Exception as e:
            p(f"Jellyfin-Update: {e}")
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
    if enabled:
        script = str(Path(sys.argv[0]).resolve())
        lines.append(f"{schedule} {sys.executable} {script} --cron {CRON_MARKER}")
    try:
        r = subprocess.run(["crontab","-"], input="\n".join(lines)+"\n",
                           text=True, capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception: return False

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
    except Exception as e:
        return False, str(e)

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
        except subprocess.TimeoutExpired:
            return False, "Timeout (apt)"
        except Exception as e:
            return False, f"apt: {e}"

    pip_ok, pip_msg = _ensure_pip()
    if not pip_ok:
        return False, f"pip nicht verfuegbar: {pip_msg}"

    errors = []
    for flags in PIP_FLAG_VARIANTS:
        try:
            r = subprocess.run(
                [sys.executable,"-m","pip","install"] + flags + [pkg],
                capture_output=True, text=True, timeout=600)
            if r.returncode == 0:
                return True, "OK"
            err = (r.stderr or r.stdout).strip()
            if err:
                last_line = err.split("\n")[-1].strip()
                errors.append(f"{flags[0] if flags else 'plain'}: {last_line[:120]}")
        except Exception as e:
            errors.append(f"pip: {e}")

    if pkg in APT_FALLBACK:
        apt_pkg = APT_FALLBACK[pkg]
        try:
            r = subprocess.run(["pkexec","apt-get","install","-y",apt_pkg],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0:
                return True, "OK (apt)"
            err = (r.stderr or r.stdout).strip()[:150]
            errors.append(f"apt {apt_pkg}: {err}")
        except Exception as e:
            errors.append(f"apt: {e}")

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

    class SetupWizard(tk.Toplevel):
        STEPS = ["Abhaengigkeiten","Jellyfin","Pfade","Defaults","Cron"]

        def __init__(self, master, cfg, on_done, first_run=False):
            super().__init__(master)
            self.cfg = json.loads(json.dumps(cfg))
            self.on_done = on_done; self.step = 0; self.first_run = first_run
            self.title(f"{APP} Setup"); self.configure(bg=BG_MAIN)
            center(self, 760, 640)
            self.protocol("WM_DELETE_WINDOW", self._close)
            self._deps_running = False
            self._deps_done = False
            self._build()

        def _close(self):
            if self.first_run:
                try: self.master.destroy()
                except Exception: pass
                return
            self.destroy(); self.on_done(None)

        def _finish(self):
            self.cfg["setup_complete"] = True
            save_cfg(self.cfg)
            cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            self.destroy(); self.on_done(self.cfg)

        def _build(self):
            for w in self.winfo_children(): safe_destroy(w)
            hdr = tk.Frame(self, bg=BG_SIDE, height=70)
            hdr.pack(fill="x"); hdr.pack_propagate(False)
            tk.Label(hdr, text=f"{APP} Setup", fg=TEXT_LIGHT, bg=BG_SIDE,
                     font=("Helvetica",16,"bold")).pack(side="left", padx=24, pady=18)
            tk.Label(hdr, text=f"Schritt {self.step+1}/{len(self.STEPS)}: {self.STEPS[self.step]}",
                     fg="#94A3B8", bg=BG_SIDE,
                     font=("Helvetica",10)).pack(side="right", padx=24)
            self.body = tk.Frame(self, bg=BG_MAIN)
            self.body.pack(fill="both", expand=True, padx=32, pady=24)
            getattr(self, f"_step_{self.step}")()
            ft = tk.Frame(self, bg=BG_MAIN); ft.pack(fill="x", padx=32, pady=16)
            if self.step > 0:
                tk.Button(ft, text="Zurueck", command=self._prev,
                          bg=BG_ENTRY, fg=TEXT, relief="flat", padx=16, pady=8).pack(side="left")
            txt = "Fertig" if self.step == len(self.STEPS)-1 else "Weiter"
            self.next_btn = tk.Button(ft, text=txt, command=self._next,
                                      bg=ACCENT, fg="white", relief="flat",
                                      padx=20, pady=8, font=("Helvetica",10,"bold"))
            self.next_btn.pack(side="right")
            self._validate()
            # Auto-start deps install for step 0
            if self.step == 0:
                self._run_deps()

        def _validate(self):
            ok = True
            if self.step == 0:
                ok = (getattr(self, "_deps_done", False)
                      and all(check_dep(n) for n,_,_ in DEPS_REQUIRED)
                      and HAS_TK)
            elif self.step == 1:
                ok = bool(self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"))
            elif self.step == 2:
                ok = bool(self.cfg.get("music_root"))
            self.next_btn.config(state=("normal" if ok else "disabled"))

        def _prev(self):
            self._persist_step()
            if self.step > 0: self.step -= 1; self._build()

        def _next(self):
            self._persist_step()
            if self.step == len(self.STEPS)-1: self._finish(); return
            self.step += 1; self._build()

        def _persist_step(self):
            try:
                if self.step == 1:
                    self.cfg["jellyfin_url"] = self.url_e.get().strip()
                    self.cfg["jellyfin_api_key"] = self.key_e.get().strip()
                elif self.step == 2:
                    self.cfg["music_root"] = self.mr_e.get().strip() or self.cfg["music_root"]
                    vp = self.vp_e.get().strip()
                    self.cfg["vaultune_path"] = vp or str(Path(self.cfg["music_root"]) / "_vaultune")
                elif self.step == 3:
                    self.cfg["removal_file_action"] = self.rf_v.get()
                    self.cfg["removal_playlist_action"] = self.rp_v.get()
                elif self.step == 4:
                    self.cfg["cron_enabled"] = self.cron_v.get()
                    self.cfg["cron_schedule"] = self.sched_v.get()
            except Exception as e:
                log(f"persist: {e}", "WARN")

        def _step_0(self):
            tk.Label(self.body, text="Abhaengigkeiten", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(self.body, text="Fehlende Tools werden automatisch installiert.",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
            self.dep_frame = tk.Frame(self.body, bg=BG_CARD); self.dep_frame.pack(fill="x")
            self.dep_rows = {}
            for name, pkg, kind in DEPS_REQUIRED:
                self._dep_row(name, pkg, kind, self.dep_frame)
            tk.Label(self.body, text="Optional (Spotify / Apple Music):",
                     bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9)).pack(anchor="w", pady=(12,4))
            self.opt_frame = tk.Frame(self.body, bg=BG_CARD); self.opt_frame.pack(fill="x")
            for name, pkg, kind in DEPS_OPTIONAL:
                self._dep_row(name, pkg, kind, self.opt_frame)
            tk.Label(self.body, text="tkinter: " + ("OK" if HAS_TK else "FEHLT"),
                     bg=BG_MAIN, fg=(SUCCESS if HAS_TK else ERROR)).pack(anchor="w", pady=(12,4))
            self.log_box = tk.Text(self.body, height=8, bg="#0F172A", fg="#94A3B8",
                                    relief="flat", font=("Monospace",9))
            self.log_box.pack(fill="x", pady=8)

        def _dep_row(self, name, pkg, kind, parent):
            row = tk.Frame(parent, bg=BG_CARD); row.pack(fill="x", padx=12, pady=5)
            tk.Label(row, text=name, width=12, anchor="w", bg=BG_CARD, fg=TEXT).pack(side="left")
            tk.Label(row, text=f"({kind}: {pkg})", anchor="w", bg=BG_CARD,
                     fg=TEXT_MUTED, font=("Helvetica",9)).pack(side="left")
            lbl = tk.Label(row, text="...", bg=BG_CARD, fg=TEXT_MUTED); lbl.pack(side="right")
            self.dep_rows[name] = lbl
            if check_dep(name):
                lbl.config(text="OK", fg=SUCCESS)

        def _run_deps(self):
            if getattr(self, "_deps_running", False):
                return
            self._deps_running = True
            self._deps_done = False

            def ui(fn):
                try: self.after(0, fn)
                except tk.TclError: pass
            def cb(msg):
                def do():
                    try: self.log_box.insert("end", msg + "\n"); self.log_box.see("end")
                    except tk.TclError: pass
                ui(do)
            def work():
                for name, pkg, kind in DEPS_REQUIRED + DEPS_OPTIONAL:
                    lbl = self.dep_rows.get(name)
                    if lbl is None: continue
                    ui(lambda l=lbl: l.config(text="pruefe...", fg=TEXT_MUTED))
                    if check_dep(name):
                        ui(lambda l=lbl: l.config(text="OK", fg=SUCCESS)); continue
                    ui(lambda l=lbl: l.config(text="installiere...", fg=WARN))
                    ok, msg = install_dep(name, callback=cb)
                    if ok:
                        ui(lambda l=lbl: l.config(text="OK", fg=SUCCESS))
                    else:
                        ui(lambda l=lbl, m=msg: l.config(
                            text=f"FEHLER: {str(m)[:120]}", fg=ERROR))
                        cb(f"{name}: {msg}")
                self._deps_running = False
                self._deps_done = True
                ui(self._validate)
            threading.Thread(target=work, daemon=True).start()

        def _step_1(self):
            tk.Label(self.body, text="Jellyfin-Verbindung", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(self.body, text="Server-URL und API-Key.", bg=BG_MAIN,
                     fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
            tk.Label(self.body, text="Server-URL", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            self.url_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                  font=("Helvetica",11))
            self.url_e.insert(0, self.cfg.get("jellyfin_url",""))
            self.url_e.pack(fill="x", pady=(2,10))
            tk.Label(self.body, text="API-Key", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            self.key_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                                  font=("Helvetica",11))
            self.key_e.insert(0, self.cfg.get("jellyfin_api_key",""))
            self.key_e.pack(fill="x", pady=(2,10))
            self.status = tk.Label(self.body, text="", bg=BG_MAIN, fg=TEXT_MUTED,
                                   font=("Helvetica",10))
            self.status.pack(anchor="w", pady=8)
            tk.Button(self.body, text="Verbindung testen", command=self._test_jf,
                      bg=ACCENT, fg="white", relief="flat", padx=14, pady=6).pack(anchor="w")
            if self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"):
                self.after(300, self._test_jf)

        def _test_jf(self):
            url = self.url_e.get().strip(); key = self.key_e.get().strip()
            if not url or not key:
                self.status.config(text="URL und Key erforderlich", fg=ERROR); return
            self.status.config(text="Teste...", fg=TEXT_MUTED); self.update_idletasks()
            ok, d = Jellyfin(url, key).test()
            if ok:
                self.cfg["jellyfin_url"] = url; self.cfg["jellyfin_api_key"] = key
                self.status.config(
                    text=f"OK {d.get('ServerName','?')} {d.get('Version','')}",
                    fg=SUCCESS)
            else:
                self.status.config(text=f"Fehler: {d}", fg=ERROR)
            self._validate()

        def _step_2(self):
            tk.Label(self.body, text="Pfade", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(self.body, text="Musik-Root: nur Audio. Vaultune-Pfad: Admin-Ablage.",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
            tk.Label(self.body, text="Musik-Root", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            r = tk.Frame(self.body, bg=BG_MAIN); r.pack(fill="x", pady=(2,10))
            self.mr_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat",
                                 font=("Helvetica",10))
            self.mr_e.insert(0, self.cfg["music_root"])
            self.mr_e.pack(side="left", fill="x", expand=True)
            tk.Button(r, text="Waehlen", command=lambda: self._pick(self.mr_e),
                      bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)
            tk.Label(self.body, text="Vaultune-Pfad (Admin-Ablage)",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            r2 = tk.Frame(self.body, bg=BG_MAIN); r2.pack(fill="x", pady=(2,10))
            self.vp_e = tk.Entry(r2, bg=BG_CARD, fg=TEXT, relief="flat",
                                 font=("Helvetica",10))
            self.vp_e.insert(0, self.cfg["vaultune_path"])
            self.vp_e.pack(side="left", fill="x", expand=True)
            tk.Button(r2, text="Waehlen", command=lambda: self._pick(self.vp_e),
                      bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)

        def _pick(self, entry):
            d = filedialog.askdirectory(initialdir=entry.get() or str(Path.home()))
            if d: entry.delete(0,"end"); entry.insert(0,d)

        def _step_3(self):
            tk.Label(self.body, text="Globale Defaults", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(self.body, text="Pro Nutzer / Quelle ueberschreibbar.",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
            tk.Label(self.body, text="Datei-Aktion bei Entfernung",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            self.rf_v = tk.StringVar(value=self.cfg["removal_file_action"])
            ttk.Combobox(self.body, textvariable=self.rf_v,
                         values=REMOVAL_FILE_ACTIONS,
                         state="readonly").pack(fill="x", pady=(2,10))
            tk.Label(self.body, text="Playlist-Aktion bei Entfernung",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
            self.rp_v = tk.StringVar(value=self.cfg["removal_playlist_action"])
            ttk.Combobox(self.body, textvariable=self.rp_v,
                         values=REMOVAL_PLAYLIST_ACTIONS,
                         state="readonly").pack(fill="x", pady=(2,10))

        def _step_4(self):
            tk.Label(self.body, text="Cron", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(self.body, text="Automatischer Sync.", bg=BG_MAIN,
                     fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
            self.cron_v = tk.BooleanVar(value=self.cfg["cron_enabled"])
            tk.Checkbutton(self.body, text="Aktivieren", variable=self.cron_v,
                           bg=BG_MAIN, fg=TEXT).pack(anchor="w")
            tk.Label(self.body, text="Intervall", bg=BG_MAIN,
                     fg=TEXT_MUTED).pack(anchor="w", pady=(10,0))
            self.sched_v = tk.StringVar(value=self.cfg["cron_schedule"])
            ttk.Combobox(self.body, textvariable=self.sched_v,
                         values=["0 * * * *","0 4 * * *","0 4 * * 0"],
                         state="readonly").pack(fill="x", pady=(2,6))
            tk.Label(self.body, text="Stuendlich / Taeglich 04:00 / Woechentlich",
                     bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9)).pack(anchor="w")

    class UserDialog(tk.Toplevel):
        def __init__(self, master, cfg, jf_users, on_done):
            super().__init__(master)
            self.cfg = cfg; self.jf_users = jf_users; self.on_done = on_done
            self._scan_gen = 0
            self.title("Nutzer hinzufuegen"); self.configure(bg=BG_MAIN)
            center(self, 640, 760); self.grab_set()
            self._build()

        def _build(self):
            wrap = tk.Frame(self, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=24, pady=20)
            tk.Label(wrap, text="Neuer Vaultune-Nutzer", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(wrap, text="Jellyfin-Benutzer",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12,0))
            self.jf_v = tk.StringVar()
            cb = ttk.Combobox(wrap, textvariable=self.jf_v,
                              values=[u["Name"] for u in self.jf_users], state="readonly")
            cb.pack(fill="x"); cb.bind("<<ComboboxSelected>>", self._on_user)
            tk.Label(wrap, text="Lokaler Pfad", bg=BG_MAIN,
                     fg=TEXT_MUTED).pack(anchor="w", pady=(12,0))
            r = tk.Frame(wrap, bg=BG_MAIN); r.pack(fill="x")
            self.path_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat",
                                   font=("Helvetica",10))
            self.path_e.pack(side="left", fill="x", expand=True)
            tk.Button(r, text="Waehlen", command=self._pick, bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=10).pack(side="left", padx=6)
            self.detect_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.detect_frame.pack(fill="x", pady=10)
            self.lo_v = tk.BooleanVar(value=True)
            tk.Checkbutton(wrap, text="Local-Only-Playlist aktiv", variable=self.lo_v,
                           bg=BG_MAIN, fg=TEXT).pack(anchor="w", pady=(6,0))
            tk.Label(wrap, text="Verhalten bei Entfernung (Default)",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12,0))
            self.rf = tk.StringVar(value=USE_GLOBAL)
            ttk.Combobox(wrap, textvariable=self.rf,
                         values=[USE_GLOBAL]+REMOVAL_FILE_ACTIONS,
                         state="readonly").pack(fill="x", pady=(4,6))
            self.rp = tk.StringVar(value=USE_GLOBAL)
            ttk.Combobox(wrap, textvariable=self.rp,
                         values=[USE_GLOBAL]+REMOVAL_PLAYLIST_ACTIONS,
                         state="readonly").pack(fill="x")
            tk.Button(wrap, text="Nutzer anlegen", command=self._save, bg=ACCENT,
                      fg="white", relief="flat", padx=18, pady=8,
                      font=("Helvetica",10,"bold")).pack(anchor="e", pady=16)

        def _on_user(self, e=None):
            name = self.jf_v.get()
            base = Path(self.cfg["music_root"]) / name
            self.path_e.delete(0,"end"); self.path_e.insert(0, str(base))
            self._detect()

        def _pick(self):
            d = filedialog.askdirectory(initialdir=self.path_e.get() or str(Path.home()))
            if d: self.path_e.delete(0,"end"); self.path_e.insert(0,d); self._detect()

        def _detect(self):
            for w in self.detect_frame.winfo_children(): safe_destroy(w)
            p = self.path_e.get().strip()
            if not p or not Path(p).exists(): return
            self._scan_gen += 1; gen = self._scan_gen
            tk.Label(self.detect_frame, text="Scanne Ordner...", bg=BG_MAIN,
                     fg=TEXT_MUTED).pack(anchor="w")
            def work():
                try: result = scan_folder(p)
                except Exception: result = None
                try: self.after(0, lambda: self._render_detect(result, gen))
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _render_detect(self, result, gen):
            if gen != self._scan_gen: return
            try:
                if not self.detect_frame.winfo_exists(): return
            except Exception: return
            for w in self.detect_frame.winfo_children(): safe_destroy(w)
            if result is None:
                tk.Label(self.detect_frame, text="Scan fehlgeschlagen",
                         bg=BG_MAIN, fg=ERROR).pack(anchor="w"); return
            total, tagged, untagged = result
            if total == 0: return
            tk.Label(self.detect_frame,
                     text=f"{total} Datei(en): {tagged} getaggt, {len(untagged)} ohne Tags",
                     bg=BG_MAIN, fg=WARN, font=("Helvetica",10,"bold")).pack(anchor="w")
            self.handle_v = tk.StringVar(value="keep")
            for val, lbl in [("keep","Behalten und zuordnen"),
                             ("ignore","Ignorieren"),
                             ("localonly","Zu Local-Only verschieben")]:
                tk.Radiobutton(self.detect_frame, text=lbl, value=val,
                               variable=self.handle_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w")

        def _save(self):
            name = self.jf_v.get().strip(); path = self.path_e.get().strip()
            if not name or not path:
                messagebox.showwarning("Fehler","Jellyfin-Benutzer und Pfad erforderlich."); return
            if any(u["name"] == name for u in self.cfg["users"]):
                messagebox.showwarning("Fehler", f"Nutzer {name} existiert."); return
            jfu = next((u for u in self.jf_users if u["Name"] == name), None)
            is_admin = bool(jfu and jfu.get("Policy", {}).get("IsAdministrator"))
            if is_admin and self.cfg.get("admin_user") == name:
                if not messagebox.askyesno("Admin-Konflikt",
                        f"{name} ist Jellyfin-Admin und aktuell Vaultune-Admin. Fortfahren?"):
                    return
            try: Path(path).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                messagebox.showerror("Fehler", f"Ordner: {e}"); return
            handling = getattr(self, "handle_v", None)
            handling = handling.get() if handling else "keep"
            user = {
                "name": name, "jellyfin_user": name, "path": path,
                "local_only": self.lo_v.get(),
                "removal_file_action": self.rf.get(),
                "removal_playlist_action": self.rp.get(),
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
            self.destroy(); self.on_done()

    class SourceDialog(tk.Toplevel):
        def __init__(self, master, cfg, user, on_done):
            super().__init__(master)
            self.cfg = cfg; self.user = user; self.on_done = on_done
            self._detected = None
            self._name_var = tk.StringVar()
            self._name_fetch_gen = 0
            self.title(f"Quelle hinzufuegen - {user['name']}")
            self.configure(bg=BG_MAIN); center(self, 640, 720)
            self.grab_set(); self._build()

        def _build(self):
            wrap = tk.Frame(self, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=24, pady=20)
            tk.Label(wrap, text="Quelle hinzufuegen", bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(wrap, text="URL der Quelle (YouTube, Spotify, SoundCloud, Apple Music)",
                     bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(4,8))
            self.url_e = tk.Entry(wrap, bg=BG_CARD, fg=TEXT, relief="flat",
                                  font=("Helvetica",11))
            self.url_e.pack(fill="x")
            self.url_e.bind("<FocusOut>", lambda e: self._on_url_change())
            self.url_e.bind("<Return>", lambda e: self._on_url_change())
            self.result_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.result_frame.pack(fill="x", pady=(10,0))
            self.name_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.name_frame.pack(fill="x", pady=(10,0))
            self.adv_frame = tk.Frame(wrap, bg=BG_MAIN)
            self.adv_frame.pack(fill="x", pady=(14,0))
            tk.Label(self.adv_frame, text="Erweiterte Optionen",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica",9,"bold")).pack(anchor="w")
            tk.Label(self.adv_frame, text="Datei-Aktion (bei Entfernung)",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", pady=(6,0))
            self.rf_v = tk.StringVar(value=USE_GLOBAL)
            ttk.Combobox(self.adv_frame, textvariable=self.rf_v,
                         values=[USE_GLOBAL]+REMOVAL_FILE_ACTIONS,
                         state="readonly").pack(fill="x")
            tk.Label(self.adv_frame, text="Playlist-Aktion (bei Entfernung)",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", pady=(6,0))
            self.rp_v = tk.StringVar(value=USE_GLOBAL)
            ttk.Combobox(self.adv_frame, textvariable=self.rp_v,
                         values=[USE_GLOBAL]+REMOVAL_PLAYLIST_ACTIONS,
                         state="readonly").pack(fill="x")
            self.save_btn = tk.Button(wrap, text="Speichern", command=self._save,
                                      bg=ACCENT, fg="white", relief="flat",
                                      padx=18, pady=8,
                                      font=("Helvetica",10,"bold"), state="disabled")
            self.save_btn.pack(anchor="e", pady=16)

        def _on_url_change(self):
            for w in self.result_frame.winfo_children(): safe_destroy(w)
            for w in self.name_frame.winfo_children(): safe_destroy(w)
            self._detected = None
            self._name_var.set("")
            self.save_btn.config(state="disabled")
            url = self.url_e.get().strip()
            if not url: return
            result = detect_url(url)
            if not result:
                tk.Label(self.result_frame,
                         text="URL nicht erkannt. Unterstuetzte Muster: "
                              "YouTube, Spotify, SoundCloud, Apple Music.",
                         bg=BG_MAIN, fg=ERROR, wraplength=560, justify="left").pack(anchor="w")
                return
            if "error" in result:
                tk.Label(self.result_frame, text=result["error"],
                         bg=BG_MAIN, fg=ERROR, wraplength=560, justify="left").pack(anchor="w")
                return
            self._detected = result
            svc = SERVICES.get(result["service"], {}).get("label", result["service"])
            tl = "Einzelsong" if result["type"] == "single" else "Playlist"
            tk.Label(self.result_frame, text=f"Erkannt: {svc} - {tl}",
                     bg=BG_MAIN, fg=SUCCESS,
                     font=("Helvetica",10,"bold")).pack(anchor="w")
            if result["type"] == "playlist":
                tk.Label(self.name_frame, text="Playlist-Name (Jellyfin)",
                         bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica",9)).pack(anchor="w")
                e = tk.Entry(self.name_frame, textvariable=self._name_var,
                             bg=BG_CARD, fg=TEXT, relief="flat",
                             font=("Helvetica",10))
                e.pack(fill="x", pady=(2,0))
                self._name_fetch_gen += 1; gen = self._name_fetch_gen
                def work():
                    name, err = fetch_playlist_name(result["url"], result["service"])
                    def apply():
                        if gen != self._name_fetch_gen: return
                        try:
                            if not self.winfo_exists(): return
                        except Exception: return
                        if name and not self._name_var.get().strip():
                            self._name_var.set(name)
                        self._validate_save()
                    try: self.after(0, apply)
                    except tk.TclError: pass
                threading.Thread(target=work, daemon=True).start()
                self._name_var.trace_add("write", lambda *a: self._validate_save())
            else:
                self._validate_save()

        def _validate_save(self):
            if not self._detected:
                self.save_btn.config(state="disabled"); return
            if self._detected["type"] == "playlist":
                if self._name_var.get().strip():
                    self.save_btn.config(state="normal")
                else:
                    self.save_btn.config(state="disabled")
            else:
                self.save_btn.config(state="normal")

        def _save(self):
            if not self._detected: return
            url = self.url_e.get().strip()
            result = detect_url(url)
            if not result or "error" in result:
                messagebox.showerror("Fehler","URL ungueltig."); return
            svc = result["service"]; itype = result["type"]
            pl = self._name_var.get().strip() if itype == "playlist" else ""
            if itype == "playlist" and not pl:
                messagebox.showwarning("Fehler","Playlist-Name erforderlich."); return
            us = self.user.setdefault("sources", [])
            if any(s["url"] == url and s["type"] == svc for s in us):
                messagebox.showwarning("Fehler","Quelle existiert bereits."); return
            entry = {"type":svc,"item_type":itype,"url":url,"playlist_name":pl}
            rf, rp = self.rf_v.get(), self.rp_v.get()
            if rf != USE_GLOBAL: entry["removal_file_action"] = rf
            if rp != USE_GLOBAL: entry["removal_playlist_action"] = rp
            us.append(entry)
            save_cfg(self.cfg)
            self.destroy(); self.on_done()

    class ConflictDialog(tk.Toplevel):
        def __init__(self, master, cfg, conflicts, on_done):
            super().__init__(master)
            self.cfg = cfg; self.conflicts = conflicts; self.on_done = on_done
            self.decisions = {}
            self.title("Konflikte aufloesen"); self.configure(bg=BG_MAIN)
            center(self, 800, 680); self.grab_set(); self._build()

        def _build(self):
            wrap = tk.Frame(self, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=24, pady=20)
            tk.Label(wrap, text=f"{len(self.conflicts)} Konflikt(e)",
                     bg=BG_MAIN, fg=TEXT, font=("Helvetica",14,"bold")).pack(anchor="w")
            tk.Label(wrap, text="Dateien mit gleichem Namen existieren - Entscheidung:",
                     bg=BG_MAIN, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", pady=(4,12))
            cv = tk.Frame(wrap, bg=BG_MAIN); cv.pack(fill="both", expand=True)
            canvas = tk.Canvas(cv, bg=BG_MAIN, highlightthickness=0)
            scroll = ttk.Scrollbar(cv, orient="vertical", command=canvas.yview)
            inner = tk.Frame(canvas, bg=BG_MAIN)
            inner.bind("<Configure>",
                       lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.create_window((0,0), window=inner, anchor="nw")
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            for c in self.conflicts: self._row(inner, c)
            ft = tk.Frame(wrap, bg=BG_MAIN); ft.pack(fill="x", pady=(12,0))
            tk.Button(ft, text="Spaeter", command=self._later, bg=BG_ENTRY,
                      fg=TEXT, relief="flat", padx=16, pady=8).pack(side="left")
            tk.Button(ft, text="Anwenden", command=self._apply, bg=ACCENT,
                      fg="white", relief="flat", padx=20, pady=8,
                      font=("Helvetica",10,"bold")).pack(side="right")

        def _row(self, parent, c):
            card = tk.Frame(parent, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            card.pack(fill="x", pady=6, padx=4)
            tk.Label(card, text=str(c.get("title") or "Unbekannt"),
                     bg=BG_CARD, fg=TEXT,
                     font=("Helvetica",10,"bold"), anchor="w").pack(fill="x", padx=12, pady=(8,2))
            tk.Label(card, text=f"Neu: {c['source_type']} ({c['source_id'][:30]})",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", padx=12)
            tk.Label(card,
                     text=("Vorh: "+(c.get("existing_source_id") or "unbekannt"))[:100],
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", padx=12)
            tk.Label(card, text=f"Pfad: {Path(c['proposed_path']).name}",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", padx=12, pady=(0,6))
            v = tk.StringVar(value="keep_both")
            self.decisions[c["id"]] = v
            for val, lbl in [("replace","Neu ersetzen"),
                             ("keep_both","Beide behalten"),
                             ("skip_new","Neu ueberspringen")]:
                tk.Radiobutton(card, text=lbl, value=val, variable=v,
                               bg=BG_CARD, fg=TEXT,
                               font=("Helvetica",9)).pack(anchor="w", padx=20, pady=1)

        def _apply(self):
            decisions = {cid: v.get() for cid, v in self.decisions.items()}
            cfg, state = self.cfg, load_state()
            self._set_busy()
            def work():
                try: apply_conflict_decisions(cfg, state, decisions)
                except Exception as e: log(f"apply_conflicts: {e}", "ERROR")
                try: self.after(0, self._done)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _later(self):
            self.destroy(); self.on_done()

        def _set_busy(self):
            def walk(w):
                try:
                    if isinstance(w, (tk.Button, tk.Radiobutton)):
                        w.config(state="disabled")
                except Exception: pass
                for c in w.winfo_children(): walk(c)
            walk(self)

        def _done(self):
            self.destroy(); self.on_done()

    class MainGUI(tk.Tk):
        def __init__(self, cfg):
            super().__init__()
            self.cfg = cfg; self.state = load_state()
            self.title(f"{APP} {VERSION}"); self.configure(bg=BG_MAIN)
            center(self, 1160, 780)
            self._queue_gen = 0; self._sync_running = False
            self._build(); self._show_queue()

        def _build(self):
            side = tk.Frame(self, bg=BG_SIDE, width=230)
            side.pack(side="left", fill="y"); side.pack_propagate(False)
            tk.Label(side, text=APP, fg=TEXT_LIGHT, bg=BG_SIDE,
                     font=("Helvetica",20,"bold")).pack(anchor="w", padx=24, pady=(28,2))
            tk.Label(side, text=f"v{VERSION}", fg="#94A3B8", bg=BG_SIDE,
                     font=("Helvetica",9)).pack(anchor="w", padx=24)
            self.nav_buttons = {}
            for lbl, cb in [("Queue",self._show_queue),
                            ("Nutzer",self._show_users),
                            ("Einstellungen",self._show_settings)]:
                b = tk.Button(side, text=lbl, command=cb, bg=BG_SIDE,
                              fg=TEXT_LIGHT, relief="flat", anchor="w",
                              padx=24, pady=12, font=("Helvetica",11),
                              activebackground=ACCENT, activeforeground="white")
                b.pack(fill="x", pady=1); self.nav_buttons[lbl] = b
            self.main = tk.Frame(self, bg=BG_MAIN)
            self.main.pack(side="right", fill="both", expand=True)

        def _set_nav_enabled(self, enabled):
            st = "normal" if enabled else "disabled"
            for b in self.nav_buttons.values(): b.config(state=st)

        def _clear(self):
            for w in self.main.winfo_children(): safe_destroy(w)

        def _header(self, title, subtitle="", right_widget=None):
            h = tk.Frame(self.main, bg=BG_MAIN)
            h.pack(fill="x", padx=32, pady=(28,8))
            left = tk.Frame(h, bg=BG_MAIN); left.pack(side="left")
            tk.Label(left, text=title, bg=BG_MAIN, fg=TEXT,
                     font=("Helvetica",20,"bold")).pack(anchor="w")
            if subtitle:
                tk.Label(left, text=subtitle, bg=BG_MAIN, fg=TEXT_MUTED,
                         font=("Helvetica",10)).pack(anchor="w")
            if right_widget: right_widget.pack(side="right", pady=8)
            return h

        def _conflict_banner(self):
            if not self.state.get("pending_conflicts"): return
            n = len(self.state["pending_conflicts"])
            banner = tk.Frame(self.main, bg=WARN)
            banner.pack(fill="x", padx=32, pady=(0,8))
            tk.Label(banner, text=f"{n} Konflikt(e) ausstehend", bg=WARN,
                     fg="white", font=("Helvetica",10,"bold")).pack(side="left",
                                                                   padx=12, pady=8)
            tk.Button(banner, text="Aufloesen", command=self._show_conflicts,
                      bg="white", fg=TEXT, relief="flat",
                      padx=12, pady=4).pack(side="right", padx=12, pady=6)

        def _show_queue(self):
            if self._sync_running: return
            self._clear(); self._queue_gen += 1; gen = self._queue_gen
            btn = tk.Button(self.main, text="Jetzt synchronisieren",
                            command=self._sync, bg=ACCENT, fg="white",
                            relief="flat", padx=18, pady=8,
                            font=("Helvetica",10,"bold"))
            self._header("Queue","Ausstehende Operationen", btn)
            self._conflict_banner()
            self.queue_frame = tk.Frame(self.main, bg=BG_CARD,
                                        highlightthickness=1,
                                        highlightbackground=BORDER)
            self.queue_frame.pack(fill="both", expand=True, padx=32, pady=12)
            tk.Label(self.queue_frame, text="Lade Quellen...", bg=BG_CARD,
                     fg=TEXT_MUTED).pack(pady=30)
            self.log_box = tk.Text(self.main, height=8, bg="#0F172A",
                                    fg="#94A3B8", relief="flat",
                                    font=("Monospace",9))
            self.log_box.pack(fill="x", padx=32, pady=(0,20))
            last = self.state.get("last_sync","-")
            self.log_box.insert("end", f"Bereit. Letzter Sync: {last}\n")
            threading.Thread(target=self._build_queue_bg, args=(gen,),
                             daemon=True).start()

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
            tk.Label(self.queue_frame, text=f"Queue-Fehler: {msg}",
                     bg=BG_CARD, fg=ERROR).pack(pady=30)

        def _render_queue(self, gen, ops):
            if gen != self._queue_gen: return
            try:
                if not self.queue_frame.winfo_exists(): return
            except Exception: return
            for w in self.queue_frame.winfo_children(): safe_destroy(w)
            if not ops:
                tk.Label(self.queue_frame,
                         text="Keine ausstehenden Operationen - alles synchron.",
                         bg=BG_CARD, fg=SUCCESS,
                         font=("Helvetica",11)).pack(pady=40)
                return
            fetches = [o for o in ops if o["type"] == "fetch"]
            removes = [o for o in ops if o["type"] == "remove"]
            pl_updates = [o for o in ops if o["type"] == "playlist_update"]
            tk.Label(self.queue_frame,
                     text=f"{len(fetches)} Download(s), {len(removes)} "
                          f"Entfernung(en), {len(pl_updates)} Playlist-Update(s)",
                     bg=BG_CARD, fg=TEXT_MUTED,
                     font=("Helvetica",9)).pack(anchor="w", padx=16, pady=(10,6))
            lb = tk.Frame(self.queue_frame, bg=BG_CARD)
            lb.pack(fill="both", expand=True, padx=8, pady=4)
            for op in ops[:200]:
                row = tk.Frame(lb, bg=BG_CARD)
                row.pack(fill="x", padx=8, pady=3)
                if op["type"] == "fetch":
                    icon, color = "DL", ACCENT
                    title = op.get("title") or op.get("source_id")
                elif op["type"] == "remove":
                    icon, color = "RM", WARN
                    title = op.get("title") or Path(op.get("path","?")).name
                else:
                    icon, color = "PL", SUCCESS
                    title = op.get("playlist","?")
                tk.Label(row, text=icon, bg=BG_CARD, fg=color,
                         font=("Helvetica",11,"bold"), width=2).pack(side="left")
                tk.Label(row, text=title, bg=BG_CARD, fg=TEXT,
                         anchor="w").pack(side="left", padx=6)
                tk.Label(row, text=op["user"], bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica",9)).pack(side="right")
            if len(ops) > 200:
                tk.Label(lb, text=f"... und {len(ops)-200} weitere",
                         bg=BG_CARD, fg=TEXT_MUTED).pack(pady=6)

        def _sync(self):
            if self._sync_running: return
            self._sync_running = True
            self._set_nav_enabled(False)
            self._clear()
            self._header("Sync laeuft","Bitte warten...")
            pf = tk.Frame(self.main, bg=BG_MAIN)
            pf.pack(fill="x", padx=32, pady=(0,8))
            self.progress_bar = ttk.Progressbar(pf, mode="determinate", maximum=100)
            self.progress_bar.pack(fill="x")
            self.progress_label = tk.Label(pf, text="Vorbereitung...", bg=BG_MAIN,
                                           fg=TEXT_MUTED, font=("Helvetica",9))
            self.progress_label.pack(anchor="w", pady=(4,0))
            self.progress = tk.Text(self.main, bg="#0F172A", fg="#94A3B8",
                                    relief="flat", font=("Monospace",10))
            self.progress.pack(fill="both", expand=True, padx=32, pady=12)
            def cb(msg, lvl="INFO", current=None, total=None):
                def do():
                    try:
                        if not self.progress.winfo_exists(): return
                        self.progress.insert("end", msg+"\n")
                        self.progress.see("end")
                        if lvl == "ERROR":
                            self.progress.tag_add("err","end-2l","end-1c")
                            self.progress.tag_config("err", foreground=ERROR)
                        if current is not None and total:
                            self.progress_bar["maximum"] = total
                            self.progress_bar["value"] = current
                            self.progress_label.config(
                                text=f"{current} / {total}")
                    except Exception: pass
                try: self.after(0, do)
                except tk.TclError: pass
            def work():
                try: process_queue(self.cfg, self.state, cb)
                except Exception as e:
                    log(f"process_queue: {e}", "ERROR")
                    cb(f"Fehler: {e}", "ERROR")
                try: self.after(0, self._sync_done)
                except tk.TclError: pass
            threading.Thread(target=work, daemon=True).start()

        def _sync_done(self):
            self._sync_running = False
            self._set_nav_enabled(True)
            self.state = load_state()
            if self.state.get("pending_conflicts"):
                self._show_conflicts(after=lambda: self._show_queue())
            else:
                self._show_queue()

        def _show_conflicts(self, after=None):
            conflicts = self.state.get("pending_conflicts", [])
            if not conflicts:
                if after: after()
                return
            def done():
                self.state = load_state()
                if after: after()
                else: self._show_queue()
            ConflictDialog(self, self.cfg, conflicts, on_done=done)

        def _show_users(self):
            if self._sync_running: return
            self._clear()
            b = tk.Button(self.main, text="+ Nutzer hinzufuegen",
                          command=self._add_user, bg=ACCENT, fg="white",
                          relief="flat", padx=18, pady=8,
                          font=("Helvetica",10,"bold"))
            self._header("Nutzer","Jellyfin-Benutzer + Pfad + Quellen", b)
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=32, pady=12)
            if not self.cfg["users"]:
                tk.Label(wrap, text="Noch keine Nutzer angelegt.",
                         bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica",11)).pack(pady=40)
                return
            for u in self.cfg["users"]:
                row = tk.Frame(wrap, bg=BG_CARD)
                row.pack(fill="x", padx=16, pady=8)
                tk.Label(row, text=u["name"], width=16, anchor="w",
                         bg=BG_CARD, fg=TEXT,
                         font=("Helvetica",10,"bold")).pack(side="left")
                tk.Label(row, text=f"{len(u.get('sources',[]))} Quelle(n)",
                         bg=BG_CARD, fg=TEXT_MUTED).pack(side="left", padx=6)
                tk.Label(row, text=u["path"], bg=BG_CARD, fg=TEXT_MUTED,
                         font=("Helvetica",9)).pack(side="left", padx=6)
                tk.Button(row, text="Loeschen", bg=BG_ENTRY, fg=ERROR,
                          relief="flat", padx=10,
                          command=lambda uu=u: self._del_user(uu)
                          ).pack(side="right", padx=6)
                tk.Button(row, text="Quellen", bg=BG_ENTRY, fg=TEXT,
                          relief="flat", padx=10,
                          command=lambda uu=u: self._manage_sources(uu)
                          ).pack(side="right")

        def _add_user(self):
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
            UserDialog(self, self.cfg, jf_users,
                       on_done=lambda: (save_cfg(self.cfg), self._show_users()))

        def _manage_sources(self, user):
            dlg = tk.Toplevel(self)
            dlg.title(f"Quellen - {user['name']}")
            dlg.configure(bg=BG_MAIN); center(dlg, 760, 520); dlg.grab_set()
            wrap = tk.Frame(dlg, bg=BG_MAIN)
            wrap.pack(fill="both", expand=True, padx=24, pady=20)
            tk.Label(wrap, text=f"Quellen fuer {user['name']}", bg=BG_MAIN,
                     fg=TEXT, font=("Helvetica",14,"bold")).pack(anchor="w")
            lst = tk.Frame(wrap, bg=BG_CARD, highlightthickness=1,
                           highlightbackground=BORDER)
            lst.pack(fill="both", expand=True, pady=12)
            def render():
                for w in lst.winfo_children(): safe_destroy(w)
                if not user.get("sources"):
                    tk.Label(lst, text="Keine Quellen.", bg=BG_CARD,
                             fg=TEXT_MUTED).pack(pady=20); return
                for idx, s in enumerate(user["sources"]):
                    row = tk.Frame(lst, bg=BG_CARD)
                    row.pack(fill="x", padx=12, pady=5)
                    tk.Label(row,
                             text=SERVICES.get(s["type"], {}).get("label", s["type"]),
                             width=14, anchor="w", bg=BG_CARD, fg=TEXT,
                             font=("Helvetica",10,"bold")).pack(side="left")
                    tlabel = "Einzelsong" if s["item_type"] == "single" else "Playlist"
                    display = s.get("playlist_name") or s["url"][:50]
                    tk.Label(row, text=f"{tlabel}: {display}", bg=BG_CARD,
                             fg=TEXT_MUTED).pack(side="left", padx=6)
                    tk.Button(row, text="Entfernen", bg=BG_ENTRY, fg=ERROR,
                              relief="flat", padx=8,
                              command=lambda i=idx: remove_source(i)
                              ).pack(side="right")
            def remove_source(idx):
                if messagebox.askyesno("Entfernen","Quelle wirklich entfernen?"):
                    user["sources"].pop(idx)
                    save_cfg(self.cfg); render()
            def add_source():
                SourceDialog(dlg, self.cfg, user,
                             on_done=lambda: (render(), save_cfg(self.cfg)))
            render()
            tk.Button(wrap, text="+ Quelle hinzufuegen", command=add_source,
                      bg=ACCENT, fg="white", relief="flat", padx=14, pady=6,
                      font=("Helvetica",10,"bold")).pack(anchor="w", pady=8)
            tk.Button(wrap, text="Schliessen", command=dlg.destroy,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=14, pady=6).pack(anchor="e")

        def _del_user(self, user):
            if not messagebox.askyesno("Loeschen",
                    f"Nutzer {user['name']} entfernen? Dateien bleiben auf Platte."):
                return
            self.cfg["users"] = [u for u in self.cfg["users"]
                                 if u["name"] != user["name"]]
            save_cfg(self.cfg); self._show_users()

        def _show_settings(self):
            if self._sync_running: return
            self._clear()
            self._header("Einstellungen","Konfiguration und Wartung")
            wrap = tk.Frame(self.main, bg=BG_CARD, highlightthickness=1,
                            highlightbackground=BORDER)
            wrap.pack(fill="both", expand=True, padx=32, pady=12)
            def field(label, key, show=None):
                tk.Label(wrap, text=label, bg=BG_CARD,
                         fg=TEXT_MUTED).pack(anchor="w", padx=16, pady=(10,2))
                e = tk.Entry(wrap, bg=BG_ENTRY, fg=TEXT, relief="flat",
                             font=("Helvetica",10), show=show or "")
                e.insert(0, str(self.cfg.get(key,""))); e.pack(fill="x", padx=16)
                return e
            self.f_url = field("Jellyfin-URL","jellyfin_url")
            self.f_key = field("API-Key","jellyfin_api_key", show="*")
            self.f_mr = field("Musik-Root","music_root")
            self.f_vp = field("Vaultune-Pfad","vaultune_path")
            self.f_cron = field("Cron-Schedule","cron_schedule")
            tk.Label(wrap, text="Admin-User (leer = Vaultune-Pfad)",
                     bg=BG_CARD, fg=TEXT_MUTED).pack(anchor="w", padx=16, pady=(10,2))
            users = [""] + [u["name"] for u in self.cfg["users"]]
            self.f_au = tk.StringVar(value=self.cfg.get("admin_user") or "")
            ttk.Combobox(wrap, textvariable=self.f_au, values=users,
                         state="readonly").pack(fill="x", padx=16)
            btns = tk.Frame(wrap, bg=BG_CARD)
            btns.pack(fill="x", padx=16, pady=16)
            tk.Button(btns, text="Speichern", command=self._save_settings,
                      bg=ACCENT, fg="white", relief="flat", padx=16, pady=8,
                      font=("Helvetica",10,"bold")).pack(side="left")
            tk.Button(btns, text="Setup erneut", command=self._rerun_setup,
                      bg=BG_ENTRY, fg=TEXT, relief="flat",
                      padx=16, pady=8).pack(side="left", padx=8)
            tk.Button(btns, text="Abhaengigkeiten pruefen",
                      command=self._check_deps, bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=16, pady=8).pack(side="left")
            tk.Button(btns, text="Cron neu schreiben",
                      command=self._cron_rewrite, bg=BG_ENTRY, fg=TEXT,
                      relief="flat", padx=16, pady=8).pack(side="left")

        def _save_settings(self):
            self.cfg["jellyfin_url"] = self.f_url.get().strip()
            self.cfg["jellyfin_api_key"] = self.f_key.get().strip()
            self.cfg["music_root"] = self.f_mr.get().strip()
            self.cfg["vaultune_path"] = (self.f_vp.get().strip()
                or str(Path(self.cfg["music_root"]) / "_vaultune"))
            self.cfg["cron_schedule"] = self.f_cron.get().strip()
            self.cfg["admin_user"] = self.f_au.get() or None
            save_cfg(self.cfg)
            cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            messagebox.showinfo("Gespeichert","Einstellungen gespeichert.")

        def _rerun_setup(self):
            def done(new_cfg):
                if new_cfg:
                    self.cfg.clear(); self.cfg.update(new_cfg)
                self._show_settings()
            SetupWizard(self, self.cfg, on_done=done, first_run=False)

        def _check_deps(self):
            lines = []
            for name, pkg, kind in DEPS_REQUIRED + DEPS_OPTIONAL:
                lines.append(f"{'OK' if check_dep(name) else 'FEHLT'} {name} ({kind}: {pkg})")
            lines.append(f"{'OK' if HAS_TK else 'FEHLT'} tkinter")
            messagebox.showinfo("Abhaengigkeiten","\n".join(lines))

        def _cron_rewrite(self):
            ok = cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
            messagebox.showinfo("Cron", "OK" if ok else "Fehlgeschlagen")

# ═════════════════════════════════════════════════════════════════════════════
# Entry point
# ═════════════════════════════════════════════════════════════════════════════
def main():
    if "--cron" in sys.argv:
        cfg = load_cfg()
        state = load_state()
        ok, summary = process_queue(cfg, state)
        log(f"Cron: ok={ok} summary={summary}")
        if state.get("pending_conflicts"):
            log(f"Cron: {len(state['pending_conflicts'])} Konflikt(e) - GUI oeffnen", "WARN")
        return
    if not HAS_TK:
        print("tkinter fehlt - sudo apt install python3-tk", file=sys.stderr)
        sys.exit(1)
    cfg = load_cfg()
    if not cfg.get("setup_complete"):
        root = tk.Tk(); root.withdraw()
        def done(new_cfg):
            try: root.destroy()
            except Exception: pass
            if new_cfg: MainGUI(new_cfg).mainloop()
        SetupWizard(root, cfg, on_done=done, first_run=True)
        root.mainloop()
    else:
        MainGUI(cfg).mainloop()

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
