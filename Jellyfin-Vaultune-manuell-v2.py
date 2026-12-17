tcsoc@matrix:~/Documents$ python3 Jellyfin-Vaultune-manuell-v2.py
  File "/home/tcsoc/Documents/Jellyfin-Vaultune-manuell-v2.py", line 1530
    continue
SyntaxError: expected 'except' or 'finally' block
tcsoc@matrix:~/Documents$ 

#!/usr/bin/env python3
"""
Vaultune v26.2 — Jellyfin Music Sync (Final, test-ready)
Single file. GUI only. Music folder = audio only. Playlists = Jellyfin only.
Tags = VAULTUNE_* custom metadata (Jellyfin ignores).
Conflicts require GUI resolution (cron defers to next GUI session).
"""

# ═══ Imports ═══════════════════════════════════════════════════════════════
import os, sys, json, re, time, shutil, hashlib, threading, subprocess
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

# ═══ Constants ═════════════════════════════════════════════════════════════
APP, VERSION = "Vaultune", "26.2"
CFG_DIR    = Path.home() / ".config" / "vaultune"
CFG_FILE   = CFG_DIR / "config.json"
STATE_FILE = CFG_DIR / "state.json"
LOG_FILE   = CFG_DIR / "vaultune.log"

BG_MAIN, BG_SIDE, BG_CARD    = "#F8FAFC", "#0F172A", "#FFFFFF"
BG_ENTRY, ACCENT             = "#F1F5F9", "#0D9488"
TEXT, TEXT_MUTED, TEXT_LIGHT = "#0F172A", "#64748B", "#F8FAFC"
BORDER, SUCCESS, WARN, ERROR = "#E2E8F0", "#16A34A", "#F59E0B", "#DC2626"

TAG_SOURCE      = "VAULTUNE_SOURCE"
TAG_SOURCE_ID   = "VAULTUNE_SOURCE_ID"
TAG_SOURCE_KEY  = "VAULTUNE_SOURCE_KEY"
TAG_USER        = "VAULTUNE_USER"
TAG_PLAYLIST    = "VAULTUNE_PLAYLIST"
TAG_LOCAL_ONLY  = "VAULTUNE_LOCAL_ONLY"
TAG_ADDED       = "VAULTUNE_ADDED"
TAG_SYNCED      = "VAULTUNE_SYNCED"
TAG_TITLE       = "VAULTUNE_TITLE"
TAG_PREFIX      = "VAULTUNE_"

AUDIO_EXTS = {".mp3",".m4a",".flac",".ogg",".opus",".wav",".aac",".wma"}
INTERNAL_FOLDERS = {"_incoming", "_local_only", "_vaultune"}

SERVICES = {
    "ytmusic":    {"label":"YouTube Music","tool":"yt-dlp","types":["single","playlist","profile"]},
    "soundcloud": {"label":"SoundCloud",   "tool":"yt-dlp","types":["single","playlist","profile"]},
    "spotify":    {"label":"Spotify",      "tool":"spotdl","types":["single","playlist"]},
    "applemusic": {"label":"Apple Music",  "tool":"gamdl", "types":["single"]},
}
ITEM_TYPES = {"single":"Einzelsong","playlist":"Playlist","profile":"Profil / Kanal","library":"Mediathek (Token)"}
REMOVAL_FILE_ACTIONS    = ["delete","tag_local_only","move_to_user_local_only"]
REMOVAL_PLAYLIST_ACTIONS = ["move_to_local_only","delete","keep"]
USE_GLOBAL = "__use_global__"

DEFAULT_CFG = {
    "jellyfin_url":"", "jellyfin_api_key":"",
    "music_root": str(Path.home()/"Music"/"Vaultune"),
    "vaultune_path":"",
    "local_only_mode":"per_user",
    "removal_file_action":"tag_local_only",
    "removal_playlist_action":"move_to_local_only",
    "cron_enabled": True, "cron_schedule":"0 4 * * *",
    "admin_mode":"vaultune_path", "admin_user": None,
    "users":[], "setup_complete": False,
    "jellyfin_scan_wait": 10,
}

DEPS_REQUIRED = [("ffmpeg","ffmpeg","apt"),("ffprobe","ffmpeg","apt"),
                 ("yt-dlp","yt-dlp","pip"),("mutagen","mutagen","pip")]
DEPS_OPTIONAL = [("spotdl","spotdl","pip"),("gamdl","gamdl","pip")]

# ═══ Utilities ═════════════════════════════════════════════════════════════
_log_lock = threading.Lock()

def log(msg, lvl="INFO"):
    with _log_lock:
        try:
            CFG_DIR.mkdir(parents=True, exist_ok=True)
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

def which(name):
    return shutil.which(name) is not None

def source_key(url, src_type):
    return hashlib.md5(f"{src_type}:{url}".encode("utf-8")).hexdigest()[:10]

def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if CFG_FILE.exists():
        try:
            with open(CFG_FILE) as f:
                cfg.update(json.load(f))
        except Exception as e:
            log(f"Config: {e}", "ERROR")
    if not cfg.get("vaultune_path"):
        cfg["vaultune_path"] = str(Path(cfg["music_root"]) / "_vaultune")
    return cfg

def save_cfg(cfg):
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CFG_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    tmp.replace(CFG_FILE)

def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE) as f:
                s = json.load(f)
            s.setdefault("pending_conflicts", [])
            s.setdefault("last_sync", None)
            s.setdefault("last_summary", None)
            return s
        except Exception:
            pass
    return {"last_sync": None, "last_summary": None, "pending_conflicts": []}

def save_state(s):
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
    tmp.replace(STATE_FILE)

def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or ""))
    s = s.strip(" .")
    return s[:120] or "Unknown"

def _has_internal(f):
    try:
        return any(p in INTERNAL_FOLDERS or p.startswith("_incoming")
                   for p in f.parts)
    except Exception:
        return False

def _unique_path(target):
    if not target.exists():
        return target
    base, ext = target.stem, target.suffix
    for n in range(2, 1000):
        alt = target.with_name(f"{base} ({n}){ext}")
        if not alt.exists():
            return alt
    return target.with_name(f"{base} ({int(time.time())}){ext}")

# ═══ Tag System ════════════════════════════════════════════════════════════
_tag_cache, _tag_cache_lock = {}, threading.Lock()

def read_tags(path):
    try:
        from mutagen import File as MF
        f = MF(str(path))
        if f is None or f.tags is None:
            return {}
        out = {}
        try:
            for fr in f.tags.getall("TXXX"):
                desc = getattr(fr, "desc", "")
                if desc.startswith(TAG_PREFIX):
                    out[desc] = str(fr.text[0]) if fr.text else ""
            if out:
                return out
        except AttributeError:
            pass
        try:
            for k, v in f.tags.items():
                if k.startswith("----:com.apple.iTunes:VAULTUNE_"):
                    name = k.split(":")[-1]
                    if isinstance(v, list) and v:
                        val = v[0]
                        out[name] = (val.decode("utf-8","ignore")
                                     if isinstance(val, bytes) else str(val))
                    else:
                        out[name] = str(v)
            if out:
                return out
        except Exception:
            pass
        try:
            for k in f.tags.keys():
                if str(k).upper().startswith(TAG_PREFIX):
                    v = f.tags[k]
                    out[str(k).upper()] = str(v[0]) if isinstance(v, list) else str(v)
        except Exception:
            pass
        return out
    except Exception as e:
        log(f"read_tags {path}: {e}", "WARN")
        return {}

def read_tags_cached(path):
    try:
        st = os.stat(path)
        key = (str(path), st.st_mtime, st.st_size)
        with _tag_cache_lock:
            if key in _tag_cache:
                return _tag_cache[key]
        tags = read_tags(path)
        with _tag_cache_lock:
            _tag_cache[key] = tags
        return tags
    except Exception:
        return read_tags(path)

def invalidate_tag_cache(path=None):
    with _tag_cache_lock:
        if path is None:
            _tag_cache.clear()
        else:
            for k in list(_tag_cache.keys()):
                if k[0] == str(path):
                    del _tag_cache[k]

def write_tags(path, new_tags):
    try:
        from mutagen import File as MF
        f = MF(str(path))
        if f is None:
            return False
        if f.tags is None:
            f.add_tags()
        clean = {k: str(v) for k, v in new_tags.items()
                 if k.startswith(TAG_PREFIX) and v is not None}
        try:
            from mutagen.id3 import TXXX
            if hasattr(f.tags, "getall"):
                for fr in list(f.tags.getall("TXXX")):
                    if getattr(fr, "desc", "").startswith(TAG_PREFIX):
                        f.tags.delall(f"TXXX:{fr.desc}")
                for k, v in clean.items():
                    f.tags.add(TXXX(encoding=3, desc=k, text=[v]))
                f.save()
                invalidate_tag_cache(path)
                return True
        except Exception:
            pass
        try:
            from mutagen.mp4 import MP4
            if isinstance(f, MP4):
                for k in list(f.tags.keys()):
                    if k.startswith("----:com.apple.iTunes:VAULTUNE_"):
                        del f.tags[k]
                for k, v in clean.items():
                    f.tags[f"----:com.apple.iTunes:{k}"] = [v.encode("utf-8")]
                f.save()
                invalidate_tag_cache(path)
                return True
        except Exception:
            pass
        try:
            for k in list(f.tags.keys()):
                if str(k).upper().startswith(TAG_PREFIX):
                    del f.tags[k]
            for k, v in clean.items():
                f.tags[k] = v
            f.save()
            invalidate_tag_cache(path)
            return True
        except Exception:
            pass
        return False
    except Exception as e:
        log(f"write_tags {path}: {e}", "WARN")
        return False

def scan_folder(folder):
    p = Path(folder)
    if not p.exists():
        return 0, 0, []
    total = tagged = 0
    untagged = []
    for f in p.rglob("*"):
        if _has_internal(f):
            continue
        if f.suffix.lower() not in AUDIO_EXTS:
            continue
        total += 1
        tags = read_tags_cached(f)
        if tags.get(TAG_SOURCE_ID):
            tagged += 1
        else:
            untagged.append(str(f))
    return total, tagged, untagged

# ═══ Jellyfin Client ═══════════════════════════════════════════════════════
class Jellyfin:
    def __init__(self, url, key):
        self.url = (url or "").rstrip("/")
        self.key = key or ""
        self._audio_cache = {}

    def _req(self, method, path, data=None, params=None, timeout=30):
        if not self.url or not self.key:
            return False, "Konfiguration fehlt"
        u = self.url + path
        if params:
            u += "?" + urllib.parse.urlencode(params)
        h = {"X-Emby-Token": self.key, "Content-Type": "application/json",
             "Accept": "application/json"}
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(u, data=body, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
                return True, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            msgs = {401:"API-Key ungültig",403:"Zugriff verweigert",404:"Nicht gefunden"}
            return False, f"HTTP {e.code}: {msgs.get(e.code, e.reason)}"
        except urllib.error.URLError as e:
            return False, f"Netzwerkfehler: {e.reason}"
        except Exception as e:
            return False, str(e)

    def test(self):
        return self._req("GET", "/System/Info")

    def users(self):
        ok, d = self._req("GET", "/Users")
        return d if ok and isinstance(d, list) else []

    def playlists(self, user_id):
        ok, d = self._req("GET", f"/Users/{user_id}/Items",
                          params={"Recursive":"true","IncludeItemTypes":"Playlist"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []

    def playlist_items(self, playlist_id):
        ok, d = self._req("GET", f"/Playlists/{playlist_id}/Items",
                          params={"Fields":"Path"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []

    def create_playlist(self, name, user_id):
        ok, d = self._req("POST", "/Playlists",
                          data={"Name":name,"UserId":user_id,"IsPublic":False})
        if ok and isinstance(d, dict) and d.get("Id"):
            return d["Id"], None
        return None, str(d)

    def add_to_playlist(self, playlist_id, ids):
        if not ids:
            return True, None
        ok, d = self._req("POST", f"/Playlists/{playlist_id}/Items",
                          params={"Ids": ",".join(ids)})
        return ok, (None if ok else str(d))

    def remove_from_playlist(self, playlist_id, entry_ids):
        if not entry_ids:
            return True, None
        ok, d = self._req("DELETE", f"/Playlists/{playlist_id}/Items",
                          params={"EntryIds": ",".join(entry_ids)})
        return ok, (None if ok else str(d))

    def scan(self):
        ok, _ = self._req("POST", "/Library/Refresh")
        return ok

    def all_audio(self, user_id):
        if user_id in self._audio_cache:
            return self._audio_cache[user_id]
        items = []
        ok, d = self._req("GET", f"/Users/{user_id}/Items",
                          params={"Recursive":"true","IncludeItemTypes":"Audio",
                                  "Fields":"Path"})
        if ok and isinstance(d, dict):
            items = d.get("Items", [])
        self._audio_cache[user_id] = items
        return items

    def invalidate_cache(self, user_id=None):
        if user_id is None:
            self._audio_cache.clear()
        else:
            self._audio_cache.pop(user_id, None)

    def item_by_path(self, user_id, path, retries=4):
        for i in range(retries):
            for it in self.all_audio(user_id):
                if it.get("Path") == path:
                    return it
            if i < retries - 1:
                time.sleep(2)
                self.invalidate_cache(user_id)
        return None

# ═══ Source Handlers ═══════════════════════════════════════════════════════
def _parse_ytdlp_json(out):
    items = []
    for line in out.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        extractor = (d.get("extractor") or "").lower()
        item_url = d.get("url") or d.get("webpage_url") or ""
        if not item_url and d.get("id") and "youtube" in extractor:
            item_url = f"https://www.youtube.com/watch?v={d['id']}"
        if not item_url:
            continue
        items.append({
            "id": d.get("id") or item_url, "url": item_url,
            "title": d.get("title", ""),
            "artist": d.get("artist") or d.get("uploader") or d.get("channel", ""),
            "album": d.get("album", ""),
        })
    return items

def fetch_items(url, src_type, item_type, token=None):
    url = (url or "").strip()
    if not url:
        return False, [], "URL leer"
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"):
            return False, [], "yt-dlp nicht installiert"
        cmd = ["yt-dlp","--no-warnings","--skip-download","--print-json"]
        cmd += ["--no-playlist"] if item_type == "single" else ["--flat-playlist"]
        cmd.append(url)
        ok, out, err = run_cmd(cmd, timeout=180)
        if not ok:
            return False, [], err.strip()[:200] or "yt-dlp Fehler"
        items = _parse_ytdlp_json(out)
        if not items:
            return False, [], "Keine Einträge gefunden"
        return True, items, None
    if src_type == "spotify":
        if not which("spotdl"):
            return False, [], "spotdl nicht installiert"
        ok, out, err = run_cmd(["spotdl","--dry-run","--print","url",url], timeout=180)
        if not ok:
            return False, [], err.strip()[:200] or "spotdl Fehler"
        items = []
        for line in out.strip().split("\n"):
            line = line.strip()
            if not line.startswith("http"):
                continue
            m = re.search(r"/track/([A-Za-z0-9]+)", line)
            tid = m.group(1) if m else line
            items.append({"id":tid,"url":line,"title":"","artist":"","album":""})
        return (True, items, None) if items else (False, [], "Keine Tracks gefunden")
    if src_type == "applemusic":
        if not which("gamdl"):
            return False, [], "gamdl nicht installiert"
        if item_type != "single":
            return False, [], "Apple Music: nur Einzelsong"
        return True, [{"id":url.split("/")[-1].split("?")[0],
                       "url":url,"title":"","artist":"","album":""}], None
    return False, [], f"Unbekannter Dienst: {src_type}"

def download_track(url, src_type, per_track_dir, progress=None):
    d = Path(per_track_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return False, None, f"Ordner: {e}"
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"):
            return False, None, "yt-dlp nicht installiert"
        ok, out, err = run_cmd(
            ["yt-dlp","-x","--audio-format","mp3","--audio-quality","0",
             "--no-playlist","--no-warnings",
             "-o", str(d / "%(title)s.%(ext)s"), url], timeout=600)
        if not ok:
            return False, None, err.strip()[:200] or "Download fehlgeschlagen"
    elif src_type == "spotify":
        if not which("spotdl"):
            return False, None, "spotdl nicht installiert"
        ok, out, err = run_cmd(
            ["spotdl","download",url,
             "--output",str(d/"{artist} - {title}.{ext}"),"--format","mp3"],
            timeout=600)
        if not ok:
            return False, None, err.strip()[:200] or "spotdl Fehler"
    elif src_type == "applemusic":
        if not which("gamdl"):
            return False, None, "gamdl nicht installiert"
        ok, out, err = run_cmd(
            ["gamdl",url,"-o",str(d/"{artist}/{album}/{title}.{ext}")],
            timeout=600)
        if not ok:
            return False, None, err.strip()[:200] or "gamdl Fehler"
    else:
        return False, None, f"Unbekannter Dienst: {src_type}"
    files = [f for f in d.rglob("*") if f.suffix.lower() in AUDIO_EXTS]
    if not files:
        return False, None, "Keine Audiodatei nach Download"
    if len(files) > 1:
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        if progress:
            progress(f"  ⚠ {len(files)} Dateien — nehme neueste")
    return True, str(files[0]), None

# ═══ Queue Engine ══════════════════════════════════════════════════════════
def _resolve_removal(cfg, user, source, field):
    if source and source.get(field) and source[field] != USE_GLOBAL:
        return source[field]
    if user.get(field) and user[field] != USE_GLOBAL:
        return user[field]
    return cfg[field]

def build_queue(cfg, progress=None):
    def p(m):
        if progress:
            progress(m)
    ops = []
    for user in cfg.get("users", []):
        uname = user["name"]
        folder = Path(user["path"])
        if not folder.exists():
            p(f"⚠ {uname}: Ordner fehlt ({folder})")
            continue
        if not user.get("sources"):
            continue
        existing = {}
        for f in folder.rglob("*"):
            if _has_internal(f):
                continue
            if f.suffix.lower() not in AUDIO_EXTS:
                continue
            tags = read_tags_cached(f)
            sid = tags.get(TAG_SOURCE_ID)
            if sid:
                existing[sid] = {"path": str(f), "tags": tags}
        current_ids, skipped_keys = set(), set()
        for src in user["sources"]:
            skey = source_key(src["url"], src["type"])
            label = SERVICES.get(src["type"], {}).get("label", src["type"])
            p(f"Quelle: {label} — {src.get('playlist_name') or src['url'][:40]}")
            ok, items, err = fetch_items(src["url"], src["type"],
                                         src["item_type"], src.get("token"))
            if not ok:
                p(f"  ⚠ {err[:100]}")
                skipped_keys.add(skey)
                continue
            p(f"  → {len(items)} Einträge")
            for it in items:
                sid = f"{src['type']}:{it['id']}"
                current_ids.add(sid)
                if sid not in existing:
                    expose = src.get("expose_playlist", True)
                    ops.append({
                        "type":"fetch","user":uname,"source_type":src["type"],
                        "source_id":sid,"source_key":skey,"url":it["url"],
                        "title":it.get("title",""),"artist":it.get("artist",""),
                        "album":it.get("album",""),
                        "playlist":src.get("playlist_name") or "",
                        "local_only": src["item_type"] == "single" or not expose,
                    })
        for sid, meta in existing.items():
            if sid in current_ids:
                continue
            tags = meta["tags"]
            if tags.get(TAG_USER) != uname:
                continue
            skey = tags.get(TAG_SOURCE_KEY, "")
            if skey in skipped_keys:
                continue
            src = next((s for s in user["sources"]
                        if source_key(s["url"], s["type"]) == skey), None)
            ops.append({
                "type":"remove","user":uname,"path":meta["path"],"source_id":sid,
                "title":tags.get(TAG_TITLE) or Path(meta["path"]).stem,
                "playlist":tags.get(TAG_PLAYLIST, ""),
                "local_only":tags.get(TAG_LOCAL_ONLY) == "1",
                "file_action":_resolve_removal(cfg, user, src, "removal_file_action"),
                "playlist_action":_resolve_removal(cfg, user, src, "removal_playlist_action"),
            })
    return ops

def admin_target_path(cfg):
    if cfg.get("admin_mode") == "user" and cfg.get("admin_user"):
        u = next((u for u in cfg["users"] if u["name"] == cfg["admin_user"]), None)
        if u:
            return Path(u["path"]) / "_local_only"
    return Path(cfg["vaultune_path"])

def _do_playlist_removal(cfg, jf, jf_users, op, p):
    """Playlist removal BEFORE file ops — finds item by original path."""
    user = next((u for u in cfg["users"] if u["name"] == op["user"]), None)
    if not user:
        return
    pl_name = op.get("playlist", "")
    pa = op.get("playlist_action", "keep")
    if not pl_name or pa == "keep":
        return
    jfu = jf_users.get(user["jellyfin_user"])
    if not jfu:
        return
    uid = jfu["Id"]
    pls = {pl["Name"]: pl["Id"] for pl in jf.playlists(uid)}
    pid = pls.get(pl_name)
    if not pid:
        return
    items = jf.playlist_items(pid)
    target = next((it for it in items if it.get("Path") == op["path"]), None)
    if not target:
        return
    if pa == "delete":
        ok, _ = jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
        if ok:
            p(f"  ✖ '{pl_name}': {target.get('Name','?')} entfernt")
    elif pa == "move_to_local_only":
        jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
        if not user.get("local_only"):
            p(f"  ⚠ Local-Only deaktiviert — nur aus '{pl_name}' entfernt")
            return
        lo_name = user.get("local_only_playlist_name", "Local Only")
        lo_pid = pls.get(lo_name)
        if not lo_pid:
            lo_pid, _ = jf.create_playlist(lo_name, uid)
        if lo_pid:
            jf.add_to_playlist(lo_pid, [target["Id"]])
            p(f"  ↪ '{pl_name}' → '{lo_name}'")

def _do_file_action(cfg, op, p):
    """File operation for one removal op. Returns (ok, counted)."""
    path = Path(op["path"])
    if not path.exists():
        p("  ⚠ Datei fehlt")
        return True, False
    fa = op["file_action"]
    if fa == "delete":
        try:
            path.unlink()
            p("  ✓ gelöscht")
            return True, True
        except Exception as e:
            p(f"  ✗ Löschen: {e}", "ERROR")
            return False, False
    elif fa == "tag_local_only":
        tags = read_tags_cached(path)
        tags[TAG_LOCAL_ONLY] = "1"
        tags[TAG_SYNCED] = datetime.now().isoformat()
        # TAG_PLAYLIST bleibt erhalten → reversibel
        if write_tags(str(path), tags):
            p("  ✓ als Local-Only getaggt")
            return True, True
        p("  ✗ Tag fehlgeschlagen", "ERROR")
        return False, False
    elif fa == "move_to_user_local_only":
        dest_dir = admin_target_path(cfg)
        try:
            if str(dest_dir) in str(path):
                tags = read_tags_cached(path)
                tags[TAG_LOCAL_ONLY] = "1"
                tags[TAG_SYNCED] = datetime.now().isoformat()
                write_tags(str(path), tags)
                p("  = bereits im Admin-Pfad")
                return True, True
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique_path(dest_dir / path.name)
            shutil.move(str(path), str(dest))
            tags = read_tags_cached(dest)
            tags[TAG_LOCAL_ONLY] = "1"
            tags[TAG_SYNCED] = datetime.now().isoformat()
            if cfg.get("admin_mode") == "user" and cfg.get("admin_user"):
                tags[TAG_USER] = cfg["admin_user"]
            else:
                tags[TAG_USER] = ""
            write_tags(str(dest), tags)
            p("  ✓ verschoben")
            return True, True
        except Exception as e:
            p(f"  ✗ Verschieben: {e}", "ERROR")
            return False, False
    return False, False

def _do_playlist_adds(cfg, jf, jf_users, p):
    """Append new files to Jellyfin playlists (append-only)."""
    total_added = 0
    for user in cfg.get("users", []):
        jfu = jf_users.get(user["jellyfin_user"])
        if not jfu:
            p(f"⚠ Jellyfin-User nicht gefunden: {user['jellyfin_user']}", "WARN")
            continue
        uid = jfu["Id"]
        user_path = Path(user["path"])
        if not user_path.exists():
            continue
        groups = defaultdict(list)
        local_only_files = []
        for f in user_path.rglob("*"):
            if _has_internal(f):
                continue
            if f.suffix.lower() not in AUDIO_EXTS:
                continue
            tags = read_tags_cached(f)
            if tags.get(TAG_USER) != user["name"]:
                continue
            if tags.get(TAG_LOCAL_ONLY) == "1":
                local_only_files.append(str(f))
            elif tags.get(TAG_PLAYLIST):
                groups[tags[TAG_PLAYLIST]].append(str(f))
        if local_only_files and user.get("local_only"):
            lo_name = user.get("local_only_playlist_name", "Local Only")
            groups[lo_name].extend(local_only_files)
        existing = {pl["Name"]: pl["Id"] for pl in jf.playlists(uid)}
        jf.invalidate_cache(uid)
        jf.all_audio(uid)
        for pl_name, files in groups.items():
            pid = existing.get(pl_name)
            if not pid:
                pid, err = jf.create_playlist(pl_name, uid)
                if not pid:
                    p(f"✗ Playlist '{pl_name}': {err}", "ERROR")
                    continue
                p(f"✓ Playlist '{pl_name}' angelegt")
                existing[pl_name] = pid
            existing_ids = {it["Id"] for it in jf.playlist_items(pid)}
            added = 0
            for fp in files:
                it = jf.item_by_path(uid, fp, retries=2)
                if it and it["Id"] not in existing_ids:
                    ok, _ = jf.add_to_playlist(pid, [it["Id"]])
                    if ok:
                        added += 1
                        existing_ids.add(it["Id"])
            if added:
                p(f"  → '{pl_name}': {added} Titel")
                total_added += added
    return total_added

def process_queue(cfg, state, progress=None):
    def p(msg, lvl="INFO", current=None, total=None):
        log(msg, lvl)
        if progress:
            try:
                progress(msg, lvl, current, total)
            except TypeError:
                try:
                    progress(msg, lvl)
                except Exception:
                    pass
    summary = {"fetched":0,"failed":0,"removed":0,"moved":0,"skipped":0,
               "conflicts":0,"playlists_added":0}
    try:
        ops = build_queue(cfg, progress=lambda m: p(m))
    except Exception as e:
        p(f"✗ Queue-Aufbau: {e}", "ERROR")
        return False, summary
    fetches = [o for o in ops if o["type"] == "fetch"]
    removals = [o for o in ops if o["type"] == "remove"]
    jf = None
    if cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
    jf_users = {u["Name"]: u for u in jf.users()} if jf else {}
    if not ops:
        p("✓ Keine Operationen — alles synchron.")
        state["last_sync"] = datetime.now().isoformat()
        state["last_summary"] = summary
        save_state(state)
        return True, summary
    p(f"Queue: {len(fetches)} Downloads, {len(removals)} Entfernungen")
    total_ops = len(fetches) + len(removals)
    cur = 0
    # ─── Phase 1: fetches ───
    for op in fetches:
        cur += 1
        p(f"[{cur}/{total_ops}] ⬇ {op['title'] or op['source_id']}",
          current=cur, total=total_ops)
        user = next((u for u in cfg["users"] if u["name"] == op["user"]), None)
        if not user:
            p(f"  ✗ Nutzer fehlt: {op['user']}", "ERROR")
            summary["failed"] += 1
            continue
        dl_hash = hashlib.md5(op["source_id"].encode()).hexdigest()[:12]
        dl_dir = Path(user["path"]) / "_incoming" / dl_hash
        ok, fp, err = download_track(op["url"], op["source_type"], str(dl_dir),
                                     progress=lambda m: p(m))
        if not ok:
            p(f"  ✗ {err}", "ERROR")
            summary["failed"] += 1
            shutil.rmtree(dl_dir, ignore_errors=True)
            continue
        title = op.get("title") or Path(fp).stem
        artist = op.get("artist") or "Unknown Artist"
        album = op.get("album") or ""
        final_dir = Path(user["path"]) / safe_name(artist)
        if album:
            final_dir = final_dir / safe_name(album)
        final_path = final_dir / Path(fp).name
        if final_path.exists():
            ex_tags = read_tags_cached(final_path)
            if ex_tags.get(TAG_SOURCE_ID) == op["source_id"]:
                p(f"  = {final_path.name} bereits vorhanden")
                summary["skipped"] += 1
                shutil.rmtree(dl_dir, ignore_errors=True)
                continue
            # CONFLICT → defer to GUI
            conflict_dir = Path(user["path"]) / "_incoming" / "conflicts" / dl_hash
            conflict_dir.mkdir(parents=True, exist_ok=True)
            conflict_file = conflict_dir / Path(fp).name
            try:
                shutil.move(fp, conflict_file)
                shutil.rmtree(dl_dir, ignore_errors=True)
            except Exception as e:
                p(f"  ✗ Konflikt-Ablage: {e}", "ERROR")
                summary["failed"] += 1
                continue
            conflict = {
                "id": dl_hash, "source_id": op["source_id"],
                "source_type": op["source_type"], "source_key": op["source_key"],
                "user": op["user"], "temp_path": str(conflict_file),
                "proposed_path": str(final_path),
                "existing_source_id": ex_tags.get(TAG_SOURCE_ID, ""),
                "title": op.get("title", ""), "artist": op.get("artist", ""),
                "album": op.get("album", ""), "playlist": op.get("playlist", ""),
                "local_only": op.get("local_only", False),
                "detected": datetime.now().isoformat(),
            }
            state.setdefault("pending_conflicts", []).append(conflict)
            p(f"  ⚠ Konflikt: {final_path.name}")
            summary["conflicts"] += 1
            continue
        try:
            final_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(fp, final_path)
            shutil.rmtree(dl_dir, ignore_errors=True)
        except Exception as e:
            p(f"  ✗ Move: {e}", "ERROR")
            summary["failed"] += 1
            continue
        tags = {
            TAG_SOURCE:op["source_type"], TAG_SOURCE_ID:op["source_id"],
            TAG_SOURCE_KEY:op["source_key"], TAG_USER:op["user"], TAG_TITLE:title,
            TAG_ADDED:datetime.now().isoformat(), TAG_SYNCED:datetime.now().isoformat(),
        }
        if op["local_only"]:
            tags[TAG_LOCAL_ONLY] = "1"
        elif op.get("playlist"):
            tags[TAG_PLAYLIST] = op["playlist"]
        if write_tags(str(final_path), tags):
            p(f"  ✓ {final_path.name}")
            summary["fetched"] += 1
        else:
            p(f"  ⚠ Tags nicht geschrieben: {final_path.name}", "WARN")
            summary["fetched"] += 1
    # ─── Phase 2a: playlist removals BEFORE file ops ───
    for op in removals:
        if jf and op.get("playlist") and op.get("playlist_action", "keep") != "keep":
            _do_playlist_removal(cfg, jf, jf_users, op, p)
    # ─── Phase 2b: file ops ───
    for op in removals:
        cur += 1
        p(f"[{cur}/{total_ops}] ✖ {op['title']}",
          current=cur, total=total_ops)
        ok, counted = _do_file_action(cfg, op, p)
        if not ok:
            summary["failed"] += 1
        elif counted:
            if op["file_action"] == "delete":
                summary["removed"] += 1
            elif op["file_action"] == "move_to_user_local_only":
                summary["moved"] += 1
            else:
                summary["removed"] += 1
    # ─── Phase 3: scan ───
    if jf:
        if jf.scan():
            wait = int(cfg.get("jellyfin_scan_wait", 10))
            p(f"Jellyfin-Scan — warte {wait}s")
            time.sleep(wait)
        else:
            p("⚠ Jellyfin-Scan fehlgeschlagen", "WARN")
            jf = None
    # ─── Phase 4: playlist adds ───
    if jf:
        try:
            added = _do_playlist_adds(cfg, jf, jf_users, p)
            summary["playlists_added"] = added
        except Exception as e:
            p(f"✗ Playlist-Update: {e}", "ERROR")
    state["last_sync"] = datetime.now().isoformat()
    state["last_summary"] = summary
    save_state(state)
    if summary["failed"] > 0:
        p(f"⚠ Sync mit {summary['failed']} Fehler(n)")
    elif summary["conflicts"] > 0:
        p(f"⚠ Sync fertig — {summary['conflicts']} Konflikt(e) warten")
    else:
        p("✓ Sync erfolgreich")
    return summary["failed"] == 0, summary

def apply_conflict_decisions(cfg, state, decisions, progress=None):
    """decisions: {conflict_id: 'replace'|'keep_both'|'skip_new'|'later'}"""
    def p(msg):
        log(msg, "INFO")
        if progress:
            progress(msg)
    conflicts = state.get("pending_conflicts", [])
    affected_users = set()
    remaining = []
    for c in conflicts:
        decision = decisions.get(c["id"])
        if decision is None or decision == "later":
            remaining.append(c)
            continue
        temp = Path(c["temp_path"])
        proposed = Path(c["proposed_path"])
        if not temp.exists():
            p(f"⚠ Temp fehlt: {temp}")
            continue
        if decision == "replace":
            try:
                if proposed.exists():
                    proposed.unlink()
                proposed.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(temp), str(proposed))
                tags = {
                    TAG_SOURCE:c["source_type"], TAG_SOURCE_ID:c["source_id"],
                    TAG_SOURCE_KEY:c["source_key"], TAG_USER:c["user"],
                    TAG_TITLE:c["title"], TAG_ADDED:c["detected"],
                    TAG_SYNCED:datetime.now().isoformat(),
                }
                if c["local_only"]:
                    tags[TAG_LOCAL_ONLY] = "1"
                elif c.get("playlist"):
                    tags[TAG_PLAYLIST] = c["playlist"]
                write_tags(str(proposed), tags)
                affected_users.add(c["user"])
                p(f"✓ Ersetzt: {proposed.name}")
            except Exception as e:
                p(f"✗ Ersetzen: {e}")
                remaining.append(c)
        elif decision == "keep_both":
            try:
                target = _unique_path(proposed)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(temp), str(target))
                tags = {
                    TAG_SOURCE:c["source_type"], TAG_SOURCE_ID:c["source_id"],
                    TAG_SOURCE_KEY:c["source_key"], TAG_USER:c["user"],
                    TAG_TITLE:c["title"], TAG_ADDED:c["detected"],
                    TAG_SYNCED:datetime.now().isoformat(),
                }
                if c["local_only"]:
                    tags[TAG_LOCAL_ONLY] = "1"
                elif c.get("playlist"):
                    tags[TAG_PLAYLIST] = c["playlist"]
                write_tags(str(target), tags)
                affected_users.add(c["user"])
                p(f"✓ Behalten: {target.name}")
            except Exception as e:
                p(f"✗ Behalten: {e}")
                remaining.append(c)
        elif decision == "skip_new":
            try:
                temp.unlink()
                p(f"✓ Übersprungen: {c['title']}")
            except Exception as e:
                p(f"✗ Überspringen: {e}")
        try:
            if temp.parent.exists():
                shutil.rmtree(temp.parent, ignore_errors=True)
        except Exception:
            pass
    state["pending_conflicts"] = remaining
    save_state(state)
    if affected_users and cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        try:
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            if jf.scan():
                time.sleep(int(cfg.get("jellyfin_scan_wait", 10)))
            jf_users = {u["Name"]: u for u in jf.users()}
            _do_playlist_adds(cfg, jf, jf_users, p)
        except Exception as e:
            p(f"✗ Jellyfin-Update: {e}")
    return True

# ═══ Cron ══════════════════════════════════════════════════════════════════
CRON_MARKER = "# VAULTUNE_CRON"

def cron_write(schedule, enabled):
    try:
        ok, out, _ = run_cmd(["crontab","-l"], timeout=15)
        lines = out.splitlines() if ok else []
    except Exception:
        lines = []
    lines = [l for l in lines if CRON_MARKER not in l]
    if enabled:
        script = str(Path(sys.argv[0]).resolve())
        python = sys.executable
        lines.append(f"{schedule} {python} {script} --cron {CRON_MARKER}")
    try:
        r = subprocess.run(["crontab","-"], input="\n".join(lines)+"\n",
                           text=True, capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception as e:
        log(f"Cron: {e}", "ERROR")
        return False

# ═══ Deps ══════════════════════════════════════════════════════════════════
def check_dep(name):
    if name == "tkinter":
        return HAS_TK
    if name == "mutagen":
        try:
            import mutagen; return True
        except ImportError:
            return False
    return which(name)

def install_dep(name, callback=None):
    dep = next((d for d in DEPS_REQUIRED + DEPS_OPTIONAL if d[0] == name), None)
    if not dep:
        return False, "unbekannt"
    _, pkg, kind = dep
    if callback:
        callback(f"Installiere {pkg} ({kind})...")
    if kind == "apt":
        try:
            r = subprocess.run(["pkexec","apt-get","install","-y",pkg],
                               capture_output=True, text=True, timeout=600)
            return (True,"OK") if r.returncode == 0 else (False,(r.stderr or r.stdout).strip()[:200])
        except FileNotFoundError:
            return False, f"pkexec fehlt — manuell: sudo apt install {pkg}"
        except subprocess.TimeoutExpired:
            return False, "Timeout"
        except Exception as e:
            return False, str(e)
    else:
        for extra in [["--user","--break-system-packages"],["--user"],[]]:
            try:
                r = subprocess.run([sys.executable,"-m","pip","install"]+extra+[pkg],
                                   capture_output=True, text=True, timeout=600)
                if r.returncode == 0:
                    return True, "OK"
            except Exception:
                continue
        return False, "pip install fehlgeschlagen"

# ═══ GUI Helpers ═══════════════════════════════════════════════════════════
def center(win, w, h):
    win.update_idletasks()
    x = max(0, (win.winfo_screenwidth()-w)//2)
    y = max(0, (win.winfo_screenheight()-h)//2)
    win.geometry(f"{w}x{h}+{x}+{y}")

def safe_destroy(w):
    try:
        w.destroy()
    except Exception:
        pass

# ═══ Setup Wizard ══════════════════════════════════════════════════════════
class SetupWizard(tk.Toplevel):
    STEPS = ["Abhängigkeiten","Jellyfin","Pfade","Defaults","Cron"]

    def __init__(self, master, cfg, on_done, first_run=False):
        super().__init__(master)
        self.cfg = json.loads(json.dumps(cfg))
        self.on_done = on_done
        self.step = 0
        self.first_run = first_run
        self.jf_tested = bool(cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"))
        self.title(f"{APP} Setup")
        self.configure(bg=BG_MAIN)
        center(self, 720, 620)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._build()

    def _close(self):
        if self.first_run:
            try: self.master.destroy()
            except Exception: pass
            return
        self.destroy()
        self.on_done(None)

    def _finish(self):
        self.cfg["setup_complete"] = True
        save_cfg(self.cfg)
        cron_write(self.cfg["cron_schedule"], self.cfg["cron_enabled"])
        self.destroy()
        self.on_done(self.cfg)

    def _build(self):
        for w in self.winfo_children():
            safe_destroy(w)
        hdr = tk.Frame(self, bg=BG_SIDE, height=70)
        hdr.pack(fill="x"); hdr.pack_propagate(False)
        tk.Label(hdr, text=f"{APP} Setup", fg=TEXT_LIGHT, bg=BG_SIDE,
                 font=("Helvetica",16,"bold")).pack(side="left", padx=24, pady=18)
        tk.Label(hdr, text=f"Schritt {self.step+1}/{len(self.STEPS)}: {self.STEPS[self.step]}",
                 fg="#94A3B8", bg=BG_SIDE, font=("Helvetica",10)).pack(side="right", padx=24)
        self.body = tk.Frame(self, bg=BG_MAIN)
        self.body.pack(fill="both", expand=True, padx=32, pady=24)
        getattr(self, f"_step_{self.step}")()
        ft = tk.Frame(self, bg=BG_MAIN)
        ft.pack(fill="x", padx=32, pady=16)
        if self.step > 0:
            tk.Button(ft, text="← Zurück", command=self._prev,
                      bg=BG_ENTRY, fg=TEXT, relief="flat", padx=16, pady=8).pack(side="left")
        self.next_btn = tk.Button(
            ft, text=("Fertig" if self.step == len(self.STEPS)-1 else "Weiter →"),
            command=self._next, bg=ACCENT, fg="white", relief="flat",
            padx=20, pady=8, font=("Helvetica",10,"bold"))
        self.next_btn.pack(side="right")
        self._validate()

    def _validate(self):
        ok = True
        if self.step == 0:
            ok = all(check_dep(n) for n,_,_ in DEPS_REQUIRED) and HAS_TK
        elif self.step == 1:
            ok = bool(self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"))
        elif self.step == 2:
            ok = bool(self.cfg.get("music_root"))
        self.next_btn.config(state=("normal" if ok else "disabled"))

    def _prev(self):
        self._persist_step()
        if self.step > 0:
            self.step -= 1; self._build()

    def _next(self):
        self._persist_step()
        if self.step == len(self.STEPS) - 1:
            self._finish(); return
        self.step += 1; self._build()

    def _persist_step(self):
        try:
            if self.step == 1:
                self.cfg["jellyfin_url"] = self.url_e.get().strip()
                self.cfg["jellyfin_api_key"] = self.key_e.get().strip()
            elif self.step == 2:
                self.cfg["music_root"] = self.mr_e.get().strip() or self.cfg["music_root"]
                self.cfg["vaultune_path"] = (self.vp_e.get().strip()
                    or str(Path(self.cfg["music_root"]) / "_vaultune"))
            elif self.step == 3:
                self.cfg["local_only_mode"] = self.lo_v.get()
                self.cfg["removal_file_action"] = self.rf_v.get()
                self.cfg["removal_playlist_action"] = self.rp_v.get()
                self.cfg["admin_mode"] = self.admin_v.get()
            elif self.step == 4:
                self.cfg["cron_enabled"] = self.cron_v.get()
                self.cfg["cron_schedule"] = self.sched_v.get()
        except Exception as e:
            log(f"persist: {e}", "WARN")

    def _step_0(self):
        tk.Label(self.body, text="Abhängigkeiten", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica",14,"bold")).pack(anchor="w")
        tk.Label(self.body, text="Fehlende Tools werden installiert (pkexec/pip).",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
        self.dep_frame = tk.Frame(self.body, bg=BG_CARD)
        self.dep_frame.pack(fill="x")
        self.dep_rows = {}
        for name, pkg, kind in DEPS_REQUIRED:
            self._dep_row(name, pkg, kind, self.dep_frame)
        tk.Label(self.body, text="Optional (Spotify / Apple Music):",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9)).pack(anchor="w", pady=(12,4))
        self.opt_frame = tk.Frame(self.body, bg=BG_CARD)
        self.opt_frame.pack(fill="x")
        for name, pkg, kind in DEPS_OPTIONAL:
            self._dep_row(name, pkg, kind, self.opt_frame)
        tk.Label(self.body, text=f"tkinter: {'✓' if HAS_TK else '✗ fehlt'}",
                 bg=BG_MAIN, fg=SUCCESS if HAS_TK else ERROR).pack(anchor="w", pady=(12,4))
        self.log_box = tk.Text(self.body, height=6, bg="#0F172A", fg="#94A3B8",
                                relief="flat", font=("Monospace",9))
        self.log_box.pack(fill="x", pady=8)
        tk.Button(self.body, text="Installieren / Prüfen", command=self._run_deps,
                  bg=ACCENT, fg="white", relief="flat", padx=16, pady=6).pack(anchor="w")

    def _dep_row(self, name, pkg, kind, parent):
        row = tk.Frame(parent, bg=BG_CARD)
        row.pack(fill="x", padx=12, pady=5)
        tk.Label(row, text=name, width=12, anchor="w", bg=BG_CARD, fg=TEXT).pack(side="left")
        tk.Label(row, text=f"({kind}: {pkg})", anchor="w", bg=BG_CARD,
                 fg=TEXT_MUTED, font=("Helvetica",9)).pack(side="left")
        lbl = tk.Label(row, text="…", bg=BG_CARD, fg=TEXT_MUTED)
        lbl.pack(side="right")
        self.dep_rows[name] = lbl
        if check_dep(name):
            lbl.config(text="✓ vorhanden", fg=SUCCESS)

    def _run_deps(self):
        def ui(fn):
            try: self.after(0, fn)
            except tk.TclError: pass
        def cb(msg):
            def do():
                try:
                    self.log_box.insert("end", msg+"\n"); self.log_box.see("end")
                except tk.TclError: pass
            ui(do)
        def work():
            for name, pkg, kind in DEPS_REQUIRED + DEPS_OPTIONAL:
                lbl = self.dep_rows[name]
                ui(lambda l=lbl: l.config(text="prüfe…", fg=TEXT_MUTED))
                if check_dep(name):
                    ui(lambda l=lbl: l.config(text="✓ vorhanden", fg=SUCCESS))
                    continue
                ui(lambda l=lbl: l.config(text="installiere…", fg=WARN))
                ok, msg = install_dep(name, callback=cb)
                if ok:
                    ui(lambda l=lbl: l.config(text="✓ installiert", fg=SUCCESS))
                else:
                    ui(lambda l=lbl,m=msg: l.config(text=f"✗ {m[:30]}", fg=ERROR))
                    cb(f"{name}: {msg}")
            ui(self._validate)
        threading.Thread(target=work, daemon=True).start()

    def _step_1(self):
        tk.Label(self.body, text="Jellyfin-Verbindung", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica",14,"bold")).pack(anchor="w")
        tk.Label(self.body, text="Server-URL und API-Key (Dashboard → API-Keys).",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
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
        url = self.url_e.get().strip()
        key = self.key_e.get().strip()
        if not url or not key:
            self.status.config(text="✗ URL und Key erforderlich", fg=ERROR); return
        self.status.config(text="Teste…", fg=TEXT_MUTED)
        self.update_idletasks()
        jf = Jellyfin(url, key)
        ok, d = jf.test()
        if ok:
            self.cfg["jellyfin_url"] = url; self.cfg["jellyfin_api_key"] = key
            self.jf_tested = True
            self.status.config(
                text=f"✓ {d.get('ServerName','?')} {d.get('Version','')}",
                fg=SUCCESS)
        else:
            self.jf_tested = False
            self.status.config(text=f"✗ {d}", fg=ERROR)
        self._validate()

    def _step_2(self):
        tk.Label(self.body, text="Pfade", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica",14,"bold")).pack(anchor="w")
        tk.Label(self.body,
                 text="Musik-Root: nur Audio. Vaultune-Pfad: Ablage für Ausgelagertes.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
        tk.Label(self.body, text="Musik-Root", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        r = tk.Frame(self.body, bg=BG_MAIN); r.pack(fill="x", pady=(2,10))
        self.mr_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat",
                             font=("Helvetica",10))
        self.mr_e.insert(0, self.cfg["music_root"])
        self.mr_e.pack(side="left", fill="x", expand=True)
        tk.Button(r, text="Wählen", command=lambda: self._pick(self.mr_e),
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)
        tk.Label(self.body, text="Vaultune-Pfad (Admin-Ablage)",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        r2 = tk.Frame(self.body, bg=BG_MAIN); r2.pack(fill="x", pady=(2,10))
        self.vp_e = tk.Entry(r2, bg=BG_CARD, fg=TEXT, relief="flat",
                             font=("Helvetica",10))
        self.vp_e.insert(0, self.cfg["vaultune_path"])
        self.vp_e.pack(side="left", fill="x", expand=True)
        tk.Button(r2, text="Wählen", command=lambda: self._pick(self.vp_e),
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)

    def _pick(self, entry):
        d = filedialog.askdirectory(initialdir=entry.get() or str(Path.home()))
        if d:
            entry.delete(0,"end"); entry.insert(0,d)

    def _step_3(self):
        tk.Label(self.body, text="Globale Defaults", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica",14,"bold")).pack(anchor="w")
        tk.Label(self.body, text="Pro Nutzer / Quelle überschreibbar.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
        tk.Label(self.body, text="Local-Only-Modus",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.lo_v = tk.StringVar(value=self.cfg["local_only_mode"])
        ttk.Combobox(self.body, textvariable=self.lo_v,
                     values=["per_user","global"], state="readonly").pack(fill="x", pady=(2,10))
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
        tk.Label(self.body, text="Admin-Ziel für Ausgelagertes",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(10,0))
        self.admin_v = tk.StringVar(value=self.cfg["admin_mode"])
        ttk.Combobox(self.body, textvariable=self.admin_v,
                     values=["vaultune_path","user"],
                     state="readonly").pack(fill="x")

    def _step_4(self):
        tk.Label(self.body, text="Cron", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica",14,"bold")).pack(anchor="w")
        tk.Label(self.body, text="Automatischer Sync — identisch mit Button.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0,12))
        self.cron_v = tk.BooleanVar(value=self.cfg["cron_enabled"])
        tk.Checkbutton(self.body, text="Automatischen Sync aktivieren",
                       variable=self.cron_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w")
        tk.Label(self.body, text="Intervall",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(10,0))
        self.sched_v = tk.StringVar(value=self.cfg["cron_schedule"])
        ttk.Combobox(self.body, textvariable=self.sched_v,
                     values=["0 * * * *","0 4 * * *","0 4 * * 0"],
                     state="readonly").pack(fill="x", pady=(2,6))
        tk.Label(self.body, text="Stündlich / Täglich 04:00 / Wöchentlich",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9)).pack(anchor="w")

# ═══ User Dialog ═══════════════════════════════════════════════════════════
class UserDialog(tk.Toplevel):
    def __init__(self, master, cfg, jf_users, on_done):
        super().__init__(master)
        self.cfg = cfg; self.jf_users = jf_users; self.on_done = on_done
        self._scan_gen = 0
        self.title("Nutzer hinzufügen")
        self.configure(bg=BG_MAIN)
        center(self, 660, 800)
        self.grab_set()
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
                          values=[u["Name"] for u in self.jf_users],
                          state="readonly")
        cb.pack(fill="x")
        cb.bind("<<ComboboxSelected>>", self._on_user)
        self.playlists_frame = tk.Frame(wrap, bg=BG_MAIN)
        self.playlists_frame.pack(fill="x", pady=(6,0))
        tk.Label(wrap, text="Lokaler Pfad",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12,0))
        r = tk.Frame(wrap, bg=BG_MAIN); r.pack(fill="x")
        self.path_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat",
                               font=("Helvetica",10))
        self.path_e.pack(side="left", fill="x", expand=True)
        tk.Button(r, text="Wählen", command=self._pick,
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)
        self.detect_frame = tk.Frame(wrap, bg=BG_MAIN)
        self.detect_frame.pack(fill="x", pady=10)
        self.lo_v = tk.BooleanVar(value=True)
        tk.Checkbutton(wrap, text="Local-Only-Playlist für diesen Nutzer",
                       variable=self.lo_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w", pady=(6,0))
        tk.Label(wrap, text="Verhalten bei Entfernung (Default)",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12,0))
        self.rf = tk.StringVar(value=self.cfg["removal_file_action"])
        ttk.Combobox(wrap, textvariable=self.rf,
                     values=REMOVAL_FILE_ACTIONS,
                     state="readonly").pack(fill="x", pady=(4,6))
        self.rp = tk.StringVar(value=self.cfg["removal_playlist_action"])
        ttk.Combobox(wrap, textvariable=self.rp,
                     values=REMOVAL_PLAYLIST_ACTIONS,
                     state="readonly").pack(fill="x")
        self.save_btn = tk.Button(wrap, text="Nutzer anlegen", command=self._save,
                  bg=ACCENT, fg="white", relief="flat", padx=18, pady=8,
                  font=("Helvetica",10,"bold"))
        self.save_btn.pack(anchor="e", pady=16)

    def _on_user(self, e=None):
        name = self.jf_v.get()
        base = Path(self.cfg["music_root"]) / name
        self.path_e.delete(0,"end"); self.path_e.insert(0, str(base))
        self._detect()
        jfu = next((u for u in self.jf_users if u["Name"] == name), None)
        if jfu:
            self._check_playlists(jfu["Id"])

    def _check_playlists(self, user_id):
        def work():
            try:
                jf = Jellyfin(self.cfg["jellyfin_url"], self.cfg["jellyfin_api_key"])
                pls = jf.playlists(user_id)
            except Exception:
                pls = []
            try:
                self.after(0, lambda: self._render_playlists(pls))
            except tk.TclError:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _render_playlists(self, pls):
        for w in self.playlists_frame.winfo_children():
            safe_destroy(w)
        if not pls:
            return
        count = len(pls)
        names = [p["Name"] for p in pls[:5]]
        more = f" … und {count-5} weitere" if count > 5 else ""
        tk.Label(self.playlists_frame,
                 text=f"ℹ {count} bestehende Jellyfin-Playlist(en): "
                      f"{', '.join(names)}{more}",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9),
                 wraplength=560, justify="left").pack(anchor="w")
        tk.Label(self.playlists_frame,
                 text="→ Werden beim Sync append-only erweitert (nicht gelöscht)",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica",9)).pack(anchor="w")

    def _pick(self):
        d = filedialog.askdirectory(initialdir=self.path_e.get() or str(Path.home()))
        if d:
            self.path_e.delete(0,"end"); self.path_e.insert(0,d); self._detect()

    def _detect(self):
        for w in self.detect_frame.winfo_children():
            safe_destroy(w)
        p = self.path_e.get().strip()
        if not p or not Path(p).exists():
            return
        self._scan_gen += 1
        gen = self._scan_gen
        tk.Label(self.detect_frame, text="Scanne Ordner…", bg=BG_MAIN,
                 fg=TEXT_MUTED).pack(anchor="w")
        def work():
            try: result = scan_folder(p)
            except Exception: result = None
            try:
                self.after(0, lambda: self._render_detect(result, gen))
            except tk.TclError:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _render_detect(self, result, gen):
        if gen != self._scan_gen:
            return
        try:
            if not self.detect_frame.winfo_exists():
                return
        except Exception:
            return
        for w in self.detect_frame.winfo_children():
            safe_destroy(w)
        if result is None:
            tk.Label(self.detect_frame, text="✗ Scan fehlgeschlagen",
                     bg=BG_MAIN, fg=ERROR).pack(anchor="w")
            return
        total, tagged, untagged = result
        if total == 0:
            return
        tk.Label(self.detect_frame,
                 text=f"⚠ {total} Datei(en): {tagged} getaggt, "
                      f"{len(untagged)} ohne Tags",
                 bg=BG_MAIN, fg=WARN, font=("Helvetica",10,"bold")).pack(anchor="w")
        self.handle_v = tk.StringVar(value="keep")
        for val, lbl in [("keep","Behalten & diesem Nutzer zuordnen"),
                         ("ignore","Ignorieren"),
                         ("localonly","Zu Local-Only verschieben")]:
            tk.Radiobutton(self.detect_frame, text=lbl, value=val,
                           variable=self.handle_v, bg=BG_MAIN,
                           fg=TEXT).pack(anchor="w")

    def _save(self):
        name = self.jf_v.get().strip()
        path = self.path_e.get().strip()
        if not name or not path:
            messagebox.showwarning("Fehler",
                "Jellyfin-Benutzer und Pfad erforderlich."); return
        if any(u["name"] == name for u in self.cfg["users"]):
            messagebox.showwarning("Fehler",
                f"Nutzer '{name}' existiert."); return
        jfu = next((u for u in self.jf_users if u["Name"] == name), None)
        is_jf_admin = bool(jfu and jfu.get("Policy", {}).get("IsAdministrator"))
        if is_jf_admin and self.cfg.get("admin_mode") == "user" \
                and self.cfg.get("admin_user") == name:
            if not messagebox.askyesno("Admin-Konflikt",
                    f"'{name}' ist Jellyfin-Admin und aktuell Vaultune-Admin.\n"
                    f"Trotzdem fortfahren?"):
                return
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            messagebox.showerror("Fehler", f"Ordner: {e}"); return
        handling = getattr(self, "handle_v", None)
        handling = handling.get() if handling else "keep"
        user = {
            "name": name, "jellyfin_user": name, "path": path,
            "local_only": self.lo_v.get(),
            "local_only_playlist_name": "Local Only",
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
                    if _has_internal(f):
                        continue
