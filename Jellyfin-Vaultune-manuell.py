#!/usr/bin/env python3
"""
Vaultune v25.0 — Jellyfin Music Sync (Final)
Single file. GUI only. Music folder = audio only. Playlists = Jellyfin only.
Tags = VAULTUNE_* custom metadata (Jellyfin ignores).
"""

# ─── Imports ───────────────────────────────────────────────────────────────
import os, sys, json, re, time, shutil, hashlib, threading, subprocess, uuid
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

# ─── Constants ─────────────────────────────────────────────────────────────
APP, VERSION = "Vaultune", "25.0"
CFG_DIR   = Path.home() / ".config" / "vaultune"
CFG_FILE  = CFG_DIR / "config.json"
STATE_FILE = CFG_DIR / "state.json"
LOG_FILE  = CFG_DIR / "vaultune.log"

BG_MAIN, BG_SIDE, BG_CARD   = "#F8FAFC", "#0F172A", "#FFFFFF"
BG_ENTRY, ACCENT, ACCENT_H  = "#F1F5F9", "#0D9488", "#0F766E"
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

SERVICES = {
    "ytmusic":    {"label": "YouTube Music", "tool": "yt-dlp"},
    "soundcloud": {"label": "SoundCloud",    "tool": "yt-dlp"},
    "spotify":    {"label": "Spotify",       "tool": "spotdl"},
    "applemusic": {"label": "Apple Music",   "tool": "gamdl"},
}
ITEM_TYPES = {
    "single":   "Einzelsong",
    "playlist": "Playlist",
    "profile":  "Profil / Kanal",
    "library":  "Mediathek (Token)",
}
REMOVAL_FILE_ACTIONS   = ["delete","tag_local_only","move_to_user_local_only"]
REMOVAL_PLAYLIST_ACTIONS = ["move_to_local_only","delete","keep"]
USE_GLOBAL = "__use_global__"

DEFAULT_CFG = {
    "jellyfin_url": "", "jellyfin_api_key": "",
    "music_root": str(Path.home() / "Music" / "Vaultune"),
    "vaultune_path": "",
    "local_only_mode": "per_user",
    "removal_file_action": "tag_local_only",
    "removal_playlist_action": "move_to_local_only",
    "cron_enabled": True, "cron_schedule": "0 4 * * *",
    "admin_mode": "vaultune_path", "admin_user": None,
    "users": [], "setup_complete": False,
    "jellyfin_scan_wait": 10,
}

DEPS_REQUIRED = [
    ("ffmpeg",  "ffmpeg",  "apt"),
    ("ffprobe", "ffmpeg",  "apt"),
    ("yt-dlp",  "yt-dlp",  "pip"),
    ("mutagen", "mutagen", "pip"),
]
DEPS_OPTIONAL = [
    ("spotdl", "spotdl", "pip"),
    ("gamdl",  "gamdl",  "pip"),
]

# ─── Utils ─────────────────────────────────────────────────────────────────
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
                data = json.load(f)
            cfg.update(data)
        except Exception as e:
            log(f"Config lesen: {e}", "ERROR")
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
                return json.load(f)
        except Exception:
            pass
    return {"last_sync": None, "last_summary": None}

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

# ─── Tag System (thread-safe cache) ────────────────────────────────────────
_tag_cache = {}
_tag_cache_lock = threading.Lock()

def read_tags(path):
    try:
        from mutagen import File as MF
        f = MF(str(path))
        if f is None or f.tags is None:
            return {}
        out = {}
        # ID3 (MP3) — TXXX frames
        try:
            for fr in f.tags.getall("TXXX"):
                desc = getattr(fr, "desc", "")
                if desc.startswith(TAG_PREFIX):
                    out[desc] = str(fr.text[0]) if fr.text else ""
            if out:
                return out
        except AttributeError:
            pass
        # MP4 (M4A)
        try:
            for k, v in f.tags.items():
                if k.startswith("----:com.apple.iTunes:VAULTUNE_"):
                    name = k.split(":")[-1]
                    if isinstance(v, list) and v:
                        val = v[0]
                        if isinstance(val, bytes):
                            out[name] = val.decode("utf-8", "ignore")
                        else:
                            out[name] = str(val)
                    else:
                        out[name] = str(v)
            if out:
                return out
        except Exception:
            pass
        # Vorbis (FLAC/OGG/OPUS)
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
        # ID3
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
        # MP4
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
        # Vorbis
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
        if f.suffix.lower() not in AUDIO_EXTS:
            continue
        total += 1
        tags = read_tags_cached(f)
        if tags.get(TAG_SOURCE_ID):
            tagged += 1
        else:
            untagged.append(str(f))
    return total, tagged, untagged

# ─── Jellyfin Client ───────────────────────────────────────────────────────
class Jellyfin:
    def __init__(self, url, key):
        self.url = (url or "").rstrip("/")
        self.key = key or ""
        self._audio_cache = {}  # user_id -> list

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
            msgs = {401: "API-Key ungültig", 403: "Zugriff verweigert",
                    404: "Nicht gefunden"}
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
                          params={"Recursive": "true", "IncludeItemTypes": "Playlist"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []

    def playlist_items(self, playlist_id):
        ok, d = self._req("GET", f"/Playlists/{playlist_id}/Items",
                          params={"Fields": "Path"})
        return d.get("Items", []) if ok and isinstance(d, dict) else []

    def create_playlist(self, name, user_id):
        ok, d = self._req("POST", "/Playlists",
                          data={"Name": name, "UserId": user_id, "IsPublic": False})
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
                          params={"Recursive": "true", "IncludeItemTypes": "Audio",
                                  "Fields": "Path"})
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

# ─── Source Handlers ───────────────────────────────────────────────────────
def _parse_ytdlp_json_lines(out):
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
        if not item_url and d.get("id"):
            if "youtube" in extractor:
                item_url = f"https://www.youtube.com/watch?v={d['id']}"
        if not item_url:
            continue
        items.append({
            "id": d.get("id") or item_url,
            "url": item_url,
            "title": d.get("title", ""),
            "artist": d.get("artist") or d.get("uploader") or d.get("channel", ""),
            "album": d.get("album", ""),
        })
    return items

def fetch_items(url, src_type, item_type, token=None):
    """Return (ok, items, err). Never raises."""
    url = (url or "").strip()
    if not url:
        return False, [], "URL leer"
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"):
            return False, [], "yt-dlp nicht installiert"
        cmd = ["yt-dlp", "--no-warnings", "--skip-download", "--print-json"]
        if item_type == "single":
            cmd += ["--no-playlist"]
        else:
            cmd += ["--flat-playlist"]
        cmd.append(url)
        ok, out, err = run_cmd(cmd, timeout=180)
        if not ok:
            return False, [], err.strip()[:200] or "yt-dlp Fehler"
        items = _parse_ytdlp_json_lines(out)
        if not items:
            return False, [], "Keine Einträge gefunden"
        return True, items, None
    if src_type == "spotify":
        if not which("spotdl"):
            return False, [], "spotdl nicht installiert"
        ok, out, err = run_cmd(
            ["spotdl", "--dry-run", "--print", "url", url], timeout=180)
        if not ok:
            return False, [], err.strip()[:200] or "spotdl Fehler"
        items = []
        for line in out.strip().split("\n"):
            line = line.strip()
            if not line.startswith("http"):
                continue
            m = re.search(r"/track/([A-Za-z0-9]+)", line)
            tid = m.group(1) if m else line
            items.append({"id": tid, "url": line, "title": "", "artist": "", "album": ""})
        if not items:
            return False, [], "Keine Tracks gefunden"
        return True, items, None
    if src_type == "applemusic":
        if not which("gamdl"):
            return False, [], "gamdl nicht installiert"
        if item_type != "single":
            return False, [], "Apple Music: nur Einzelsong unterstützt"
        return True, [{"id": url.split("/")[-1].split("?")[0],
                       "url": url, "title": "", "artist": "", "album": ""}], None
    return False, [], f"Unbekannter Dienst: {src_type}"

def download_track(url, src_type, per_track_dir, progress=None):
    """Download single track into isolated folder. Return (ok, filepath, err)."""
    d = Path(per_track_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return False, None, f"Ordner nicht anlegbar: {e}"
    if src_type in ("ytmusic", "soundcloud"):
        if not which("yt-dlp"):
            return False, None, "yt-dlp nicht installiert"
        ok, out, err = run_cmd(
            ["yt-dlp", "-x", "--audio-format", "mp3", "--audio-quality", "0",
             "--no-playlist", "--no-warnings",
             "-o", str(d / "%(title)s.%(ext)s"), url],
            timeout=600)
        if not ok:
            return False, None, err.strip()[:200] or "Download fehlgeschlagen"
    elif src_type == "spotify":
        if not which("spotdl"):
            return False, None, "spotdl nicht installiert"
        ok, out, err = run_cmd(
            ["spotdl", "download", url,
             "--output", str(d / "{artist} - {title}.{ext}"),
             "--format", "mp3"],
            timeout=600)
        if not ok:
            return False, None, err.strip()[:200] or "spotdl Fehler"
    elif src_type == "applemusic":
        if not which("gamdl"):
            return False, None, "gamdl nicht installiert"
        ok, out, err = run_cmd(
            ["gamdl", url, "-o", str(d / "{artist}/{album}/{title}.{ext}")],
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
            progress(f"  ⚠ {len(files)} Dateien – nehme neueste")
    return True, str(files[0]), None

# ─── Queue Engine ──────────────────────────────────────────────────────────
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
        # collect existing tagged files
        existing = {}
        for f in folder.rglob("*"):
            if f.suffix.lower() not in AUDIO_EXTS:
                continue
            tags = read_tags_cached(f)
            sid = tags.get(TAG_SOURCE_ID)
            if sid:
                existing[sid] = {"path": str(f), "tags": tags}
        # fetch all sources
        current_ids = set()
        skipped_keys = set()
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
                    ops.append({
                        "type": "fetch", "user": uname,
                        "source_type": src["type"], "source_id": sid,
                        "source_key": skey, "url": it["url"],
                        "title": it.get("title", ""), "artist": it.get("artist", ""),
                        "album": it.get("album", ""),
                        "playlist": src.get("playlist_name") or "",
                        "expose_playlist": src.get("expose_playlist", True),
                        "local_only": src["item_type"] == "single" or not src.get("expose_playlist", True),
                    })
        # removals
        for sid, meta in existing.items():
            if sid in current_ids:
                continue
            tags = meta["tags"]
            if tags.get(TAG_USER) != uname:
                continue
            skey = tags.get(TAG_SOURCE_KEY, "")
            if skey in skipped_keys:
                continue  # source unreachable → don't touch
            src = next((s for s in user["sources"]
                        if source_key(s["url"], s["type"]) == skey), None)
            file_action = _resolve_removal(cfg, user, src, "removal_file_action")
            playlist_action = _resolve_removal(cfg, user, src, "removal_playlist_action")
            ops.append({
                "type": "remove", "user": uname,
                "path": meta["path"], "source_id": sid,
                "title": tags.get(TAG_TITLE) or Path(meta["path"]).stem,
                "playlist": tags.get(TAG_PLAYLIST, ""),
                "local_only": tags.get(TAG_LOCAL_ONLY) == "1",
                "file_action": file_action,
                "playlist_action": playlist_action,
            })
    return ops

def admin_target_path(cfg):
    if cfg.get("admin_mode") == "user" and cfg.get("admin_user"):
        u = next((u for u in cfg["users"] if u["name"] == cfg["admin_user"]), None)
        if u:
            return Path(u["path"]) / "_local_only"
    return Path(cfg["vaultune_path"])

def _unique_path(target):
    if not target.exists():
        return target
    base, ext = target.stem, target.suffix
    for n in range(2, 1000):
        alt = target.with_name(f"{base} ({n}){ext}")
        if not alt.exists():
            return alt
    return target.with_name(f"{base} ({uuid.uuid4().hex[:6]}){ext}")

def process_queue(cfg, state, progress=None):
    def p(msg, lvl="INFO"):
        log(msg, lvl)
        if progress:
            progress(msg, lvl)
    summary = {"fetched": 0, "failed": 0, "removed": 0, "moved": 0,
               "skipped": 0, "playlists_added": 0}
    try:
        ops = build_queue(cfg, progress=lambda m: p(m))
    except Exception as e:
        p(f"✗ Queue-Aufbau fehlgeschlagen: {e}", "ERROR")
        return False, summary
    fetches = [o for o in ops if o["type"] == "fetch"]
    removals = [o for o in ops if o["type"] == "remove"]
    if not ops:
        p("✓ Keine Operationen — alles synchron.")
        state["last_sync"] = datetime.now().isoformat()
        save_state(state)
        return True, summary
    p(f"Queue: {len(fetches)} Downloads, {len(removals)} Entfernungen")
    # Phase 1: fetches
    for i, op in enumerate(fetches):
        p(f"[{i+1}/{len(fetches)}] ⬇ {op['title'] or op['source_id']}")
        user = next((u for u in cfg["users"] if u["name"] == op["user"]), None)
        if not user:
            p(f"  ✗ Nutzer fehlt: {op['user']}", "ERROR")
            summary["failed"] += 1
            continue
        # isolated download dir
        dl_hash = hashlib.md5(op["source_id"].encode()).hexdigest()[:12]
        dl_dir = Path(user["path"]) / "_incoming" / dl_hash
        ok, fp, err = download_track(op["url"], op["source_type"], str(dl_dir),
                                     progress=lambda m: p(m))
        if not ok:
            p(f"  ✗ {err}", "ERROR")
            summary["failed"] += 1
            try:
                shutil.rmtree(dl_dir, ignore_errors=True)
            except Exception:
                pass
            continue
        # determine final location
        title = op.get("title") or Path(fp).stem
        artist = op.get("artist") or "Unknown Artist"
        album = op.get("album") or ""
        final_dir = Path(user["path"]) / safe_name(artist)
        if album:
            final_dir = final_dir / safe_name(album)
        final_path = final_dir / Path(fp).name
        try:
            final_dir.mkdir(parents=True, exist_ok=True)
            if final_path.exists():
                existing_tags = read_tags_cached(final_path)
                if existing_tags.get(TAG_SOURCE_ID) == op["source_id"]:
                    p(f"  = Bereits vorhanden: {final_path.name}")
                    summary["skipped"] += 1
                    shutil.rmtree(dl_dir, ignore_errors=True)
                    continue
                final_path = _unique_path(final_path)
                p(f"  ⚠ Namenskollision → {final_path.name}")
            shutil.move(fp, final_path)
            shutil.rmtree(dl_dir, ignore_errors=True)
        except Exception as e:
            p(f"  ✗ Move-Fehler: {e}", "ERROR")
            summary["failed"] += 1
            continue
        # write tags
        tags = {
            TAG_SOURCE: op["source_type"],
            TAG_SOURCE_ID: op["source_id"],
            TAG_SOURCE_KEY: op["source_key"],
            TAG_USER: op["user"],
            TAG_TITLE: title,
            TAG_ADDED: datetime.now().isoformat(),
            TAG_SYNCED: datetime.now().isoformat(),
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
    # Phase 2: removals
    for i, op in enumerate(removals):
        p(f"[{i+1}/{len(removals)}] ✖ {op['title']}")
        path = Path(op["path"])
        if not path.exists():
            p("  ⚠ Datei fehlt bereits")
            continue
        fa = op["file_action"]
        if fa == "delete":
            try:
                path.unlink()
                p("  ✓ Datei gelöscht")
                summary["removed"] += 1
            except Exception as e:
                p(f"  ✗ Löschen: {e}", "ERROR")
                summary["failed"] += 1
        elif fa == "tag_local_only":
            tags = read_tags_cached(path)
            tags[TAG_LOCAL_ONLY] = "1"
            tags.pop(TAG_PLAYLIST, None)
            tags[TAG_SYNCED] = datetime.now().isoformat()
            if write_tags(str(path), tags):
                p("  ✓ Als Local-Only markiert")
                summary["removed"] += 1
            else:
                p("  ✗ Tag schreiben fehlgeschlagen", "ERROR")
                summary["failed"] += 1
        elif fa == "move_to_user_local_only":
            try:
                dest_dir = admin_target_path(cfg)
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = _unique_path(dest_dir / path.name)
                shutil.move(str(path), str(dest))
                tags = read_tags_cached(dest)
                tags[TAG_LOCAL_ONLY] = "1"
                tags.pop(TAG_PLAYLIST, None)
                if cfg.get("admin_mode") == "user" and cfg.get("admin_user"):
                    tags[TAG_USER] = cfg["admin_user"]
                else:
                    tags[TAG_USER] = ""
                tags[TAG_SYNCED] = datetime.now().isoformat()
                write_tags(str(dest), tags)
                p(f"  ✓ Verschoben nach {dest_dir}")
                summary["moved"] += 1
            except Exception as e:
                p(f"  ✗ Verschieben: {e}", "ERROR")
                summary["failed"] += 1
    # Phase 3: Jellyfin scan
    jf = None
    if cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
        if jf.scan():
            wait = int(cfg.get("jellyfin_scan_wait", 10))
            p(f"Jellyfin-Scan ausgelöst — warte {wait}s")
            time.sleep(wait)
        else:
            p("⚠ Jellyfin-Scan fehlgeschlagen", "WARN")
            jf = None
    # Phase 4: playlist updates
    if jf:
        try:
            added = update_jellyfin_playlists(cfg, jf, removals, p)
            summary["playlists_added"] = added
        except Exception as e:
            p(f"✗ Playlist-Update: {e}", "ERROR")
    state["last_sync"] = datetime.now().isoformat()
    state["last_summary"] = summary
    save_state(state)
    if summary["failed"] > 0:
        p(f"⚠ Sync abgeschlossen mit {summary['failed']} Fehler(n)")
    else:
        p("✓ Sync erfolgreich abgeschlossen")
    return summary["failed"] == 0, summary

def update_jellyfin_playlists(cfg, jf, removals, p):
    total_added = 0
    jf_users = {u["Name"]: u for u in jf.users()}
    for user in cfg.get("users", []):
        jfu = jf_users.get(user["jellyfin_user"])
        if not jfu:
            p(f"⚠ Jellyfin-User nicht gefunden: {user['jellyfin_user']}", "WARN")
            continue
        uid = jfu["Id"]
        # collect files per playlist
        groups = defaultdict(list)
        local_only_files = []
        for f in Path(user["path"]).rglob("*"):
            if f.suffix.lower() not in AUDIO_EXTS:
                continue
            tags = read_tags_cached(f)
            if tags.get(TAG_USER) != user["name"]:
                continue
            if tags.get(TAG_LOCAL_ONLY) == "1":
                local_only_files.append(str(f))
            elif tags.get(TAG_PLAYLIST):
                groups[tags[TAG_PLAYLIST]].append(str(f))
        # Local Only playlist (managed if user.local_only or any local_only files exist)
        if local_only_files and user.get("local_only"):
            lo_name = user.get("local_only_playlist_name", "Local Only")
            groups[lo_name].extend(local_only_files)
        # existing playlists
        existing = {pl["Name"]: pl["Id"] for pl in jf.playlists(uid)}
        jf.invalidate_cache(uid)
        jf.all_audio(uid)
        # append-only updates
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
                p(f"  → '{pl_name}': {added} Titel hinzugefügt")
                total_added += added
        # removals: playlist actions
        for op in removals:
            if op["user"] != user["name"]:
                continue
            pl = op.get("playlist", "")
            pa = op.get("playlist_action", "keep")
            if not pl or pa == "keep":
                continue
            pid = existing.get(pl)
            if not pid:
                continue
            items = jf.playlist_items(pid)
            target = next((it for it in items if it.get("Path") == op["path"]), None)
            if not target:
                continue
            if pa == "delete":
                ok, _ = jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
                if ok:
                    p(f"  ✖ '{pl}': {target.get('Name','?')} entfernt")
            elif pa == "move_to_local_only":
                jf.remove_from_playlist(pid, [target["PlaylistItemId"]])
                lo_name = user.get("local_only_playlist_name", "Local Only")
                lo_pid = existing.get(lo_name)
                if not lo_pid:
                    lo_pid, _ = jf.create_playlist(lo_name, uid)
                    if lo_pid:
                        existing[lo_name] = lo_pid
                if lo_pid:
                    jf.add_to_playlist(lo_pid, [target["Id"]])
                    p(f"  ↪ '{pl}' → '{lo_name}'")
    return total_added

# ─── Cron ──────────────────────────────────────────────────────────────────
CRON_MARKER = "# VAULTUNE_CRON"

def cron_write(schedule, enabled):
    try:
        ok, out, _ = run_cmd(["crontab", "-l"], timeout=15)
        lines = out.splitlines() if ok else []
    except Exception:
        lines = []
    lines = [l for l in lines if CRON_MARKER not in l]
    if enabled:
        script = str(Path(sys.argv[0]).resolve())
        python = sys.executable
        lines.append(f"{schedule} {python} {script} --cron {CRON_MARKER}")
    try:
        r = subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n",
                           text=True, capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception as e:
        log(f"Cron schreiben: {e}", "ERROR")
        return False

# ─── Deps ──────────────────────────────────────────────────────────────────
def check_dep(name):
    if name == "tkinter":
        return HAS_TK
    if name == "mutagen":
        try:
            import mutagen
            return True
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
            r = subprocess.run(["pkexec", "apt-get", "install", "-y", pkg],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0:
                return True, "OK"
            return False, (r.stderr or r.stdout).strip()[:200]
        except FileNotFoundError:
            return False, f"pkexec fehlt — manuell: sudo apt install {pkg}"
        except subprocess.TimeoutExpired:
            return False, "Timeout"
        except Exception as e:
            return False, str(e)
    else:
        for extra in [["--user", "--break-system-packages"], ["--user"], []]:
            try:
                r = subprocess.run([sys.executable, "-m", "pip", "install"] + extra + [pkg],
                                   capture_output=True, text=True, timeout=600)
                if r.returncode == 0:
                    return True, "OK"
            except Exception:
                continue
        return False, "pip install fehlgeschlagen"

# ─── GUI Helpers ───────────────────────────────────────────────────────────
def center(win, w, h):
    win.update_idletasks()
    x = max(0, (win.winfo_screenwidth() - w) // 2)
    y = max(0, (win.winfo_screenheight() - h) // 2)
    win.geometry(f"{w}x{h}+{x}+{y}")

def safe_destroy(widget):
    try:
        widget.destroy()
    except Exception:
        pass

# ─── Setup Wizard ──────────────────────────────────────────────────────────
class SetupWizard(tk.Toplevel):
    STEPS = ["Abhängigkeiten", "Jellyfin", "Pfade", "Defaults", "Cron"]

    def __init__(self, master, cfg, on_done, first_run=False):
        super().__init__(master)
        self.cfg = json.loads(json.dumps(cfg))  # deep copy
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
            # Abort on first run
            try:
                self.master.destroy()
            except Exception:
                pass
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
                 font=("Helvetica", 16, "bold")).pack(side="left", padx=24, pady=18)
        tk.Label(hdr, text=f"Schritt {self.step+1}/{len(self.STEPS)}: {self.STEPS[self.step]}",
                 fg="#94A3B8", bg=BG_SIDE, font=("Helvetica", 10)).pack(side="right", padx=24)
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
            padx=20, pady=8, font=("Helvetica", 10, "bold"))
        self.next_btn.pack(side="right")
        self._validate()

    def _validate(self):
        ok = True
        if self.step == 0:
            ok = all(check_dep(n) for n, _, _ in DEPS_REQUIRED) and HAS_TK
        elif self.step == 1:
            ok = bool(self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"))
        elif self.step == 2:
            ok = bool(self.cfg.get("music_root"))
        if ok:
            self.next_btn.config(state="normal")
        else:
            self.next_btn.config(state="disabled")

    def _prev(self):
        self._persist_step()
        if self.step > 0:
            self.step -= 1
            self._build()

    def _next(self):
        self._persist_step()
        if self.step == len(self.STEPS) - 1:
            self._finish()
            return
        self.step += 1
        self._build()

    def _persist_step(self):
        try:
            if self.step == 0:
                pass
            elif self.step == 1:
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
            log(f"persist step: {e}", "WARN")

    # ─── Step 0: Deps ───
    def _step_0(self):
        tk.Label(self.body, text="Abhängigkeiten", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(self.body, text="Fehlende Tools werden automatisch installiert (pkexec/pip).",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 12))
        self.dep_frame = tk.Frame(self.body, bg=BG_CARD)
        self.dep_frame.pack(fill="x")
        self.dep_rows = {}
        for name, pkg, kind in DEPS_REQUIRED:
            self._dep_row(name, pkg, kind, self.dep_frame)
        tk.Label(self.body, text="Optional (Spotify / Apple Music):",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9)).pack(anchor="w", pady=(12, 4))
        self.opt_frame = tk.Frame(self.body, bg=BG_CARD)
        self.opt_frame.pack(fill="x")
        for name, pkg, kind in DEPS_OPTIONAL:
            self._dep_row(name, pkg, kind, self.opt_frame)
        tk.Label(self.body, text=f"tkinter: {'✓' if HAS_TK else '✗ fehlt'}",
                 bg=BG_MAIN, fg=SUCCESS if HAS_TK else ERROR).pack(anchor="w", pady=(12, 4))
        self.log_box = tk.Text(self.body, height=6, bg="#0F172A", fg="#94A3B8",
                                relief="flat", font=("Monospace", 9))
        self.log_box.pack(fill="x", pady=8)
        tk.Button(self.body, text="Installieren / Prüfen", command=self._run_deps,
                  bg=ACCENT, fg="white", relief="flat", padx=16, pady=6).pack(anchor="w")

    def _dep_row(self, name, pkg, kind, parent):
        row = tk.Frame(parent, bg=BG_CARD)
        row.pack(fill="x", padx=12, pady=5)
        tk.Label(row, text=name, width=12, anchor="w", bg=BG_CARD, fg=TEXT).pack(side="left")
        tk.Label(row, text=f"({kind}: {pkg})", anchor="w", bg=BG_CARD,
                 fg=TEXT_MUTED, font=("Helvetica", 9)).pack(side="left")
        lbl = tk.Label(row, text="…", bg=BG_CARD, fg=TEXT_MUTED)
        lbl.pack(side="right")
        self.dep_rows[name] = lbl
        if check_dep(name):
            lbl.config(text="✓ vorhanden", fg=SUCCESS)

    def _run_deps(self):
        def ui(fn):
            try:
                self.after(0, fn)
            except tk.TclError:
                pass
        def cb(msg):
            def do():
                try:
                    self.log_box.insert("end", msg + "\n")
                    self.log_box.see("end")
                except tk.TclError:
                    pass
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
                    ui(lambda l=lbl, m=msg: l.config(text=f"✗ {m[:30]}", fg=ERROR))
                    cb(f"{name}: {msg}")
            ui(self._validate)
        threading.Thread(target=work, daemon=True).start()

    # ─── Step 1: Jellyfin ───
    def _step_1(self):
        tk.Label(self.body, text="Jellyfin-Verbindung", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(self.body,
                 text="Server-URL und API-Key (Dashboard → API-Keys).",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 12))
        tk.Label(self.body, text="Server-URL", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.url_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                              font=("Helvetica", 11))
        self.url_e.insert(0, self.cfg.get("jellyfin_url", ""))
        self.url_e.pack(fill="x", pady=(2, 10))
        tk.Label(self.body, text="API-Key", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.key_e = tk.Entry(self.body, bg=BG_CARD, fg=TEXT, relief="flat",
                              font=("Helvetica", 11))
        self.key_e.insert(0, self.cfg.get("jellyfin_api_key", ""))
        self.key_e.pack(fill="x", pady=(2, 10))
        self.status = tk.Label(self.body, text="", bg=BG_MAIN, fg=TEXT_MUTED,
                               font=("Helvetica", 10))
        self.status.pack(anchor="w", pady=8)
        tk.Button(self.body, text="Verbindung testen", command=self._test_jf,
                  bg=ACCENT, fg="white", relief="flat", padx=14, pady=6).pack(anchor="w")
        if self.cfg.get("jellyfin_url") and self.cfg.get("jellyfin_api_key"):
            self.after(300, self._test_jf)

    def _test_jf(self):
        url = self.url_e.get().strip()
        key = self.key_e.get().strip()
        if not url or not key:
            self.status.config(text="✗ URL und Key erforderlich", fg=ERROR)
            return
        self.status.config(text="Teste…", fg=TEXT_MUTED)
        self.update_idletasks()
        jf = Jellyfin(url, key)
        ok, d = jf.test()
        if ok:
            self.cfg["jellyfin_url"] = url
            self.cfg["jellyfin_api_key"] = key
            self.jf_tested = True
            self.status.config(
                text=f"✓ {d.get('ServerName','?')} {d.get('Version','')}",
                fg=SUCCESS)
        else:
            self.jf_tested = False
            self.status.config(text=f"✗ {d}", fg=ERROR)
        self._validate()

    # ─── Step 2: Paths ───
    def _step_2(self):
        tk.Label(self.body, text="Pfade", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(self.body,
                 text="Musik-Root: nur Audio-Dateien. Vaultune-Pfad: Ablage für Ausgelagertes.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 12))
        tk.Label(self.body, text="Musik-Root", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        r = tk.Frame(self.body, bg=BG_MAIN); r.pack(fill="x", pady=(2, 10))
        self.mr_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat", font=("Helvetica", 10))
        self.mr_e.insert(0, self.cfg["music_root"]); self.mr_e.pack(side="left", fill="x", expand=True)
        tk.Button(r, text="Wählen", command=lambda: self._pick(self.mr_e),
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)
        tk.Label(self.body, text="Vaultune-Pfad (Admin-Ablage)", bg=BG_MAIN,
                 fg=TEXT_MUTED).pack(anchor="w")
        r2 = tk.Frame(self.body, bg=BG_MAIN); r2.pack(fill="x", pady=(2, 10))
        self.vp_e = tk.Entry(r2, bg=BG_CARD, fg=TEXT, relief="flat", font=("Helvetica", 10))
        self.vp_e.insert(0, self.cfg["vaultune_path"]); self.vp_e.pack(side="left", fill="x", expand=True)
        tk.Button(r2, text="Wählen", command=lambda: self._pick(self.vp_e),
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)

    def _pick(self, entry):
        d = filedialog.askdirectory(initialdir=entry.get() or str(Path.home()))
        if d:
            entry.delete(0, "end"); entry.insert(0, d)

    # ─── Step 3: Defaults ───
    def _step_3(self):
        tk.Label(self.body, text="Globale Defaults", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(self.body,
                 text="Pro Nutzer / Quelle in Haupt-GUI überschreibbar.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 12))
        tk.Label(self.body, text="Local-Only-Modus", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.lo_v = tk.StringVar(value=self.cfg["local_only_mode"])
        ttk.Combobox(self.body, textvariable=self.lo_v,
                     values=["per_user", "global"], state="readonly").pack(fill="x", pady=(2, 10))
        tk.Label(self.body, text="Datei-Aktion bei Entfernung",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.rf_v = tk.StringVar(value=self.cfg["removal_file_action"])
        ttk.Combobox(self.body, textvariable=self.rf_v,
                     values=REMOVAL_FILE_ACTIONS, state="readonly").pack(fill="x", pady=(2, 10))
        tk.Label(self.body, text="Playlist-Aktion bei Entfernung",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w")
        self.rp_v = tk.StringVar(value=self.cfg["removal_playlist_action"])
        ttk.Combobox(self.body, textvariable=self.rp_v,
                     values=REMOVAL_PLAYLIST_ACTIONS,
                     state="readonly").pack(fill="x", pady=(2, 10))
        tk.Label(self.body, text="Admin-Ziel für Ausgelagertes",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(10, 0))
        self.admin_v = tk.StringVar(value=self.cfg["admin_mode"])
        ttk.Combobox(self.body, textvariable=self.admin_v,
                     values=["vaultune_path", "user"],
                     state="readonly").pack(fill="x")

    # ─── Step 4: Cron ───
    def _step_4(self):
        tk.Label(self.body, text="Cron", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(self.body, text="Automatischer Sync — identisch mit dem Button.",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 12))
        self.cron_v = tk.BooleanVar(value=self.cfg["cron_enabled"])
        tk.Checkbutton(self.body, text="Automatischen Sync aktivieren",
                       variable=self.cron_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w")
        tk.Label(self.body, text="Intervall", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(10, 0))
        self.sched_v = tk.StringVar(value=self.cfg["cron_schedule"])
        ttk.Combobox(self.body, textvariable=self.sched_v,
                     values=["0 * * * *", "0 4 * * *", "0 4 * * 0"],
                     state="readonly").pack(fill="x", pady=(2, 6))
        tk.Label(self.body, text="Stündlich  /  Täglich 04:00  /  Wöchentlich",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9)).pack(anchor="w")

# ─── User Dialog ───────────────────────────────────────────────────────────
class UserDialog(tk.Toplevel):
    def __init__(self, master, cfg, jf_users, on_done):
        super().__init__(master)
        self.cfg = cfg
        self.jf_users = jf_users
        self.on_done = on_done
        self._scan_gen = 0
        self.title("Nutzer hinzufügen")
        self.configure(bg=BG_MAIN)
        center(self, 640, 760)
        self.grab_set()
        self._build()

    def _build(self):
        wrap = tk.Frame(self, bg=BG_MAIN)
        wrap.pack(fill="both", expand=True, padx=24, pady=20)
        tk.Label(wrap, text="Neuer Vaultune-Nutzer", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(wrap, text="Jellyfin-Benutzer", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.jf_v = tk.StringVar()
        names = [u["Name"] for u in self.jf_users]
        cb = ttk.Combobox(wrap, textvariable=self.jf_v, values=names, state="readonly")
        cb.pack(fill="x")
        cb.bind("<<ComboboxSelected>>", self._on_user)
        tk.Label(wrap, text="Lokaler Pfad", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        r = tk.Frame(wrap, bg=BG_MAIN); r.pack(fill="x")
        self.path_e = tk.Entry(r, bg=BG_CARD, fg=TEXT, relief="flat", font=("Helvetica", 10))
        self.path_e.pack(side="left", fill="x", expand=True)
        tk.Button(r, text="Wählen", command=self._pick,
                  bg=BG_ENTRY, fg=TEXT, relief="flat", padx=10).pack(side="left", padx=6)
        self.detect_frame = tk.Frame(wrap, bg=BG_MAIN)
        self.detect_frame.pack(fill="x", pady=10)
        self.lo_v = tk.BooleanVar(value=True)
        tk.Checkbutton(wrap, text="Local-Only-Playlist für diesen Nutzer",
                       variable=self.lo_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w", pady=(6, 0))
        tk.Label(wrap, text="Verhalten bei Entfernung (Default)",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.rf = tk.StringVar(value=self.cfg["removal_file_action"])
        ttk.Combobox(wrap, textvariable=self.rf,
                     values=REMOVAL_FILE_ACTIONS, state="readonly").pack(fill="x", pady=(4, 6))
        self.rp = tk.StringVar(value=self.cfg["removal_playlist_action"])
        ttk.Combobox(wrap, textvariable=self.rp,
                     values=REMOVAL_PLAYLIST_ACTIONS, state="readonly").pack(fill="x")
        self.save_btn = tk.Button(wrap, text="Nutzer anlegen", command=self._save,
                  bg=ACCENT, fg="white", relief="flat", padx=18, pady=8,
                  font=("Helvetica", 10, "bold"))
        self.save_btn.pack(anchor="e", pady=16)

    def _on_user(self, e=None):
        name = self.jf_v.get()
        base = Path(self.cfg["music_root"]) / name
        self.path_e.delete(0, "end"); self.path_e.insert(0, str(base))
        self._detect()

    def _pick(self):
        d = filedialog.askdirectory(initialdir=self.path_e.get() or str(Path.home()))
        if d:
            self.path_e.delete(0, "end"); self.path_e.insert(0, d)
            self._detect()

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
            try:
                result = scan_folder(p)
            except Exception as e:
                result = None
            self.after(0, lambda: self._render_detect(result, gen))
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
                 text=f"⚠ {total} Datei(en): {tagged} getaggt, {len(untagged)} ohne Tags",
                 bg=BG_MAIN, fg=WARN, font=("Helvetica", 10, "bold")).pack(anchor="w")
        self.handle_v = tk.StringVar(value="keep")
        for val, lbl in [
            ("keep", "Behalten & diesem Nutzer zuordnen"),
            ("ignore", "Ignorieren (nicht anfassen)"),
            ("localonly", "Zu Local-Only verschieben"),
        ]:
            tk.Radiobutton(self.detect_frame, text=lbl, value=val,
                           variable=self.handle_v, bg=BG_MAIN, fg=TEXT).pack(anchor="w")

    def _save(self):
        name = self.jf_v.get().strip()
        path = self.path_e.get().strip()
        if not name or not path:
            messagebox.showwarning("Fehler", "Jellyfin-Benutzer und Pfad erforderlich.")
            return
        if any(u["name"] == name for u in self.cfg["users"]):
            messagebox.showwarning("Fehler", f"Nutzer '{name}' existiert bereits.")
            return
        jfu = next((u for u in self.jf_users if u["Name"] == name), None)
        is_jf_admin = bool(jfu and jfu.get("Policy", {}).get("IsAdministrator"))
        if is_jf_admin and self.cfg.get("admin_mode") == "user" \
                and self.cfg.get("admin_user") == name:
            if not messagebox.askyesno(
                    "Admin-Konflikt",
                    f"'{name}' ist Jellyfin-Admin und aktuell Vaultune-Admin.\n"
                    f"Trotzdem fortfahren? (Admin sollte ein anderer Nutzer sein)"):
                return
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            messagebox.showerror("Fehler", f"Ordner nicht anlegbar: {e}")
            return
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
        # handling of existing files
        if handling == "localonly":
            try:
                dest = admin_target_path(self.cfg)
                dest.mkdir(parents=True, exist_ok=True)
                moved = 0
                for f in Path(path).rglob("*"):
                    if f.suffix.lower() in AUDIO_EXTS:
                        tags = read_tags_cached(f)
                        if not tags.get(TAG_SOURCE_ID):
                            target = _unique_path(dest / f.name)
                            shutil.move(str(f), str(target))
                            moved += 1
                messagebox.showinfo("Fertig", f"{moved} Datei(en) verschoben.")
            except Exception as e:
                messagebox.showwarning("Warnung", f"Verschieben fehlgeschlagen: {e}")
        save_cfg(self.cfg)
        self.destroy()
        self.on_done()

# ─── Source Dialog ─────────────────────────────────────────────────────────
class SourceDialog(tk.Toplevel):
    def __init__(self, master, cfg, user, on_done):
        super().__init__(master)
        self.cfg = cfg
        self.user = user
        self.on_done = on_done
        self.fetch_gen = 0
        self.title(f"Quelle hinzufügen — {user['name']}")
        self.configure(bg=BG_MAIN)
        center(self, 620, 720)
        self.grab_set()
        self._build()

    def _build(self):
        wrap = tk.Frame(self, bg=BG_MAIN)
        wrap.pack(fill="both", expand=True, padx=24, pady=20)
        tk.Label(wrap, text="Quelle hinzufügen", bg=BG_MAIN, fg=TEXT,
                 font=("Helvetica", 14, "bold")).pack(anchor="w")
        tk.Label(wrap, text="Dienst", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.svc_v = tk.StringVar(value="ytmusic")
        self.svc_cb = ttk.Combobox(wrap, textvariable=self.svc_v,
                                   values=list(SERVICES.keys()), state="readonly")
        self.svc_cb.pack(fill="x")
        self.svc_cb.bind("<<ComboboxSelected>>", lambda e: self._svc_changed())
        tk.Label(wrap, text="Typ", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.type_v = tk.StringVar(value="playlist")
        ttk.Combobox(wrap, textvariable=self.type_v,
                     values=list(ITEM_TYPES.keys()),
                     state="readonly").pack(fill="x")
        tk.Label(wrap, text="URL", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.url_e = tk.Entry(wrap, bg=BG_CARD, fg=TEXT, relief="flat", font=("Helvetica", 10))
        self.url_e.pack(fill="x")
        tk.Label(wrap, text="Playlist-Name (Jellyfin, privat)",
                 bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.pl_e = tk.Entry(wrap, bg=BG_CARD, fg=TEXT, relief="flat", font=("Helvetica", 10))
        self.pl_e.pack(fill="x")
        self.expose_v = tk.BooleanVar(value=True)
        tk.Checkbutton(wrap, text="Als Jellyfin-Playlist anlegen (aus: Local-Only)",
                       variable=self.expose_v, bg=BG_MAIN,
                       fg=TEXT).pack(anchor="w", pady=(8, 0))
        tk.Label(wrap, text="Token (nur Mediathek)", bg=BG_MAIN, fg=TEXT_MUTED).pack(anchor="w", pady=(12, 0))
        self.tok_e = tk.Entry(wrap, bg=BG_CARD, fg=TEXT, relief="flat",
                              font=("Helvetica", 10), show="•")
        self.tok_e.pack(fill="x")
        tk.Label(wrap, text="Verhalten bei Entfernung (pro Quelle, optional)",
                 bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9, "bold")).pack(anchor="w", pady=(14, 2))
        tk.Label(wrap, text="Datei-Aktion", bg=BG_MAIN, fg=TEXT_MUTED,
                 font=("Helvetica", 9)).pack(anchor="w")
        self.rf_v = tk.StringVar(value=USE_GLOBAL)
        ttk.Combobox(wrap, textvariable=self.rf_v,
                     values=[USE_GLOBAL] + REMOVAL_FILE_ACTIONS,
                     state="readonly").pack(fill="x")
        tk.Label(wrap, text="Playlist-Aktion", bg=BG_MAIN, fg=TEXT_MUTED,
                 font=("Helvetica", 9)).pack(anchor="w", pady=(6, 0))
        self.rp_v = tk.StringVar(value=USE_GLOBAL)
        ttk.Combobox(wrap, textvariable=self.rp_v,
                     values=[USE_GLOBAL] + REMOVAL_PLAYLIST_ACTIONS,
                     state="readonly").pack(fill="x")
        self.hint = tk.Label(wrap, text="", bg=BG_MAIN, fg=TEXT_MUTED, font=("Helvetica", 9))
        self.hint.pack(anchor="w", pady=8)
        self._svc_changed()
        self.save_btn = tk.Button(wrap, text="Testen & Speichern", command=self._save,
                                  bg=ACCENT, fg="white", relief="flat",
                                  padx=18, pady=8, font=("Helvetica", 10, "bold"))
        self.save_btn.pack(anchor="e", pady=16)

    def _svc_changed(self):
        svc = self.svc_v.get()
        tool = SERVICES[svc]["tool"]
        if not check_dep(tool):
            self.hint.config(text=f"⚠ {tool} nicht installiert", fg=WARN)
        elif svc == "applemusic":
            self.hint.config(text="Hinweis: Apple Music nur Einzelsong.", fg=WARN)
        elif svc == "spotify":
            self.hint.config(text="Hinweis: Spotify-Playlist-Listing via spotdl.", fg=TEXT_MUTED)
        else:
            self.hint.config(text=f"✓ {tool} verfügbar", fg=SUCCESS)

    def _save(self):
        url = self.url_e.get().strip()
        if not url:
            messagebox.showwarning("Fehler", "URL erforderlich.")
            return
        svc = self.svc_v.get()
        itype = self.type_v.get()
        pl = self.pl_e.get().strip()
        if itype != "single" and self.expose_v.get() and not pl:
            if not messagebox.askyesno("Name fehlt",
                    "Playlist-Name fehlt — automatisch generieren?"):
                return
            pl = f"{SERVICES[svc]['label']} {source_key(url, svc)}"
        user_sources = self.user.setdefault("sources", [])
        if any(s["url"] == url and s["type"] == svc for s in user_sources):
            messagebox.showwarning("Fehler", "Quelle existiert bereits.")
            return
        # background fetch test
        self.save_btn.config(state="disabled", text="Teste Quelle…")
        self.fetch_gen += 1
        gen = self.fetch_gen
        token = self.tok_e.get().strip() or None
        def work():
            ok, items, err = fetch_items(url, svc, itype, token)
            self.after(0, lambda: self._after_fetch(ok, items, err, gen,
                                                    url, svc, itype, pl, token))
        threading.Thread(target=work, daemon=True).start()

    def _after_fetch(self, ok, items, err, gen, url, svc, itype, pl, token):
        if gen != self.fetch_gen:
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        self.save_btn.config(state="normal", text="Testen & Speichern")
