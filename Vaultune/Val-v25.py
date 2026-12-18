#!/usr/bin/env python3
"""
RuntimeError: main thread is not in main loop

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/usr/lib/python3.13/threading.py", line 1043, in _bootstrap_inner
    self.run()
    ~~~~~~~~^^
  File "/usr/lib/python3.13/threading.py", line 994, in run
    self._target(*self._args, **self._kwargs)
    ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/home/tcsoc/Documents/Val-v25.py", line 1272, in worker
    log_to_dlg(f"✗ {e}")
    ~~~~~~~~~~^^^^^^^^^^
  File "/home/tcsoc/Documents/Val-v25.py", line 1266, in log_to_dlg
    tmp_root.after(0, _do)
    ~~~~~~~~~~~~~~^^^^^^^^
  File "/usr/lib/python3.13/tkinter/__init__.py", line 876, in after
    name = self._register(callit)
  File "/usr/lib/python3.13/tkinter/__init__.py", line 1701, in _register
    self.tk.createcommand(name, f)
    ~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^
RuntimeError: main thread is not in main loop



Vaultune 5.0 — Local Sync Tool (final)
=======================================
Ausführbar machen:  chmod +x Vaultune.py
Starten:            ./Vaultune.py         (GUI)
                    ./Vaultune.py --sync  (CLI)

Config: vaultune.json neben dem Script (wird automatisch angelegt).
Tools:  spotdl, yt-dlp, gamdl, ffmpeg — werden beim ersten Start auto-installiert.

GUI-Views:
    👤 Nutzer    — Nutzer-Liste + Details (Pfade, Verhalten, Jellyfin, Quellen)
    📋 Queue     — Tasks, Start/Pause/Stop, Log
    🎬 Jellyfin  — Server + API-Key, Test, User-Liste
"""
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

APP = "Vaultune"
VERSION = "5.0"
SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "vaultune.json"
TMP_DIR = Path("/tmp/vaultune_dl")
TMP_DIR.mkdir(parents=True, exist_ok=True)

AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
CRON_MARKER = "# VAULTUNE_CRON"

BJ, BD, AC = "#F8FAFC", "#0F172A", "#0D9488"
SERVICES = {"spotify": "Spotify", "apple": "Apple Music",
            "youtube": "YouTube", "soundcloud": "SoundCloud"}


# ============================================================
# Helpers
# ============================================================
def which(n):
    return shutil.which(n)


def run_cmd(cmd, timeout=300):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", str(e)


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


def is_executable(path):
    try:
        return bool(os.stat(path).st_mode & 0o111)
    except Exception:
        return False


# ============================================================
# Tool Management
# ============================================================
def tools_missing():
    missing_pip, missing_apt = [], []
    for tool in ("spotdl", "yt-dlp", "gamdl"):
        if not which(tool):
            missing_pip.append(tool)
    if not which("ffprobe") and sys.platform.startswith("linux"):
        missing_apt.append("ffmpeg")
    return missing_pip, missing_apt


def ensure_tools(log=print):
    """Installiert fehlende Tools. Returns True wenn alle da sind."""
    missing_pip, missing_apt = tools_missing()
    if not missing_pip and not missing_apt:
        return True

    if missing_pip:
        log(f"→ Installiere via pip: {', '.join(missing_pip)}")
        for tool in missing_pip:
            rc, _, err = run_cmd([sys.executable, "-m", "pip", "install",
                                  "--user", "--upgrade", tool], timeout=600)
            if rc != 0:
                log(f"  ⚠ {tool}: {(err or '')[:200]}")
            else:
                log(f"  ✓ {tool}")

    if missing_apt:
        cmd = ["apt-get", "install", "-y"] + missing_apt
        if os.geteuid() != 0:
            if which("pkexec"):
                cmd = ["pkexec"] + cmd
            elif which("sudo"):
                cmd = ["sudo"] + cmd
            else:
                log(f"⚠ apt braucht root — manuell: sudo apt install {' '.join(missing_apt)}")
                return False
        log(f"→ Installiere via apt: {', '.join(missing_apt)} (ggf. Passwort-Dialog)")
        rc, _, err = run_cmd(cmd, timeout=600)
        if rc != 0:
            log(f"  ⚠ apt: {(err or '')[:200]}")
            return False
        log("  ✓ apt-Tools installiert")

    return True


def ensure_config():
    """Legt leere Config an wenn nicht vorhanden."""
    if not CONFIG_FILE.exists():
        try:
            CONFIG_FILE.write_text(json.dumps({
                "jellyfin_url": "",
                "jellyfin_api_key": "",
                "users": {}
            }, indent=2), encoding="utf-8")
        except Exception:
            pass


def ensure_executable():
    """Setzt +x auf dem Script wenn möglich."""
    try:
        if sys.platform.startswith("linux") or sys.platform == "darwin":
            p = Path(__file__).resolve()
            if not is_executable(p):
                p.chmod(p.stat().st_mode | 0o755)
    except Exception:
        pass


# ============================================================
# Metadata
# ============================================================
_META_CACHE = {}


def get_tags(path, use_cache=True):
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


def extract_meta(path):
    tags = get_tags(path)
    artist = tags.get("albumartist") or tags.get("artist") or "Unknown Artist"
    album = tags.get("album") or "Unknown Album"
    title = tags.get("title") or path.stem
    track = re.sub(r"[^0-9]", "", str(tags.get("track") or tags.get("tracknumber") or "0")) or "0"
    try:
        track = f"{int(track):02d}"
    except ValueError:
        track = "00"
    return artist, album, track, title


def picard_path(path, root):
    artist, album, track, title = extract_meta(path)
    return root / sanitize(artist) / sanitize(album) / \
           f"{track}. {sanitize(title)}{path.suffix.lower()}"


# ============================================================
# M3U8
# ============================================================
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
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def read_m3u8_paths(m3u_path):
    try:
        lines = Path(m3u_path).read_text(encoding="utf-8-sig").splitlines()
    except Exception:
        return []
    base = Path(m3u_path).parent
    result = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        p = Path(s)
        if not p.is_absolute():
            p = base / p
        try:
            result.append(str(p.resolve()))
        except Exception:
            pass
    return result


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
            "Recursive": "true", "IncludeItemTypes": "Playlist",
            "UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

    def find_playlist(self, user_id, name):
        for pl in self.list_playlists(user_id):
            if pl.get("Name", "").lower() == name.lower():
                return pl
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

    def add_to_playlist(self, playlist_id, ids, user_id):
        if not ids:
            return
        for i in range(0, len(ids), 100):
            self._req("POST", f"/Playlists/{playlist_id}/Items",
                      {"ids": ",".join(ids[i:i+100]), "userId": user_id})

    def remove_from_playlist(self, playlist_id, entry_ids):
        if not entry_ids:
            return
        self._req("DELETE", f"/Playlists/{playlist_id}/Items",
                  params={"entryIds": ",".join(entry_ids)})

    def get_playlist_items(self, playlist_id, user_id):
        res = self._req("GET", f"/Playlists/{playlist_id}/Items",
                        {"UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

    def library_audio_paths(self, user_id):
        mapping = {}
        start = 0
        while True:
            res = self._req("GET", "/Items", {
                "Recursive": "true", "IncludeItemTypes": "Audio",
                "Fields": "Path", "UserId": user_id,
                "StartIndex": start, "Limit": 2000})
            items = (res or {}).get("Items", [])
            for it in items:
                if it.get("Path"):
                    mapping[it["Path"]] = it["Id"]
            start += len(items)
            if not items or start >= (res or {}).get("TotalRecordCount", 0):
                return mapping

    def trigger_library_scan(self):
        try:
            self._req("POST", "/Library/Refresh", timeout=10)
            return True
        except Exception:
            return False


# ============================================================
# Cron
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


def cron_install(minutes, log=print):
    script = Path(__file__).resolve()
    log_file = script.parent / "vaultune_cron.log"
    line = f"*/{minutes} * * * * {sys.executable} {script} --cron >> {log_file} 2>&1 {CRON_MARKER}"
    existing = get_crontab()
    lines = [l for l in existing.splitlines() if CRON_MARKER not in l]
    lines.append(line)
    if set_crontab("\n".join(lines) + "\n"):
        log(f"✓ Cronjob installiert (alle {minutes} Min)")
        return True
    log("✗ Cronjob konnte nicht installiert werden")
    return False


def cron_remove(log=print):
    existing = get_crontab()
    if not existing:
        return True
    lines = [l for l in existing.splitlines() if CRON_MARKER not in l]
    if set_crontab("\n".join(lines) + "\n"):
        log("✓ Cronjob entfernt")
        return True
    log("✗ Cronjob konnte nicht entfernt werden")
    return False


def cron_status():
    for l in get_crontab().splitlines():
        if CRON_MARKER in l:
            m = re.match(r"\*/(\d+)\s", l)
            return True, int(m.group(1)) if m else 5
    return False, 0


# ============================================================
# Config
# ============================================================
def new_source(type_, service, label="", url="", from_profile=None):
    return {
        "id": str(uuid.uuid4())[:8],
        "type": type_,
        "service": service,
        "label": label or type_,
        "url": url,
        "from_profile": from_profile,
        "last_tracks": [],
    }


class Config:
    def __init__(self):
        self.data = {"jellyfin_url": "", "jellyfin_api_key": "", "users": {}}
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                self.data = json.loads(CONFIG_FILE.read_text("utf-8"))
                self.data.setdefault("jellyfin_url", "")
                self.data.setdefault("jellyfin_api_key", "")
                self.data.setdefault("users", {})
                for u in self.data["users"].values():
                    u.setdefault("jellyfin_user", "")
                    u.setdefault("last_synced_playlists", {})
                    u.setdefault("deleted_action", "keep_as_local")
                    u.setdefault("deleted_target", "")
            except Exception:
                self.data = {"jellyfin_url": "", "jellyfin_api_key": "", "users": {}}

    def save(self):
        try:
            CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e:
            print(f"Warnung beim Speichern: {e}")

    @property
    def users(self):
        return self.data["users"]

    def get(self, name):
        return self.users.get(name)

    def add_user(self, name, music_root, playlist_root,
                 deleted_action="keep_as_local", deleted_target="",
                 jellyfin_user=""):
        if name in self.users:
            return self.users[name]
        self.users[name] = {
            "name": name,
            "music_root": str(music_root),
            "playlist_root": str(playlist_root),
            "deleted_action": deleted_action,
            "deleted_target": str(deleted_target),
            "spotify_cookies": "",
            "apple_token": "",
            "sources": [],
            "jellyfin_user": jellyfin_user,
            "last_synced_playlists": {},
        }
        self.save()
        return self.users[name]

    def remove_user(self, name):
        if name in self.users:
            del self.users[name]
            self.save()
            return True
        return False

    def jellyfin_enabled(self):
        return bool(self.data.get("jellyfin_url") and self.data.get("jellyfin_api_key"))


# ============================================================
# Track Listing
# ============================================================
def list_spotify(url, cookies=""):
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
        return None, err or "spotdl error"
    return titles, None


def list_ytdlp(url):
    rc, out, err = run_cmd(["yt-dlp", "--flat-playlist", "--print", "%(title)s", url], timeout=120)
    if rc != 0:
        return None, err or "yt-dlp error"
    return [l.strip() for l in out.splitlines() if l.strip()], None


def list_tracks(service, url, cookies=""):
    if service == "spotify":
        return list_spotify(url, cookies)
    if service in ("youtube", "soundcloud"):
        return list_ytdlp(url)
    return None, f"{service}: kein Listing"


# ============================================================
# Profile Discovery
# ============================================================
def discover_spotify_profile(url):
    m = re.search(r"/user/([^/?#]+)", url)
    if not m:
        return None, "Profil-URL ungültig (erwartet: .../user/NAME)"
    try:
        req = urllib.request.Request(
            f"https://open.spotify.com/user/{m.group(1)}",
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


def discover_profile(service, url):
    if service == "spotify":
        return discover_spotify_profile(url)
    return [], None


# ============================================================
# File Index
# ============================================================
def build_index(music_root):
    idx = {}
    for f in scan_audio(music_root):
        artist, _, _, title = extract_meta(f)
        idx.setdefault(normalize(f"{artist} - {title}"), f)
        idx.setdefault(normalize(title), f)
        idx.setdefault(normalize(f.stem), f)
    return idx


def find_file(idx, title):
    hit = idx.get(normalize(title))
    if hit:
        return hit
    hit = idx.get(normalize(title_only(title)))
    if hit:
        return hit
    return None


# ============================================================
# Download
# ============================================================
def _download_to_tmp(service, url, cookies, token, log):
    out = TMP_DIR / f"dl_{uuid.uuid4().hex[:8]}"
    out.mkdir(parents=True, exist_ok=True)
    try:
        if service == "spotify":
            cmd = ["spotdl", "download", url, "--output", str(out), "--format", "mp3"]
            ck = None
            if cookies:
                ck = out / "_ck.txt"
                ck.write_text(cookies, "utf-8")
                cmd += ["--cookie-file", str(ck)]
            rc, _, err = run_cmd(cmd, timeout=600)
            if rc != 0:
                log(f"  ⚠ spotdl: {(err or '')[:200]}")
        elif service == "apple":
            if token:
                gamdl_conf = Path.home() / ".gamdl" / "config.yml"
                gamdl_conf.parent.mkdir(parents=True, exist_ok=True)
                lines = ["auth:", "  mode: media-user-token",
                         f"  media_user_token: '{token}'",
                         "download:", "  song_codec_priority:", "    - aac",
                         "output:", f"  directory: '{out.as_posix()}'",
                         "  save_playlist: true"]
                gamdl_conf.write_text("\n".join(lines) + "\n", "utf-8")
                cmd = ["gamdl", url] if url else ["gamdl", "--use-library"]
                rc, _, err = run_cmd(cmd, timeout=600)
                if rc != 0:
                    log(f"  ⚠ gamdl: {(err or '')[:200]}")
            else:
                log("  ⚠ Apple: kein Token")
        elif service in ("youtube", "soundcloud"):
            cmd = ["yt-dlp", "-x", "--audio-format", "mp3", "--audio-quality", "0",
                   "-o", f"{out}/%(title)s.%(ext)s", url]
            rc, _, err = run_cmd(cmd, timeout=600)
            if rc != 0:
                log(f"  ⚠ yt-dlp: {(err or '')[:200]}")
        return scan_audio(out), out
    except Exception as e:
        log(f"  ⚠ {e}")
        return [], out


def _sort_into_library(files, tmp_out, music_root, log):
    music_root.mkdir(parents=True, exist_ok=True)
    moved = 0
    for f in files:
        dest = picard_path(f, music_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            try:
                f.unlink()
            except Exception:
                pass
            continue
        try:
            shutil.move(str(f), str(dest))
            moved += 1
        except Exception as e:
            log(f"  ✗ {e}")
    try:
        shutil.rmtree(tmp_out)
    except Exception:
        pass
    return moved


# ============================================================
# Deleted Handler
# ============================================================
def handle_deleted_file(user, file_path, log):
    action = user.get("deleted_action", "keep_as_local")
    target = user.get("deleted_target", "")

    if action == "move":
        if not target:
            log(f"  ⚠ move ohne Ziel — bleibt ({file_path.name})")
            return
        target = Path(target)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            log(f"  ✗ Ziel-Ordner: {e}")
            return
        dest = picard_path(file_path, target)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            log(f"  ℹ existiert bereits: {dest.name}")
            return
        try:
            shutil.move(str(file_path), str(dest))
            log(f"  → {file_path.name} → {target.name}/")
        except Exception as e:
            log(f"  ✗ {e}")
    elif action == "keep_as_local":
        log(f"  ℹ bleibt lokal: {file_path.name}")
    elif action == "delete":
        try:
            file_path.unlink()
            log(f"  🗑 {file_path.name}")
        except Exception as e:
            log(f"  ✗ {e}")


# ============================================================
# Sync Operations
# ============================================================
def discover_profile_for_source(cfg, user_name, src_id, log):
    user = cfg.get(user_name)
    if not user:
        return
    src = next((s for s in user["sources"] if s["id"] == src_id), None)
    if not src or src["type"] != "profile":
        return
    log(f"→ Profil '{src['label']}' scannen…")
    found, err = discover_profile(src["service"], src["url"])
    if found is None:
        log(f"  ⚠ {err}")
        return
    existing_urls = {s["url"] for s in user["sources"] if s.get("url")}
    added = 0
    for pname, purl in found:
        if purl in existing_urls:
            continue
        user["sources"].append(
            new_source("playlist", src["service"], pname, purl, from_profile=src["id"])
        )
        added += 1
    if added:
        cfg.save()
    log(f"  ✓ {added} neue Playlist(s)")


def sync_single_source(cfg, user_name, src_id, log):
    user = cfg.get(user_name)
    if not user:
        return
    src = next((s for s in user["sources"] if s["id"] == src_id), None)
    if not src or src["type"] == "profile":
        return

    music_root = Path(user["music_root"])
    music_root.mkdir(parents=True, exist_ok=True)

    url = src.get("url", "")
    if src["type"] == "mediathek":
        if src["service"] == "spotify":
            url = "https://open.spotify.com/collection/tracks"
        elif src["service"] == "apple":
            url = ""

    log(f"→ '{src['label']}' holen…")
    cookies = user.get("spotify_cookies", "") if src["service"] == "spotify" else ""
    titles, err = list_tracks(src["service"], url, cookies)

    if titles is None:
        if src["type"] == "mediathek" or src["service"] == "apple":
            log(f"  ℹ Kein Listing ({err}) — direkter Download")
            _do_download(cfg, user, src, url, log)
            return
        log(f"  ⚠ {err}")
        return

    old = set(src.get("last_tracks", []))
    new = set(titles)
    removed = list(old - new)

    idx = build_index(music_root)
    if removed:
        log(f"  {len(removed)} entfernt")
        for t in removed:
            hit = find_file(idx, t)
            if hit:
                handle_deleted_file(user, hit, log)

    idx = build_index(music_root)
    missing = [t for t in titles if not find_file(idx, t)]
    if missing:
        log(f"  {len(missing)} fehlend → lade…")
        _do_download(cfg, user, src, url, log)

    src["last_tracks"] = list(titles)
    cfg.save()
    log(f"  ✓ fertig ({len(titles)} Tracks)")


def _do_download(cfg, user, src, url, log):
    music_root = Path(user["music_root"])
    token = user.get("apple_token", "") if src["service"] == "apple" else ""
    cookies = user.get("spotify_cookies", "") if src["service"] == "spotify" else ""
    files, tmp_out = _download_to_tmp(src["service"], url, cookies, token, log)
    moved = _sort_into_library(files, tmp_out, music_root, log)
    log(f"  ✓ {moved} Datei(en) einsortiert")


def rebuild_playlists_for_user(cfg, user_name, log):
    user = cfg.get(user_name)
    if not user:
        return
    music_root = Path(user["music_root"])
    playlist_root = Path(user["playlist_root"])
    playlist_root.mkdir(parents=True, exist_ok=True)
    idx = build_index(music_root)
    in_any_source = set()

    for src in user["sources"]:
        if src["type"] == "profile":
            continue
        tracks = src.get("last_tracks", [])
        if not tracks:
            continue
        files, seen = [], set()
        for t in tracks:
            hit = find_file(idx, t)
            if hit and str(hit) not in seen:
                files.append(hit)
                seen.add(str(hit))
                in_any_source.add(str(hit))
        if files:
            m3u = playlist_root / f"{sanitize(src['label'])}.m3u8"
            write_m3u8(files, m3u, base=playlist_root)
            log(f"  ✓ {m3u.name} ({len(files)} Tracks)")

    for psrc in user["sources"]:
        if psrc["type"] != "profile":
            continue
        all_files, seen = [], set()
        for src in user["sources"]:
            if src.get("from_profile") != psrc["id"]:
                continue
            for t in src.get("last_tracks", []):
                hit = find_file(idx, t)
                if hit and str(hit) not in seen:
                    all_files.append(hit)
                    seen.add(str(hit))
                    in_any_source.add(str(hit))
        if all_files:
            m3u = playlist_root / f"_Profil_{sanitize(psrc['label'])}.m3u8"
            write_m3u8(all_files, m3u, base=playlist_root)
            log(f"  ✓ {m3u.name} ({len(all_files)} Tracks)")

    local_files, seen = [], set()
    for f in scan_audio(music_root):
        p_str = str(f)
        if p_str in seen:
            continue
        seen.add(p_str)
        if p_str in in_any_source:
            continue
        local_files.append(f)
    if local_files:
        m3u = playlist_root / "_lokal.m3u8"
        write_m3u8(local_files, m3u, base=playlist_root)
        log(f"  ✓ {m3u.name} ({len(local_files)} Tracks)")


# ============================================================
# Jellyfin Sync
# ============================================================
def _resolve_jf_id(local_path, path_to_id, filename_to_id):
    if local_path in path_to_id:
        return path_to_id[local_path]
    return filename_to_id.get(Path(local_path).name.lower())


def sync_playlist_to_jellyfin(client, user_id, m3u_path, playlist_name,
                              last_synced_paths, path_to_id, filename_to_id, log):
    current_paths = read_m3u8_paths(m3u_path)
    current_set = set(current_paths)
    last_set = set(last_synced_paths or [])
    to_add = current_set - last_set
    to_remove = last_set - current_set

    existing = client.find_playlist(user_id, playlist_name)

    if not existing:
        resolved = []
        for p in current_paths:
            jid = _resolve_jf_id(p, path_to_id, filename_to_id)
            if jid:
                resolved.append((p, jid))
        if not resolved:
            log(f"  ℹ Jellyfin '{playlist_name}': keine IDs")
            return last_synced_paths
        try:
            ids = [jid for _, jid in resolved]
            client.create_playlist(user_id, playlist_name, ids, is_public=False)
            log(f"  ✓ Jellyfin: '{playlist_name}' erstellt (privat, {len(ids)})")
            return [p for p, _ in resolved]
        except Exception as e:
            log(f"  ✗ Jellyfin create '{playlist_name}': {e}")
            return last_synced_paths

    pl_id = existing["Id"]
    pl_items = client.get_playlist_items(pl_id, user_id)
    item_id_by_path = {}
    for it in pl_items:
        p = it.get("Path")
        iid = it.get("Id")
        if p and iid:
            try:
                item_id_by_path[str(Path(p).resolve())] = iid
            except Exception:
                pass

    ok = True
    add_ids = [_resolve_jf_id(p, path_to_id, filename_to_id) for p in to_add]
    add_ids = [i for i in add_ids if i]
    if add_ids:
        try:
            client.add_to_playlist(pl_id, add_ids, user_id)
            log(f"  ✓ Jellyfin '{playlist_name}': +{len(add_ids)}")
        except Exception as e:
            log(f"  ✗ Jellyfin add '{playlist_name}': {e}")
            ok = False

    remove_ids = [item_id_by_path[p] for p in to_remove if p in item_id_by_path]
    if remove_ids:
        try:
            client.remove_from_playlist(pl_id, remove_ids)
            log(f"  ✓ Jellyfin '{playlist_name}': -{len(remove_ids)}")
        except Exception as e:
            log(f"  ✗ Jellyfin remove '{playlist_name}': {e}")
            ok = False

    if ok:
        return [p for p in current_paths
                if _resolve_jf_id(p, path_to_id, filename_to_id)]
    return last_synced_paths


def sync_user_jellyfin(cfg, user_name, log):
    if not cfg.jellyfin_enabled():
        return
    user = cfg.get(user_name)
    if not user:
        return
    jf_user = user.get("jellyfin_user", "")
    if not jf_user:
        return

    url = cfg.data["jellyfin_url"]
    key = cfg.data["jellyfin_api_key"]
    log(f"→ Jellyfin-Sync: {user_name} → {jf_user}")

    try:
        client = JellyfinClient(url, key)
        jf_u = client.find_user(jf_user)
        if not jf_u:
            log(f"  ⚠ Jellyfin-User '{jf_user}' nicht gefunden")
            return
        user_id = jf_u["Id"]
    except Exception as e:
        log(f"  ✗ Jellyfin-Verbindung: {e}")
        return

    try:
        client.trigger_library_scan()
        log("  → Library-Scan angestoßen")
    except Exception:
        pass

    playlist_root = Path(user["playlist_root"])
    if not playlist_root.exists():
        return

    try:
        lib = client.library_audio_paths(user_id)
    except Exception as e:
        log(f"  ✗ Library-Abfrage: {e}")
        return

    path_to_id, filename_to_id = {}, {}
    for path, iid in lib.items():
        try:
            path_to_id[str(Path(path).resolve())] = iid
        except Exception:
            pass
        fname = Path(path).name.lower()
        filename_to_id.setdefault(fname, iid)

    last_synced = user.get("last_synced_playlists", {})
    new_last_synced = {}
    for m3u in sorted(playlist_root.glob("*.m3u8")):
        pl_name = m3u.stem
        prev = last_synced.get(pl_name, [])
        new_paths = sync_playlist_to_jellyfin(
            client, user_id, m3u, pl_name, prev, path_to_id, filename_to_id, log)
        new_last_synced[pl_name] = new_paths
    user["last_synced_playlists"] = new_last_synced
    cfg.save()


# ============================================================
# Queue
# ============================================================
class Queue:
    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.log = log
        self.tasks = []
        self.running = False
        self.paused = False
        self.current = None
        self.on_update = None
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._phase = 1
        self._users = []

    def build_preview(self, user_names=None):
        tasks = []
        users = ([self.cfg.get(n) for n in user_names] if user_names
                 else list(self.cfg.users.values()))
        users = [u for u in users if u]

        for u in users:
            for src in u["sources"]:
                if src["type"] == "profile":
                    tasks.append({
                        "label": f"🔍 Profil: {src['label']} ({u['name']})",
                        "status": "pending"})
        for u in users:
            for src in u["sources"]:
                if src["type"] in ("playlist", "mediathek"):
                    tasks.append({
                        "label": f"⬇ {src['label']} ({u['name']})",
                        "status": "pending"})
        for u in users:
            tasks.append({
                "label": f"📝 Playlists: {u['name']}",
                "status": "pending"})
        if self.cfg.jellyfin_enabled():
            for u in users:
                if u.get("jellyfin_user"):
                    tasks.append({
                        "label": f"🎬 Jellyfin: {u['name']} → {u['jellyfin_user']}",
                        "status": "pending"})
        return tasks

    def start(self, user_names=None):
        if self.running:
            return
        users = ([self.cfg.get(n) for n in user_names] if user_names
                 else list(self.cfg.users.values()))
        users = [u for u in users if u]
        if not users:
            self.log("Keine Nutzer")
            return

        self._users = [u["name"] for u in users]
        self._phase = 1
        self.tasks = []
        for u in users:
            for src in u["sources"]:
                if src["type"] == "profile":
                    self.tasks.append({
                        "kind": "profile_discover", "user": u["name"],
                        "src_id": src["id"],
                        "label": f"🔍 Profil: {src['label']} ({u['name']})",
                        "status": "pending"})

        if not self.tasks:
            self._phase = 2
            self._build_phase2()
        if not self.tasks:
            self.log("Nichts zu tun — keine Quellen")
            return

        self._stop_event.clear()
        self._pause_event.set()
        self.running = True
        self.paused = False
        threading.Thread(target=self._worker, daemon=True).start()
        if self.on_update:
            self.on_update()

    def _build_phase2(self):
        users = [self.cfg.get(n) for n in self._users]
        users = [u for u in users if u]
        for u in users:
            for src in u["sources"]:
                if src["type"] in ("playlist", "mediathek"):
                    self.tasks.append({
                        "kind": "source_sync", "user": u["name"],
                        "src_id": src["id"],
                        "label": f"⬇ {src['label']} ({u['name']})",
                        "status": "pending"})
        for u in users:
            self.tasks.append({
                "kind": "rebuild_playlists", "user": u["name"],
                "src_id": None,
                "label": f"📝 Playlists: {u['name']}",
                "status": "pending"})
        if self.cfg.jellyfin_enabled():
            for u in users:
                if u.get("jellyfin_user"):
                    self.tasks.append({
                        "kind": "jellyfin_sync", "user": u["name"],
                        "src_id": None,
                        "label": f"🎬 Jellyfin: {u['name']} → {u['jellyfin_user']}",
                        "status": "pending"})

    def pause(self):
        if not self.running or self.paused:
            return
        self.paused = True
        self._pause_event.clear()
        if self.on_update:
            self.on_update()

    def resume(self):
        if not self.paused:
            return
        self.paused = False
        self._pause_event.set()
        if self.on_update:
            self.on_update()

    def stop(self):
        self._stop_event.set()
        self._pause_event.set()
        if self.on_update:
            self.on_update()

    def _worker(self):
        try:
            while True:
                next_task = None
                for t in self.tasks:
                    if t["status"] == "pending":
                        next_task = t
                        break

                if not next_task:
                    if self._phase == 1:
                        self._phase = 2
                        self._build_phase2()
                        if self.on_update:
                            self.on_update()
                        continue
                    break

                if self._stop_event.is_set():
                    break
                self._pause_event.wait()
                if self._stop_event.is_set():
                    break

                next_task["status"] = "running"
                self.current = next_task
                if self.on_update:
                    self.on_update()

                try:
                    self._execute(next_task)
                    next_task["status"] = "done"
                except Exception as e:
                    next_task["status"] = "failed"
                    next_task["error"] = str(e)
                    self.log(f"✗ {next_task['label']}: {e}")

                if self.on_update:
                    self.on_update()
        finally:
            self.running = False
            self.paused = False
            self.current = None
            if self.on_update:
                self.on_update()

    def _execute(self, task):
        kind = task["kind"]
        user_name = task["user"]
        if kind == "profile_discover":
            discover_profile_for_source(self.cfg, user_name, task["src_id"], self.log)
        elif kind == "source_sync":
            sync_single_source(self.cfg, user_name, task["src_id"], self.log)
        elif kind == "rebuild_playlists":
            rebuild_playlists_for_user(self.cfg, user_name, self.log)
        elif kind == "jellyfin_sync":
            sync_user_jellyfin(self.cfg, user_name, self.log)


# ============================================================
# CLI sync
# ============================================================
def run_sync_cli(user_names=None):
    ensure_tools(log=print)
    cfg = Config()
    q = Queue(cfg, log=print)
    q.start(user_names)
    while q.running:
        time.sleep(0.3)
    done = sum(1 for t in q.tasks if t["status"] == "done")
    failed = sum(1 for t in q.tasks if t["status"] == "failed")
    print(f"\n✓ Fertig: {done} done / {failed} failed")
    return 0


# ============================================================
# GUI
# ============================================================
def run_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog, simpledialog

    # Config + Tools vor GUI-Start
    ensure_config()
    ensure_executable()

    # Tool-Check mit Dialog
    missing_pip, missing_apt = tools_missing()
    if missing_pip or missing_apt:
        tmp_root = tk.Tk()
        tmp_root.withdraw()
        msg = "Fehlende Tools:\n"
        if missing_pip:
            msg += f"  pip: {', '.join(missing_pip)}\n"
        if missing_apt:
            msg += f"  apt: {', '.join(missing_apt)}\n"
        msg += "\nJetzt automatisch installieren?"
        if messagebox.askyesno("Tools installieren", msg):
            # Install-Dialog
            dlg = tk.Toplevel(tmp_root)
            dlg.title("Tools installieren")
            dlg.geometry("520x320")
            dlg.transient(tmp_root)
            dlg.grab_set()
            ttk.Label(dlg, text="Installiere Tools…",
                      font=("Segoe UI", 12, "bold")).pack(pady=(16, 8))
            log_text = tk.Text(dlg, height=12, font=("Consolas", 8),
                               bg="#0F172A", fg="#E2E8F0", state="disabled")
            log_text.pack(fill="both", expand=True, padx=20, pady=(0, 12))

            def log_to_dlg(m):
                def _do():
                    log_text.configure(state="normal")
                    log_text.insert("end", m + "\n")
                    log_text.see("end")
                    log_text.configure(state="disabled")
                tmp_root.after(0, _do)

            def worker():
                try:
                    ensure_tools(log=log_to_dlg)
                except Exception as e:
                    log_to_dlg(f"✗ {e}")
                tmp_root.after(0, dlg.destroy)

            threading.Thread(target=worker, daemon=True).start()
            tmp_root.wait_window(dlg)
        tmp_root.destroy()

    cfg = Config()
    root = tk.Tk()
    root.title(f"{APP} {VERSION}")
    root.geometry("1280x820")
    root.configure(bg=BJ)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(".", font=("Segoe UI", 9), background=BJ)
    style.configure("TFrame", background=BJ)
    style.configure("TLabel", background=BJ)
    style.configure("TButton", padding=(10, 6))
    style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"),
                    background=AC, foreground="white")
    style.map("Accent.TButton", background=[("active", "#0F766E")])
    style.configure("H1.TLabel", font=("Segoe UI", 16, "bold"))
    style.configure("Bold.TLabel", font=("Segoe UI", 9, "bold"))
    style.configure("Muted.TLabel", foreground="#64748B")
    style.configure("Treeview", rowheight=26)

    # ===== Sidebar =====
    side = tk.Frame(root, bg=BD, width=200)
    side.pack(side="left", fill="y")
    side.pack_propagate(False)
    tk.Label(side, text="🎵", bg=BD, fg="#2DD4BF",
             font=("Segoe UI Emoji", 24)).pack(pady=(24, 4))
    tk.Label(side, text=APP, bg=BD, fg="#FFFFFF",
             font=("Segoe UI", 15, "bold")).pack()
    tk.Label(side, text=f"v{VERSION}", bg=BD, fg="#64748B",
             font=("Segoe UI", 8)).pack(pady=(2, 24))

    nav_items = {}
    view_container = tk.Frame(root, bg=BJ)
    view_container.pack(side="left", fill="both", expand=True)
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
        for k, f in nav_items.items():
            color = "#1E293B" if k == name else BD
            f.configure(bg=color)
            for w in f.winfo_children():
                w.configure(bg=color)

    def make_nav(key, icon, label):
        f = tk.Frame(side, bg=BD, cursor="hand2")
        f.pack(fill="x", padx=10, pady=2)
        il = tk.Label(f, text=icon, bg=BD, fg="#94A3B8",
                      font=("Segoe UI Emoji", 12))
        il.pack(side="left", padx=(10, 10), pady=10)
        tl = tk.Label(f, text=label, bg=BD, fg="#CBD5E1",
                      font=("Segoe UI", 10), anchor="w")
        tl.pack(side="left", fill="x", expand=True, pady=10)

        def on_click(e):
            show_view(key)

        def on_hover(e):
            if current_view["name"] != key:
                for w in (f, il, tl):
                    w.configure(bg="#1E293B")

        def on_leave(e):
            if current_view["name"] != key:
                for w in (f, il, tl):
                    w.configure(bg=BD)

        for w in (f, il, tl):
            w.bind("<Button-1>", on_click)
            w.bind("<Enter>", on_hover)
            w.bind("<Leave>", on_leave)
        nav_items[key] = f

    make_nav("users", "👤", "Nutzer")
    make_nav("queue", "📋", "Queue")
    make_nav("jellyfin", "🎬", "Jellyfin")

    # ============================================================
    # QUEUE INSTANCE
    # ============================================================
    queue = Queue(cfg, log=print)

    # ============================================================
    # VIEW: NUTZER
    # ============================================================
    f_users = ttk.Frame(view_container, padding=20)
    views["users"] = f_users
    ttk.Label(f_users, text="Nutzer", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_users,
              text="Nutzer verwalten — Pfade, Verhalten, Credentials, Jellyfin-Link, Quellen.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    ub = ttk.Frame(f_users)
    ub.pack(fill="both", expand=True)

    ul = ttk.Frame(ub)
    ul.pack(side="left", fill="y", padx=(0, 20))
    ttk.Label(ul, text="Alle Nutzer", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    users_tree = ttk.Treeview(ul, columns=("name",), show="headings",
                              height=22, selectmode="browse")
    users_tree.heading("name", text="Name")
    users_tree.column("name", width=180)
    users_tree.pack(fill="y", expand=True)
    btn_add_user = ttk.Button(ul, text="➕ Nutzer hinzufügen",
                              style="Accent.TButton")
    btn_add_user.pack(fill="x", pady=(10, 0))
    btn_rm_user = ttk.Button(ul, text="🗑 Entfernen")
    btn_rm_user.pack(fill="x", pady=(6, 0))

    ur = ttk.Frame(ub)
    ur.pack(side="left", fill="both", expand=True)
    current_user = {"name": None}

    def clear_ur():
        for w in ur.winfo_children():
            w.destroy()

    def build_user_details(name):
        clear_ur()
        user = cfg.get(name)
        if not user:
            ttk.Label(ur, text="Kein Nutzer ausgewählt.",
                      style="Muted.TLabel").pack(pady=40)
            return

        hdr = ttk.Frame(ur)
        hdr.pack(fill="x", pady=(0, 12))
        ttk.Label(hdr, text=name, style="H1.TLabel").pack(side="left")
        btn_sync_u = ttk.Button(hdr, text="▶ Diesen Nutzer syncen")
        btn_sync_u.pack(side="right")

        def sync_this():
            if queue.running:
                messagebox.showinfo("Info", "Queue läuft bereits.")
                return
            queue.start([name])
            show_view("queue")

        btn_sync_u.configure(command=sync_this)

        # Paths
        pf = ttk.LabelFrame(ur, text="Ordner", padding=12)
        pf.pack(fill="x", pady=(0, 10))
        mv = tk.StringVar(value=user.get("music_root", ""))
        pv = tk.StringVar(value=user.get("playlist_root", ""))

        r = ttk.Frame(pf)
        r.pack(fill="x", pady=(0, 6))
        ttk.Label(r, text="Music Root:", width=14).pack(side="left")
        ttk.Entry(r, textvariable=mv).pack(side="left", fill="x", expand=True)

        def pick_m():
            d = filedialog.askdirectory(initialdir=mv.get() or ".")
            if d:
                mv.set(d)
        ttk.Button(r, text="📂", width=3, command=pick_m).pack(side="left", padx=(4, 0))

        r = ttk.Frame(pf)
        r.pack(fill="x")
        ttk.Label(r, text="Playlist Root:", width=14).pack(side="left")
        ttk.Entry(r, textvariable=pv).pack(side="left", fill="x", expand=True)

        def pick_p():
            d = filedialog.askdirectory(initialdir=pv.get() or ".")
            if d:
                pv.set(d)
        ttk.Button(r, text="📂", width=3, command=pick_p).pack(side="left", padx=(4, 0))

        ttk.Label(pf, text="Songs werden nach <artist>/<album>/<track>. <title> sortiert.",
                  style="Muted.TLabel").pack(anchor="w", pady=(6, 8))

        def save_paths():
            mr, pr = mv.get().strip(), pv.get().strip()
            if not mr or not pr:
                messagebox.showerror("Fehler", "Beide Pfade erforderlich.")
                return
            user["music_root"] = mr
            user["playlist_root"] = pr
            cfg.save()
            messagebox.showinfo("Gespeichert", "Ordner gespeichert.")

        ttk.Button(pf, text="💾 Speichern", command=save_paths).pack(anchor="e")

        # Deleted behavior
        df = ttk.LabelFrame(ur, text="Verhalten bei entfernten Songs", padding=12)
        df.pack(fill="x", pady=(0, 10))
        da = tk.StringVar(value=user.get("deleted_action", "keep_as_local"))
        dt = tk.StringVar(value=user.get("deleted_target", ""))

        ttk.Label(df, text="Wenn ein Song aus einer Quelle verschwindet:").pack(anchor="w", pady=(0, 6))
        ttk.Radiobutton(df, text="Bleibt lokal (in _lokal.m3u8)",
                        variable=da, value="keep_as_local").pack(anchor="w")
        ttk.Radiobutton(df, text="Verschieben zu Ziel-Ordner",
                        variable=da, value="move").pack(anchor="w", pady=(4, 0))
        ttk.Radiobutton(df, text="Löschen", variable=da, value="delete").pack(anchor="w", pady=(4, 0))

        r = ttk.Frame(df)
        r.pack(fill="x", pady=(8, 0))
        ttk.Label(r, text="Ziel-Ordner (für 'move'):", width=22).pack(side="left")
        ttk.Entry(r, textvariable=dt).pack(side="left", fill="x", expand=True)

        def pick_t():
            d = filedialog.askdirectory(initialdir=dt.get() or ".")
            if d:
                dt.set(d)
        ttk.Button(r, text="📂", width=3, command=pick_t).pack(side="left", padx=(4, 0))

        def save_del():
            act = da.get()
            if act == "move" and not dt.get().strip():
                messagebox.showerror("Fehler", "Bei 'move' muss Ziel-Ordner gesetzt sein.")
                return
            user["deleted_action"] = act
            user["deleted_target"] = dt.get().strip()
            cfg.save()
            messagebox.showinfo("Gespeichert", "Verhalten gespeichert.")

        ttk.Button(df, text="💾 Speichern", command=save_del).pack(anchor="e", pady=(8, 0))

        # Credentials
        cf = ttk.LabelFrame(ur, text="Credentials", padding=12)
        cf.pack(fill="x", pady=(0, 10))

        ttk.Label(cf, text="Spotify Cookies (Netscape-Format):").pack(anchor="w")
        ct = tk.Text(cf, height=3, font=("Consolas", 8))
        ct.pack(fill="x", pady=(2, 8))
        ct.insert("1.0", user.get("spotify_cookies", ""))

        ttk.Label(cf, text="Apple Music Token:").pack(anchor="w")
        av = tk.StringVar(value=user.get("apple_token", ""))
        ttk.Entry(cf, textvariable=av, show="*").pack(fill="x", pady=(2, 0))

        def save_creds():
            user["spotify_cookies"] = ct.get("1.0", "end-1c").strip()
            user["apple_token"] = av.get().strip()
            cfg.save()
            messagebox.showinfo("Gespeichert", "Credentials gespeichert.")

        ttk.Button(cf, text="💾 Speichern", command=save_creds).pack(anchor="e", pady=(8, 0))

        # Jellyfin
        jf = ttk.LabelFrame(ur, text="Jellyfin-Zuordnung", padding=12)
        jf.pack(fill="x", pady=(0, 10))

        jf_users = ["— keiner —"]
        if cfg.jellyfin_enabled():
            try:
                c = JellyfinClient(cfg.data["jellyfin_url"], cfg.data["jellyfin_api_key"])
                jf_users += [u["Name"] for u in c.list_users()]
            except Exception as e:
                log_anywhere(f"⚠ Jellyfin: {e}")

        ju = tk.StringVar(value=user.get("jellyfin_user") or "— keiner —")

        if cfg.jellyfin_enabled():
            ttk.Label(jf, text="Welcher Jellyfin-User?").pack(anchor="w", pady=(0, 6))
            ttk.Combobox(jf, textvariable=ju, values=jf_users,
                         state="readonly").pack(fill="x")
            ttk.Label(jf, text="Leer = kein Jellyfin-Sync für diesen Nutzer.",
                      style="Muted.TLabel").pack(anchor="w", pady=(4, 8))

            def save_jfu():
                val = ju.get()
                user["jellyfin_user"] = "" if val == "— keiner —" else val
                cfg.save()
                messagebox.showinfo("Gespeichert", "Jellyfin-Zuordnung gespeichert.")

            ttk.Button(jf, text="💾 Speichern", command=save_jfu).pack(anchor="e")
        else:
            ttk.Label(jf, text="Jellyfin-Server nicht konfiguriert (Tab 'Jellyfin').",
                      style="Muted.TLabel").pack(anchor="w")

        # Sources
        sf = ttk.LabelFrame(ur, text="Quellen", padding=12)
        sf.pack(fill="both", expand=True)

        cols = ("service", "type", "label", "status")
        stree = ttk.Treeview(sf, columns=cols, show="headings",
                             height=8, selectmode="browse")
        for c, h, w in [("service", "Service", 100), ("type", "Typ", 100),
                        ("label", "Name", 260), ("status", "Status", 80)]:
            stree.heading(c, text=h)
            stree.column(c, width=w, anchor="w")
        stree.pack(fill="both", expand=True)

        def refresh_src():
            stree.delete(*stree.get_children())
            for s in user["sources"]:
                svc = SERVICES.get(s["service"], s["service"])
                status = "auto" if s.get("from_profile") else "manuell"
                stree.insert("", "end", iid=s["id"],
                             values=(svc, s["type"], s["label"], status))

        def sel_src():
            sel = stree.selection()
            if not sel:
                return None
            return next((s for s in user["sources"] if s["id"] == sel[0]), None)

        def add_pl():
            url = simpledialog.askstring("Playlist", "URL:", parent=root)
            if not url:
                return
            svc = detect_service(url)
            if not svc:
                messagebox.showerror("Fehler", "Service nicht erkannt.")
                return
            label = simpledialog.askstring("Playlist", "Name:",
                initialvalue=f"{svc.title()}-Playlist") or f"{svc.title()}-Playlist"
            user["sources"].append(new_source("playlist", svc, label, url))
            cfg.save()
            refresh_src()

        def add_prof():
            url = simpledialog.askstring("Profil",
                "Profil-URL (z.B. https://open.spotify.com/user/NAME):", parent=root)
            if not url:
                return
            svc = detect_service(url)
            if not svc:
                messagebox.showerror("Fehler", "Service nicht erkannt.")
                return
            label = simpledialog.askstring("Profil", "Name:",
                initialvalue=f"{svc.title()} Profil") or f"{svc.title()} Profil"
            user["sources"].append(new_source("profile", svc, label, url))
            cfg.save()
            refresh_src()

        def add_med():
            svc = simpledialog.askstring("Mediathek", "Service (spotify/apple):",
                initialvalue="spotify")
            if svc not in ("spotify", "apple"):
                return
            label = simpledialog.askstring("Mediathek", "Name:",
                initialvalue="Mediathek") or "Mediathek"
            user["sources"].append(new_source("mediathek", svc, label, ""))
            cfg.save()
            refresh_src()

        def rm_src():
            s = sel_src()
            if not s:
                return
            if not messagebox.askyesno("Löschen", f"'{s['label']}' entfernen?"):
                return
            user["sources"] = [x for x in user["sources"] if x["id"] != s["id"]]
            cfg.save()
            refresh_src()

        br = ttk.Frame(sf)
        br.pack(fill="x", pady=(8, 0))
        ttk.Button(br, text="➕ Playlist", command=add_pl).pack(side="left")
        ttk.Button(br, text="➕ Profil", command=add_prof).pack(side="left", padx=(6, 0))
        ttk.Button(br, text="➕ Mediathek", command=add_med).pack(side="left", padx=(6, 0))
        ttk.Button(br, text="🗑 Entfernen", command=rm_src).pack(side="right")

        refresh_src()

    def refresh_users():
        users_tree.delete(*users_tree.get_children())
        for name in cfg.users:
            users_tree.insert("", "end", iid=name, values=(name,))
        if cfg.users:
            if current_user["name"] not in cfg.users:
                current_user["name"] = list(cfg.users.keys())[0]
            try:
                users_tree.selection_set(current_user["name"])
            except tk.TclError:
                pass
            build_user_details(current_user["name"])
        else:
            current_user["name"] = None
            clear_ur()
            ttk.Label(ur, text="Kein Nutzer — klicke '➕ Nutzer hinzufügen'.",
                      style="Muted.TLabel").pack(pady=40)

    def on_user_sel(e=None):
        sel = users_tree.selection()
        if not sel:
            return
        current_user["name"] = sel[0]
        build_user_details(sel[0])

    users_tree.bind("<<TreeviewSelect>>", on_user_sel)

    def add_user_dialog():
        dlg = tk.Toplevel(root)
        dlg.title("Neuer Nutzer")
        dlg.geometry("560x780")
        dlg.configure(bg=BJ)
        dlg.transient(root)
        dlg.grab_set()

        ttk.Label(dlg, text="Neuer Nutzer",
                  font=("Segoe UI", 14, "bold")).pack(pady=(20, 4))
        ttk.Label(dlg, text="Name, Ordner, Verhalten und optional Jellyfin.",
                  style="Muted.TLabel").pack(pady=(0, 16))

        body = ttk.Frame(dlg)
        body.pack(fill="both", expand=True, padx=20)

        f = ttk.Frame(body)
        f.pack(fill="x", pady=(0, 8))
        ttk.Label(f, text="Name:", width=16).pack(side="left")
        name_var = tk.StringVar()
        ttk.Entry(f, textvariable=name_var).pack(side="left", fill="x", expand=True)

        f = ttk.Frame(body)
        f.pack(fill="x", pady=(0, 8))
        ttk.Label(f, text="Music Root:", width=16).pack(side="left")
        music_var = tk.StringVar(value=str(SCRIPT_DIR / "music"))
        ttk.Entry(f, textvariable=music_var).pack(side="left", fill="x", expand=True)

        def pm():
            d = filedialog.askdirectory(parent=dlg)
            if d:
                music_var.set(d)
        ttk.Button(f, text="📂", width=3, command=pm).pack(side="left", padx=(4, 0))

        f = ttk.Frame(body)
        f.pack(fill="x", pady=(0, 8))
        ttk.Label(f, text="Playlist Root:", width=16).pack(side="left")
        playlist_var = tk.StringVar(value=str(SCRIPT_DIR / "playlists"))
        ttk.Entry(f, textvariable=playlist_var).pack(side="left", fill="x", expand=True)

        def pp():
            d = filedialog.askdirectory(parent=dlg)
            if d:
                playlist_var.set(d)
        ttk.Button(f, text="📂", width=3, command=pp).pack(side="left", padx=(4, 0))

        # Deleted behavior
        df = ttk.LabelFrame(body, text="Verhalten bei entfernten Songs", padding=10)
        df.pack(fill="x", pady=(12, 8))
        da = tk.StringVar(value="keep_as_local")
        dt = tk.StringVar()

        ttk.Radiobutton(df, text="Bleibt lokal (in _lokal.m3u8)",
                        variable=da, value="keep_as_local").pack(anchor="w")
        ttk.Radiobutton(df, text="Verschieben zu Ziel-Ordner",
                        variable=da, value="move").pack(anchor="w", pady=(4, 0))
        ttk.Radiobutton(df, text="Löschen", variable=da, value="delete").pack(anchor="w", pady=(4, 0))

        f = ttk.Frame(df)
        f.pack(fill="x", pady=(8, 0))
        ttk.Label(f, text="Ziel-Ordner (für 'move'):", width=22).pack(side="left")
        ttk.Entry(f, textvariable=dt).pack(side="left", fill="x", expand=True)

        def pt():
            d = filedialog.askdirectory(parent=dlg)
            if d:
                dt.set(d)
        ttk.Button(f, text="📂", width=3, command=pt).pack(side="left", padx=(4, 0))

        # Jellyfin
        jf = ttk.LabelFrame(body, text="Jellyfin (optional)", padding=10)
        jf.pack(fill="x", pady=(8, 8))

        jf_url_var = tk.StringVar(value=cfg.data.get("jellyfin_url", ""))
        jf_key_var = tk.StringVar(value=cfg.data.get("jellyfin_api_key", ""))
        jf_user_var = tk.StringVar(value="— keiner —")
        jf_status_lbl = ttk.Label(jf, text="", style="Muted.TLabel")
        jf_user_cb = {"cb": None}

        if cfg.jellyfin_enabled():
            try:
                c = JellyfinClient(cfg.data["jellyfin_url"], cfg.data["jellyfin_api_key"])
                names = [u["Name"] for u in c.list_users()]
            except Exception as e:
                names = []
                jf_status_lbl.config(text=f"⚠ Server: {e}")
            ttk.Label(jf, text="Jellyfin-User:").pack(anchor="w")
            cb = ttk.Combobox(jf, textvariable=jf_user_var,
                              values=["— keiner —"] + names, state="readonly")
            cb.pack(fill="x", pady=(2, 4))
            jf_user_cb["cb"] = cb
            ttk.Label(jf, text="Leer = lokaler Nutzer ohne Jellyfin-Sync.",
                      style="Muted.TLabel").pack(anchor="w")
            jf_status_lbl.pack(anchor="w", pady=(4, 0))
        else:
            ttk.Label(jf,
                      text="Server nicht konfiguriert. Für Jellyfin-Sync jetzt eintragen:",
                      style="Muted.TLabel").pack(anchor="w", pady=(0, 6))

            f = ttk.Frame(jf)
            f.pack(fill="x", pady=(0, 4))
            ttk.Label(f, text="Server URL:", width=12).pack(side="left")
            ttk.Entry(f, textvariable=jf_url_var).pack(side="left", fill="x", expand=True)

            f = ttk.Frame(jf)
            f.pack(fill="x", pady=(0, 4))
            ttk.Label(f, text="API Key:", width=12).pack(side="left")
            ttk.Entry(f, textvariable=jf_key_var, show="*").pack(side="left", fill="x", expand=True)

            f = ttk.Frame(jf)
            f.pack(fill="x", pady=(4, 0))

            def test_jf():
                url = jf_url_var.get().strip()
                key = jf_key_var.get().strip()
                if not url or not key:
                    jf_status_lbl.config(text="Server + Key eingeben")
                    return
                try:
                    c = JellyfinClient(url, key)
                    names = [u["Name"] for u in c.list_users()]
                    jf_status_lbl.config(text=f"✓ {len(names)} User: {', '.join(names[:6])}")
                    cfg.data["jellyfin_url"] = url
                    cfg.data["jellyfin_api_key"] = key
                    cfg.save()
                    if jf_user_cb["cb"] is None:
                        ttk.Label(jf, text="Jellyfin-User:").pack(anchor="w", pady=(8, 0))
                        cb = ttk.Combobox(jf, textvariable=jf_user_var,
                                          values=["— keiner —"] + names,
                                          state="readonly")
                        cb.pack(fill="x", pady=(2, 0))
                        jf_user_cb["cb"] = cb
                    else:
                        jf_user_cb["cb"]["values"] = ["— keiner —"] + names
                except Exception as e:
                    jf_status_lbl.config(text=f"✗ {e}")

            ttk.Button(f, text="🔄 Testen", command=test_jf).pack(side="left")
            jf_status_lbl.pack(anchor="w", pady=(6, 0))

        footer = ttk.Frame(dlg)
        footer.pack(fill="x", padx=20, pady=(16, 20))

        result = {"ok": False, "name": None}

        def finish():
            name = name_var.get().strip()
            if not name:
                messagebox.showinfo("Info", "Name eingeben.", parent=dlg)
                return
            if name in cfg.users:
                messagebox.showinfo("Info", f"'{name}' existiert bereits.", parent=dlg)
                return
            mr = music_var.get().strip()
            pr = playlist_var.get().strip()
            if not mr or not pr:
                messagebox.showerror("Fehler", "Beide Pfade erforderlich.", parent=dlg)
                return
            act = da.get()
            tgt = dt.get().strip()
            if act == "move" and not tgt:
                messagebox.showerror("Fehler",
                    "Bei 'move' muss ein Ziel-Ordner angegeben sein.", parent=dlg)
                return

            # Jellyfin
            if not cfg.jellyfin_enabled():
                u_url = jf_url_var.get().strip()
                u_key = jf_key_var.get().strip()
                if u_url and u_key:
                    cfg.data["jellyfin_url"] = u_url
                    cfg.data["jellyfin_api_key"] = u_key
                    cfg.save()

            jf_user = ""
            val = jf_user_var.get()
            if val and val != "— keiner —":
                jf_user = val

            cfg.add_user(name, mr, pr, act, tgt, jf_user)
            result["ok"] = True
            result["name"] = name
            dlg.destroy()

        ttk.Button(footer, text="Abbrechen", command=dlg.destroy).pack(side="right")
        ttk.Button(footer, text="Nutzer hinzufügen", style="Accent.TButton",
                   command=finish).pack(side="right", padx=(0, 6))

        root.wait_window(dlg)
        if result["ok"]:
            current_user["name"] = result["name"]
            refresh_users()

    btn_add_user.configure(command=add_user_dialog)

    def rm_user():
        sel = users_tree.selection()
        if not sel:
            return
        name = sel[0]
        if not messagebox.askyesno("Löschen",
            f"Nutzer '{name}' entfernen?\n(Ordner bleiben erhalten)"):
            return
        cfg.remove_user(name)
        current_user["name"] = None
        refresh_users()

    btn_rm_user.configure(command=rm_user)

    # ============================================================
    # VIEW: QUEUE
    # ============================================================
    f_q = ttk.Frame(view_container, padding=20)
    views["queue"] = f_q

    ttk.Label(f_q, text="Queue", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_q,
              text="Tasks werden aus dem aktuellen Stand abgeleitet. Start führt sie aus.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    q_bar = ttk.Frame(f_q)
    q_bar.pack(fill="x", pady=(0, 12))
    btn_q_update = ttk.Button(q_bar, text="🔄 Update")
    btn_q_update.pack(side="left")
    btn_q_start = ttk.Button(q_bar, text="▶ Start", style="Accent.TButton")
    btn_q_start.pack(side="left", padx=(6, 0))
    btn_q_pause = ttk.Button(q_bar, text="⏸ Pause", state="disabled")
    btn_q_pause.pack(side="left", padx=(6, 0))
    btn_q_stop = ttk.Button(q_bar, text="⏹ Stop", state="disabled")
    btn_q_stop.pack(side="left", padx=(6, 0))
    status_lbl = ttk.Label(q_bar, text="Bereit", style="Muted.TLabel")
    status_lbl.pack(side="left", padx=(14, 0))

    cron_frame = ttk.Frame(q_bar)
    cron_frame.pack(side="right")
    cron_lbl = ttk.Label(cron_frame, text="", style="Muted.TLabel")
    cron_lbl.pack(side="left", padx=(0, 8))
    btn_cron = ttk.Button(cron_frame, text="⏰ Cron")
    btn_cron.pack(side="left")

    q_frame = ttk.LabelFrame(f_q, text="Tasks", padding=8)
    q_frame.pack(fill="both", expand=True, pady=(0, 10))
    q_tree = ttk.Treeview(q_frame, columns=("status", "label"),
                          show="headings", height=10)
    q_tree.heading("status", text="Status")
    q_tree.column("status", width=100, anchor="w")
    q_tree.heading("label", text="Todo")
    q_tree.column("label", width=700, anchor="w")
    q_tree.pack(fill="both", expand=True)

    log_frame = ttk.LabelFrame(f_q, text="Log", padding=8)
    log_frame.pack(fill="x")
    log_text = tk.Text(log_frame, height=8, font=("Consolas", 8),
                       bg=BD, fg="#E2E8F0", state="disabled")
    log_text.pack(fill="x")

    def log_append(msg):
        def _do():
            log_text.configure(state="normal")
            log_text.insert("end", msg + "\n")
            log_text.see("end")
            log_text.configure(state="disabled")
        root.after(0, _do)

    def log_anywhere(msg):
        log_append(msg)

    queue.log = log_append

    def refresh_queue():
        def _do():
            q_tree.delete(*q_tree.get_children())
            if not queue.tasks:
                preview = queue.build_preview()
                if not preview:
                    q_tree.insert("", "end", iid="empty",
                                  values=("✓", "Keine Quellen — nichts zu tun"))
                else:
                    for i, t in enumerate(preview):
                        q_tree.insert("", "end", iid=f"p_{i}",
                                      values=("⏳ pending", t["label"]))
            else:
                for i, t in enumerate(queue.tasks):
                    icon = {"pending": "⏳", "running": "▶",
                            "done": "✓", "failed": "✗"}.get(t["status"], "?")
                    q_tree.insert("", "end", iid=f"t_{i}",
                                  values=(f"{icon} {t['status']}", t["label"]))

            if queue.running:
                btn_q_update.configure(state="disabled")
                btn_q_start.configure(state="disabled", text="▶ Läuft…")
                if queue.paused:
                    btn_q_pause.configure(text="▶ Resume", state="normal",
                                          command=queue.resume)
                else:
                    btn_q_pause.configure(text="⏸ Pause", state="normal",
                                          command=queue.pause)
                btn_q_stop.configure(state="normal")
                status_lbl.configure(text="⏳ Läuft…")
            else:
                btn_q_update.configure(state="normal")
                btn_q_start.configure(state="normal", text="▶ Start")
                btn_q_pause.configure(state="disabled", text="⏸ Pause")
                btn_q_stop.configure(state="disabled")
                if queue.tasks and all(t["status"] in ("done", "failed") for t in queue.tasks):
                    done = sum(1 for t in queue.tasks if t["status"] == "done")
                    failed = sum(1 for t in queue.tasks if t["status"] == "failed")
                    status_lbl.configure(text=f"Fertig: {done} ✓ / {failed} ✗")
                else:
                    status_lbl.configure(text="Bereit")
        root.after(0, _do)

    queue.on_update = refresh_queue

    def on_q_update():
        log_append("🔄 Queue neu berechnen…")
        queue.tasks = queue.build_preview()
        log_append(f"   {len(queue.tasks)} Task(s)")
        refresh_queue()

    btn_q_update.configure(command=on_q_update)

    def on_q_start():
        log_append("▶ Queue starten…")
        queue.start()

    btn_q_start.configure(command=on_q_start)

    def on_q_stop():
        log_append("⏹ Queue stoppen…")
        queue.stop()

    btn_q_stop.configure(command=on_q_stop)

    def refresh_cron():
        installed, minutes = cron_status()
        if installed:
            cron_lbl.configure(text=f"Cron: alle {minutes} Min aktiv")
        else:
            cron_lbl.configure(text="Cron: inaktiv")

    def toggle_cron():
        installed, _ = cron_status()
        if installed:
            if messagebox.askyesno("Cron", "Cronjob entfernen?"):
                cron_remove(log_append)
                refresh_cron()
        else:
            mins = simpledialog.askinteger("Cron", "Intervall (Minuten):",
                                           initialvalue=5, minvalue=1, maxvalue=1440)
            if mins:
                cron_install(mins, log_append)
                refresh_cron()

    btn_cron.configure(command=toggle_cron)

    # ============================================================
    # VIEW: JELLYFIN
    # ============================================================
    f_jf = ttk.Frame(view_container, padding=20)
    views["jellyfin"] = f_jf

    ttk.Label(f_jf, text="Jellyfin", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_jf,
              text="Server-Konfiguration für Playlist-Mirror (delta-basiert, user-first).",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    jf_box = ttk.LabelFrame(f_jf, text="Server", padding=12)
    jf_box.pack(fill="x", pady=(0, 12))

    jf_url_var = tk.StringVar(value=cfg.data.get("jellyfin_url", ""))
    jf_key_var = tk.StringVar(value=cfg.data.get("jellyfin_api_key", ""))

    r = ttk.Frame(jf_box)
    r.pack(fill="x", pady=(0, 6))
    ttk.Label(r, text="Server URL:", width=14).pack(side="left")
    ttk.Entry(r, textvariable=jf_url_var).pack(side="left", fill="x", expand=True)

    r = ttk.Frame(jf_box)
    r.pack(fill="x", pady=(0, 6))
    ttk.Label(r, text="API Key:", width=14).pack(side="left")
    ttk.Entry(r, textvariable=jf_key_var, show="*").pack(side="left", fill="x", expand=True)

    jf_status = ttk.Label(jf_box, text="", style="Muted.TLabel")
    jf_status.pack(anchor="w", pady=(4, 0))

    def test_jf():
        url = jf_url_var.get().strip()
        key = jf_key_var.get().strip()
        if not url or not key:
            jf_status.configure(text="Server + Key eingeben")
            return
        try:
            c = JellyfinClient(url, key)
            users = c.list_users()
            jf_status.configure(
                text=f"✓ Verbunden — {len(users)} User: {', '.join(u['Name'] for u in users[:6])}")
        except Exception as e:
            jf_status.configure(text=f"✗ {e}")

    def save_jf():
        cfg.data["jellyfin_url"] = jf_url_var.get().strip()
        cfg.data["jellyfin_api_key"] = jf_key_var.get().strip()
        cfg.save()
        messagebox.showinfo("Gespeichert",
            "Jellyfin-Konfiguration gespeichert.\n"
            "Jetzt Nutzern im Tab 'Nutzer' Jellyfin-User zuordnen.")

    btn_row = ttk.Frame(jf_box)
    btn_row.pack(fill="x", pady=(8, 0))
    ttk.Button(btn_row, text="💾 Speichern", command=save_jf).pack(side="left")
    ttk.Button(btn_row, text="🔄 Verbindung testen",
               command=test_jf).pack(side="left", padx=(6, 0))

    jf_info = ttk.LabelFrame(f_jf, text="So funktioniert's", padding=12)
    jf_info.pack(fill="x")
    ttk.Label(jf_info,
        text="• Jeder lokale M3U8 wird in eine gleichnamige Jellyfin-Playlist gespiegelt.\n"
             "• Beim ersten Sync: Playlist neu anlegen (is_public=False).\n"
             "• Bei Änderungen: nur neue Titel hinzufügen / entfernte Titel entfernen.\n"
             "• User-Aktionen (umbenennen, löschen, public machen) werden respektiert —\n"
             "  wir legen dann neu an oder machen nichts.\n"
             "• Jellyfin-User-Zuordnung erfolgt pro Vaultune-Nutzer (Tab 'Nutzer').",
        justify="left").pack(anchor="w")

    # ============================================================
    # INITIAL
    # ============================================================
    ensure_config()
    refresh_users()
    refresh_cron()
    refresh_queue()
    show_view("users")

    root.protocol("WM_DELETE_WINDOW", lambda: root.destroy())
    root.mainloop()


# ============================================================
# CLI Main
# ============================================================
def main():
    if len(sys.argv) == 1:
        return run_gui()

    args = sys.argv[1:]

    if args[0] == "--sync":
        users = args[1:] if len(args) > 1 else None
        return run_sync_cli(users)

    if args[0] == "--cron":
        return run_sync_cli(None)

    if args[0] == "--update":
        cfg = Config()
        users = args[1:] if len(args) > 1 else None
        q = Queue(cfg, log=print)
        tasks = q.build_preview(users)
        print(f"Queue: {len(tasks)} Task(s)")
        for i, t in enumerate(tasks, 1):
            print(f"  {i}. {t['label']}")
        return 0

    if args[0] == "--list-users":
        cfg = Config()
        if not cfg.users:
            print("(keine Nutzer)")
            return 0
        for name, u in cfg.users.items():
            jf = u.get("jellyfin_user") or "—"
            print(f"- {name}: music={u['music_root']}, "
                  f"playlists={u['playlist_root']}, "
                  f"sources={len(u.get('sources', []))}, jellyfin={jf}")
        return 0

    if args[0] == "--cron-install":
        if len(args) < 2:
            print("Verwendung: --cron-install <minuten>")
            return 1
        try:
            mins = int(args[1])
        except ValueError:
            print("Ungültige Minuten")
            return 1
        return 0 if cron_install(mins) else 1

    if args[0] == "--cron-remove":
        return 0 if cron_remove() else 1

    if args[0] == "--install-tools":
        ensure_tools(log=print)
        return 0

    if args[0] in ("--help", "-h"):
        print(__doc__)
        return 0

    print(f"Unbekanntes Argument: {args[0]}")
    print("Nutze --help")
    return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
