# Vaultune Bridge — Komplette Anleitung

Alles in einer Anleitung: Downtify-Container, Script, Systemd, Tools, Konfiguration. Kein cron nötig — Scheduler ist im Script.

---

## 0. Voraussetzungen installieren

```bash
sudo apt install -y picard libchromaprint-tools ffmpeg python3
```

Das Script braucht **kein** cron/systemd-Timer — der Scheduler läuft in-process.

Optional zum Testen:
```bash
which picard fpcalc ffmpeg python3
```
Alle drei müssen existieren.

---

## 1. Downtify in `docker-compose.yml`

In `/opt/jfms/docker-compose.yml` (oder `jellyfin-media-stack.yml`) die bestehende `downtify`-Sektion so anpassen:

```yaml
  downtify:
    image: ghcr.io/henriquesebastiao/downtify:latest
    container_name: downtify
    ports: ["127.0.0.1:8000:8000"]
    environment:
      TZ: "${TZ}"
      PUID: "${PUID}"
      PGID: "${PGID}"
    volumes:
      - "./data/downtify/downloads:/downloads"
      - "./data/downtify/data:/data"
    restart: unless-stopped
```

`docker compose up -d downtify`

**Auth**: Downtify hat User-Management standardmäßig aktiv. Beim ersten Öffnen von `http://127.0.0.1:8000` wirst du durch das Admin-Setup geführt.

---

## 2. Downtify-User + Download-Pfade

**Wichtig**: Jeder Downtify-User braucht seinen eigenen Download-Unterordner, sonst kann das Script nicht zuordnen.

In Downtify-Web-UI (`http://127.0.0.1:8000`):

1. Als Admin einloggen
2. **Users** → für jeden Nutzer (z.B. `florian`, `daniela`):
   - Username = **exakt** der Jellyfin-Username
   - **Download path** = `/downloads/<username>` (falls die Downtify-Version das pro User unterstützt)
3. Falls Downtify keinen per-User Download-Pfad hat: den globalen auf `/downloads` lassen und **nach dem Download** die Dateien manuell in `/downloads/<username>/<playlist>/` verschieben

**Ordnerstruktur die das Script erwartet:**
```
/opt/jfms/data/downtify/downloads/
  florian/                    ← Downtify-User = Jellyfin-User
    Chill Mix/                ← Playlist-Name
      01. track.mp3
      02. track.mp3
    Focus/
      01. track.mp3
  daniela/
    Workout/
      01. track.mp3
```

Nichts weiter konfigurieren — `florian` matcht automatisch Jellyfin-User `florian`.

---

## 3. Script installieren

```bash
sudo mkdir -p /opt/vaultune-bridge
sudo nano /opt/vaultune-bridge/vaultune-bridge.py
```

Kompletter Code (v3.0 — final, mit Picard, Custom-Pfaden, User-GUI):

```python
#!/usr/bin/env python3
"""
Vaultune Bridge v3 - Downtify → Picard → Jellyfin Sync (Multi-User)

Config:    /opt/vaultune-bridge/config.json
State DB:  /opt/vaultune-bridge/state.sqlite
Log:       /opt/vaultune-bridge/vaultune-bridge.log
Picard-Config: /opt/vaultune-bridge/picard/picard.ini

CLI:
  vaultune-bridge.py             Startet Web-GUI + Scheduler
  vaultune-bridge.py --once      Einmaliger Run (für cron/manuell)
  vaultune-bridge.py --show-queue  Zeigt ausstehende Playlists
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE_DIR = Path("/opt/vaultune-bridge")
CONFIG_FILE = BASE_DIR / "config.json"
DB_FILE = BASE_DIR / "state.sqlite"
LOG_FILE = BASE_DIR / "vaultune-bridge.log"
PICARD_DIR = BASE_DIR / "picard"

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac"}
PARTIAL_EXTS = {".part", ".tmp", ".crdownload", ".download"}
INTERNAL_SUBDIRS = {"_raw", "_picard"}

DEFAULT_CONFIG = {
    "jellyfin_url": "http://127.0.0.1:8096",
    "jellyfin_api_key": "",
    "downloads_dir": "/opt/jfms/data/downtify/downloads",
    "library_dir": "/mnt/media/vaultune/music",
    "user_folders": True,
    "default_user": "",
    "user_paths": {},
    "user_mappings": {},
    "stability_seconds": 180,
    "picard_enabled": True,
    "picard_preset": "Preset 2",
    "picard_timeout_base": 20,
    "picard_timeout_per_track": 3,
    "schedule_enabled": True,
    "schedule_interval_minutes": 5,
    "scan_timeout_seconds": 600,
    "delete_source_after": False,
    "web_bind": "127.0.0.1",
    "web_port": 8099,
}

RUN_LOCK = threading.Lock()
SCHEDULER_STOP = None
SCHEDULER_THREAD = None


def log(msg, level="INFO"):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
    try:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or ""))
    return s.strip(" .")[:120] or "Unknown"


def file_hash(path):
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except Exception:
        return ""
    return h.hexdigest()


def natural_sort_key(path):
    parts = re.split(r"(\d+)", str(path).lower())
    return [int(p) if p.isdigit() else p for p in parts]


def is_internal(path):
    try:
        return any(p in INTERNAL_SUBDIRS for p in Path(path).parts)
    except Exception:
        return False


def audio_files_in(folder, skip_internal=True):
    folder = Path(folder)
    if not folder.is_dir():
        return []
    out = []
    for f in folder.rglob("*"):
        if not f.is_file():
            continue
        if f.suffix.lower() not in AUDIO_EXTS:
            continue
        if f.name.startswith("."):
            continue
        if skip_internal and is_internal(f):
            continue
        out.append(f)
    return sorted(out, key=natural_sort_key)


def load_config():
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            cfg = dict(DEFAULT_CONFIG)
            cfg.update(data)
            return cfg
        except Exception as e:
            log(f"Config load failed: {e}", "ERROR")
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


def init_db():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS files_processed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jellyfin_user TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            library_path TEXT,
            jellyfin_item_id TEXT,
            processed_at TEXT NOT NULL,
            UNIQUE(jellyfin_user, file_hash)
        );
        CREATE TABLE IF NOT EXISTS playlists_processed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jellyfin_user TEXT NOT NULL,
            playlist_name TEXT NOT NULL,
            jellyfin_playlist_id TEXT,
            processed_at TEXT NOT NULL,
            file_count INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            error TEXT,
            UNIQUE(jellyfin_user, playlist_name)
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            playlists_done INTEGER DEFAULT 0,
            files_copied INTEGER DEFAULT 0,
            errors INTEGER DEFAULT 0
        );
    """)
    conn.commit()
    return conn


class Jellyfin:
    def __init__(self, url, key):
        self.url = (url or "").rstrip("/")
        self.key = (key or "").strip()
        self._users_cache = None
        self._users_cache_ts = 0
        self._audio_cache = {}

    def _req(self, method, path, params=None, body=None, timeout=30):
        if not self.url or not self.key:
            return False, "Jellyfin nicht konfiguriert"
        u = self.url + path
        if params:
            u += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f'MediaBrowser Token="{self.key}"',
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(u, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return True, (json.loads(raw) if raw else {})
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"Netzwerk: {e.reason}"
        except Exception as e:
            return False, str(e)

    def test(self):
        return self._req("GET", "/System/Info")

    def users(self, force=False):
        if not force and self._users_cache and time.time() - self._users_cache_ts < 60:
            return self._users_cache
        ok, d = self._req("GET", "/Users")
        if ok and isinstance(d, list):
            self._users_cache = d
            self._users_cache_ts = time.time()
            return d
        return []

    def user_by_name(self, name):
        norm = (name or "").strip().lower()
        if not norm:
            return None
        for u in self.users():
            if u.get("Name", "").lower() == norm:
                return u
        return None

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
                          body={"Name": name, "UserId": user_id, "IsPublic": False})
        if ok and isinstance(d, dict) and d.get("Id"):
            return d["Id"]
        return None

    def add_to_playlist(self, playlist_id, ids):
        if not ids:
            return True
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            ok, _ = self._req("POST", f"/Playlists/{playlist_id}/Items",
                              params={"Ids": ",".join(batch)})
            if not ok:
                return False
        return True

    def scan_library(self):
        ok, _ = self._req("POST", "/Library/Refresh")
        return ok

    def is_scanning(self):
        ok, d = self._req("GET", "/ScheduledTasks")
        if not ok or not isinstance(d, list):
            return True
        for t in d:
            if t.get("Key") == "RefreshLibrary":
                return t.get("State") != "Idle"
        return True

    def wait_for_scan(self, timeout=600):
        time.sleep(3)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.is_scanning():
                return True
            time.sleep(5)
        return False

    def all_audio(self, user_id, force_refresh=False):
        if not force_refresh and user_id in self._audio_cache:
            return self._audio_cache[user_id]
        ok, d = self._req("GET", f"/Users/{user_id}/Items",
                          params={"Recursive": "true", "IncludeItemTypes": "Audio",
                                  "Fields": "Path"})
        items = d.get("Items", []) if ok and isinstance(d, dict) else []
        self._audio_cache[user_id] = items
        return items

    def invalidate_audio_cache(self, user_id=None):
        if user_id is None:
            self._audio_cache.clear()
        else:
            self._audio_cache.pop(user_id, None)

    def audio_by_path(self, user_id, path_suffix, force_refresh=False):
        for item in self.all_audio(user_id, force_refresh=force_refresh):
            p = item.get("Path", "") or ""
            if p.endswith(path_suffix):
                return item
        return None


def picard_available():
    return shutil.which("picard") is not None


def run_picard(source_dir, target_dir, preset_name, file_count):
    if not picard_available():
        return False, "picard nicht installiert (apt install picard)"
    source_dir = Path(source_dir).resolve()
    target_dir = Path(target_dir).resolve()
    if not source_dir.is_dir():
        return False, f"Quelle fehlt: {source_dir}"
    target_dir.mkdir(parents=True, exist_ok=True)
    PICARD_DIR.mkdir(parents=True, exist_ok=True)
    config_file = PICARD_DIR / "picard.ini"
    opts = {
        "rename_files": "true", "move_files": "true",
        "move_files_to": f'"{target_dir}"',
        "delete_empty_dirs": "false",
        "selected_file_naming_script_id": preset_name,
        "enable_tag_saving": "true",
        "acoustid_fpcalc": "/usr/bin/fpcalc" if Path("/usr/bin/fpcalc").exists() else "fpcalc",
        "check_for_updates": "false", "check_for_plugin_updates": "false",
        "cluster_lookup_threshold": "0.8", "file_lookup_threshold": "0.8",
    }
    config_file.write_text(
        "[setting]\n" + "".join(f"{k}={v}\n" for k, v in opts.items()),
        encoding="utf-8")
    wait = str(20 + 3 * file_count)
    argv = ["picard", "-s", "-M", "-N", "-P", "-c", str(config_file)]
    for step in (
        ["LOAD", str(source_dir)], ["CLUSTER"],
        ["LOOKUP", "CLUSTERED"], ["PAUSE", wait],
        ["SCAN"], ["PAUSE", wait],
        ["SAVE_MATCHED"], ["PAUSE", "10"], ["QUIT", "FORCE"],
    ):
        argv += ["-e", *step]
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["HOME"] = str(PICARD_DIR)
    env["JF_API_KEY"] = ""
    log(f"Picard: source={source_dir} → target={target_dir} ({file_count} Dateien)")
    try:
        result = subprocess.run(argv, env=env, capture_output=True, text=True,
                                timeout=max(600, 20 + 3 * file_count * 10))
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()[-300:]
            return False, f"picard exit {result.returncode}: {err}"
        return True, "OK"
    except subprocess.TimeoutExpired:
        return False, "Picard-Timeout"
    except FileNotFoundError:
        return False, "picard binary fehlt"
    except Exception as e:
        return False, str(e)


def discover_downtify_users(cfg):
    downloads = Path(cfg["downloads_dir"])
    user_paths = cfg.get("user_paths", {}) or {}
    users = set()
    if downloads.exists() and downloads.is_dir():
        for f in downloads.iterdir():
            if f.is_dir() and not f.name.startswith("."):
                users.add(f.name)
    for uname, upath in user_paths.items():
        if uname and upath:
            users.add(uname)
    return sorted(users)


def get_user_download_dir(cfg, downtify_user):
    user_paths = cfg.get("user_paths", {}) or {}
    custom = user_paths.get(downtify_user)
    if custom:
        return Path(custom)
    return Path(cfg["downloads_dir"]) / downtify_user


def resolve_user_mapping(cfg, downtify_user, jf):
    mappings = cfg.get("user_mappings", {}) or {}
    if downtify_user in mappings:
        mapped = mappings[downtify_user]
        if mapped == "":
            return None, "disabled"
        if jf.user_by_name(mapped):
            return mapped, "ok"
        return None, "error"
    if jf.user_by_name(downtify_user):
        return downtify_user, "auto"
    return None, "unmatched"


def folder_is_stable(folder, stability_seconds):
    folder = Path(folder)
    if not folder.is_dir():
        return False
    newest = 0
    audio_count = 0
    for f in folder.rglob("*"):
        if not f.is_file():
            continue
        if is_internal(f):
            continue
        name = f.name
        if name.startswith("."):
            return False
        if f.suffix.lower() in PARTIAL_EXTS:
            return False
        try:
            st = f.stat()
            newest = max(newest, st.st_mtime, st.st_ctime)
        except Exception:
            continue
        if f.suffix.lower() in AUDIO_EXTS:
            audio_count += 1
    if audio_count == 0:
        return False
    if newest == 0:
        return False
    return (time.time() - newest) > stability_seconds


def discover_playlists(cfg, jf):
    results = []
    user_folders = cfg.get("user_folders", True)
    if user_folders:
        for dt_user in discover_downtify_users(cfg):
            user_base = get_user_download_dir(cfg, dt_user)
            if not user_base.is_dir():
                continue
            jf_user, status = resolve_user_mapping(cfg, dt_user, jf)
            for playlist_dir in sorted(user_base.iterdir()):
                if not playlist_dir.is_dir() or playlist_dir.name.startswith("."):
                    continue
                files = audio_files_in(playlist_dir)
                if not files:
                    continue
                stable = folder_is_stable(playlist_dir, cfg["stability_seconds"])
                results.append({
                    "downtify_user": dt_user, "jellyfin_user": jf_user,
                    "playlist_name": safe_name(playlist_dir.name),
                    "playlist_dir": str(playlist_dir),
                    "files": len(files), "stable": stable,
                    "resolved": status in ("ok", "auto"),
                    "mapping_status": status,
                })
    else:
        downloads = Path(cfg["downloads_dir"])
        default_user = (cfg.get("default_user") or "").strip()
        resolved_user = None
        mapping_status = "unmatched"
        if default_user and jf.user_by_name(default_user):
            resolved_user = default_user
            mapping_status = "ok"
        elif default_user:
            mapping_status = "error"
        if downloads.is_dir():
            for playlist_dir in sorted(downloads.iterdir()):
                if not playlist_dir.is_dir() or playlist_dir.name.startswith("."):
                    continue
                files = audio_files_in(playlist_dir)
                if not files:
                    continue
                stable = folder_is_stable(playlist_dir, cfg["stability_seconds"])
                results.append({
                    "downtify_user": "", "jellyfin_user": resolved_user,
                    "playlist_name": safe_name(playlist_dir.name),
                    "playlist_dir": str(playlist_dir),
                    "files": len(files), "stable": stable,
                    "resolved": resolved_user is not None,
                    "mapping_status": mapping_status,
                })
    return results


def place_file(src, dest_dir):
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        if file_hash(dest) == file_hash(src):
            return dest
        n = 1
        while True:
            alt = dest_dir / f"{dest.stem} ({n}){dest.suffix}"
            if not alt.exists():
                dest = alt
                break
            n += 1
    tmp = dest.with_name(f".{dest.name}.part")
    shutil.copy2(src, tmp)
    tmp.replace(dest)
    return dest


def place_file_relative(src, src_root, dest_root):
    try:
        rel = src.relative_to(src_root)
    except Exception:
        rel = Path(src.name)
    dest = dest_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if file_hash(dest) == file_hash(src):
            return dest, False
        n = 1
        while True:
            alt = dest.parent / f"{dest.stem} ({n}){dest.suffix}"
            if not alt.exists():
                dest = alt
                break
            n += 1
    tmp = dest.with_name(f".{dest.name}.part")
    shutil.copy2(src, tmp)
    tmp.replace(dest)
    return dest, True


def process_playlist(cfg, jf, conn, jellyfin_user, playlist_name, playlist_dir):
    jf_user = jf.user_by_name(jellyfin_user)
    if not jf_user:
        log(f"Jellyfin-User '{jellyfin_user}' fehlt – skip", "WARN")
        return False
    user_id = jf_user["Id"]
    audio_src = audio_files_in(playlist_dir)
    if not audio_src:
        log(f"{jellyfin_user}/{playlist_name}: keine Audio-Dateien")
        return True
    library_dir = Path(cfg["library_dir"])
    final_dir = library_dir / safe_name(jellyfin_user) / safe_name(playlist_name)
    staging = final_dir / "_raw"
    picard_out = final_dir / "_picard"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    if picard_out.exists():
        shutil.rmtree(picard_out, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    staged = []
    any_new = False
    for src in audio_src:
        try:
            dest = place_file(src, staging)
            staged.append(dest)
            h = file_hash(src)
            row = conn.execute(
                "SELECT 1 FROM files_processed WHERE jellyfin_user=? AND file_hash=?",
                (jellyfin_user, h)).fetchone()
            if not row:
                any_new = True
        except Exception as e:
            log(f"Staging copy failed {src}: {e}", "ERROR")
    if not staged:
        shutil.rmtree(staging, ignore_errors=True)
        log(f"{jellyfin_user}/{playlist_name}: keine Datei in Staging", "ERROR")
        return False
    picard_ok = False
    if cfg.get("picard_enabled", True):
        if not picard_available():
            log("Picard nicht installiert – überspringe Tagging/Sortieren", "WARN")
        else:
            ok, msg = run_picard(staging, picard_out,
                                  cfg.get("picard_preset", "Preset 2"), len(staged))
            if ok:
                picard_ok = True
                log(f"Picard OK: {len(audio_files_in(picard_out, skip_internal=False))} Datei(en)")
            else:
                log(f"Picard fehlgeschlagen: {msg}", "WARN")
    final_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    if picard_ok and picard_out.is_dir():
        for f in audio_files_in(picard_out, skip_internal=False):
            try:
                dest, _ = place_file_relative(f, picard_out, final_dir)
                moved.append(dest)
            except Exception as e:
                log(f"Move from _picard failed {f}: {e}", "ERROR")
    if staging.is_dir():
        for f in audio_files_in(staging, skip_internal=False):
            try:
                dest, _ = place_file_relative(f, staging, final_dir)
                moved.append(dest)
            except Exception as e:
                log(f"Fallback move failed {f}: {e}", "ERROR")
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(picard_out, ignore_errors=True)
    if not moved:
        log(f"{jellyfin_user}/{playlist_name}: keine Datei in final_dir", "ERROR")
        return False
    playlist_files = audio_files_in(final_dir)
    if not playlist_files:
        log(f"{jellyfin_user}/{playlist_name}: final_dir leer", "ERROR")
        return False
    log(f"{jellyfin_user}/{playlist_name}: Trigger library scan ({len(playlist_files)})")
    if not jf.scan_library():
        log("Scan-Trigger failed", "ERROR")
        return False
    if not jf.wait_for_scan(timeout=cfg["scan_timeout_seconds"]):
        log("Scan-Timeout", "ERROR")
        return False

    def find_all_items():
        jf.invalidate_audio_cache(user_id)
        ids, missing = [], []
        for dest in playlist_files:
            try:
                rel = dest.relative_to(library_dir)
            except Exception:
                continue
            suffix = "/" + str(rel).replace("\\", "/")
            item = jf.audio_by_path(user_id, suffix, force_refresh=True)
            if item:
                ids.append(item["Id"])
            else:
                missing.append(dest)
        return ids, missing

    item_ids, missing = find_all_items()
    for _ in range(5):
        if not missing:
            break
        time.sleep(3)
        item_ids, missing = find_all_items()
    if missing:
        log(f"{jellyfin_user}/{playlist_name}: {len(missing)} Datei(en) nicht in Jellyfin", "WARN")
        for m in missing[:3]:
            log(f"  → {m}", "WARN")
    if not item_ids:
        log(f"{jellyfin_user}/{playlist_name}: keine Items in Jellyfin", "ERROR")
        return False
    norm = playlist_name.strip().lower()
    playlist_id = None
    for pl in jf.playlists(user_id):
        if pl.get("Name", "").strip().lower() == norm:
            playlist_id = pl["Id"]
            break
    if not playlist_id:
        playlist_id = jf.create_playlist(playlist_name.strip(), user_id)
        if not playlist_id:
            log(f"Playlist '{playlist_name}' konnte nicht erstellt werden", "ERROR")
            return False
        log(f"Neue Jellyfin-Playlist '{playlist_name}' erstellt")
    existing_ids = {it["Id"] for it in jf.playlist_items(playlist_id)}
    to_add = [i for i in item_ids if i not in existing_ids]
    if to_add:
        if not jf.add_to_playlist(playlist_id, to_add):
            log(f"Playlist add fehlgeschlagen für '{playlist_name}'", "ERROR")
            return False
        log(f"Playlist '{playlist_name}': +{len(to_add)} Titel")
    else:
        log(f"Playlist '{playlist_name}': keine neuen Titel")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for dest in playlist_files:
        try:
            rel = str(dest.relative_to(library_dir)).replace("\\", "/")
        except Exception:
            rel = str(dest)
        h = file_hash(dest)
        item = jf.audio_by_path(user_id, "/" + rel)
        item_id = item["Id"] if item else ""
        conn.execute("""
            INSERT INTO files_processed
                (jellyfin_user, file_hash, library_path, jellyfin_item_id, processed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(jellyfin_user, file_hash) DO UPDATE SET
                processed_at = excluded.processed_at,
                jellyfin_item_id = excluded.jellyfin_item_id
        """, (jellyfin_user, h, rel, item_id, now))
    conn.execute("""
        INSERT INTO playlists_processed
            (jellyfin_user, playlist_name, jellyfin_playlist_id, processed_at,
             file_count, status)
        VALUES (?, ?, ?, ?, ?, 'done')
        ON CONFLICT(jellyfin_user, playlist_name) DO UPDATE SET
            processed_at = excluded.processed_at,
            jellyfin_playlist_id = excluded.jellyfin_playlist_id,
            file_count = excluded.file_count, status = 'done', error = NULL
    """, (jellyfin_user, playlist_name, playlist_id, now, len(item_ids)))
    conn.commit()
    if cfg.get("delete_source_after", False) and not missing:
        try:
            shutil.rmtree(playlist_dir)
            log(f"Quelle entfernt: {playlist_dir}")
        except Exception as e:
            log(f"Quelle nicht entfernbar: {e}", "WARN")
    return True


def run_once(cfg=None):
    if cfg is None:
        cfg = load_config()
    if not RUN_LOCK.acquire(blocking=False):
        log("Run bereits aktiv – übersprungen", "WARN")
        return False
    conn = init_db()
    try:
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
        ok, _ = jf.test()
        if not ok:
            log("Jellyfin nicht erreichbar – Run abgebrochen", "ERROR")
            return False
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur = conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now,))
        run_id = cur.lastrowid
        conn.commit()
        playlists = discover_playlists(cfg, jf)
        if not playlists:
            log("Keine Playlists gefunden")
            conn.execute("UPDATE runs SET finished_at=?, errors=0 WHERE id=?",
                         (time.strftime("%Y-%m-%dT%H:%M:%S"), run_id))
            conn.commit()
            return True
        to_process = []
        for p in playlists:
            if not p["resolved"]:
                continue
            if not p["stable"]:
                log(f"{p['jellyfin_user'] or '?'}/{p['playlist_name']}: nicht stabil – warten")
                continue
            audio = audio_files_in(p["playlist_dir"])
            has_new = False
            for f in audio:
                h = file_hash(f)
                row = conn.execute(
                    "SELECT 1 FROM files_processed WHERE jellyfin_user=? AND file_hash=?",
                    (p["jellyfin_user"], h)).fetchone()
                if not row:
                    has_new = True
                    break
            if has_new:
                to_process.append(p)
        if not to_process:
            log("Keine neuen Playlists zu verarbeiten")
            conn.execute("UPDATE runs SET finished_at=?, errors=0 WHERE id=?",
                         (time.strftime("%Y-%m-%dT%H:%M:%S"), run_id))
            conn.commit()
            return True
        log(f"{len(to_process)} Playlist(s) zu verarbeiten")
        playlists_done = 0
        errors = 0
        for p in to_process:
            try:
                log(f"Verarbeite {p['jellyfin_user']}/{p['playlist_name']} ({p['files']} Dateien)")
                ok = process_playlist(cfg, jf, conn, p["jellyfin_user"],
                                      p["playlist_name"], p["playlist_dir"])
                if ok:
                    playlists_done += 1
                else:
                    errors += 1
            except Exception as e:
                log(f"Fehler {p['jellyfin_user']}/{p['playlist_name']}: {e}", "ERROR")
                errors += 1
        conn.execute("UPDATE runs SET finished_at=?, playlists_done=?, errors=? WHERE id=?",
                     (time.strftime("%Y-%m-%dT%H:%M:%S"), playlists_done, errors, run_id))
        conn.commit()
        log(f"Run fertig: {playlists_done} OK, {errors} Fehler")
        return errors == 0
    finally:
        conn.close()
        RUN_LOCK.release()


def scheduler_loop(stop_event):
    while not stop_event.is_set():
        cfg = load_config()
        if not cfg.get("schedule_enabled"):
            stop_event.wait(30)
            continue
        interval = max(60, int(cfg.get("schedule_interval_minutes", 5)) * 60)
        if stop_event.wait(interval):
            break
        try:
            run_once(load_config())
        except Exception as e:
            log(f"Scheduler-Fehler: {e}", "ERROR")


def start_scheduler():
    global SCHEDULER_STOP, SCHEDULER_THREAD
    if SCHEDULER_STOP:
        SCHEDULER_STOP.set()
    SCHEDULER_STOP = threading.Event()
    SCHEDULER_THREAD = threading.Thread(
        target=scheduler_loop, args=(SCHEDULER_STOP,), daemon=True)
    SCHEDULER_THREAD.start()


HTML_PAGE = """<!DOCTYPE html>
<html lang="de"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vaultune Bridge</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
header{background:#1e293b;padding:1rem 2rem;border-bottom:1px solid #334155}
h1{margin:0;font-size:1.2rem}
nav{display:flex;gap:.5rem;margin-top:.75rem;flex-wrap:wrap}
nav button{background:none;border:1px solid #334155;color:#cbd5e1;padding:.4rem .9rem;border-radius:.375rem;cursor:pointer;font-size:.85rem}
nav button.active{background:#0d9488;border-color:#0d9488;color:#fff}
main{max-width:1200px;margin:0 auto;padding:1.5rem 2rem}
section{display:none}section.active{display:block}
h2{margin:0 0 .75rem 0;font-size:1rem;color:#94a3b8;text-transform:uppercase;letter-spacing:.05em}
.card{background:#1e293b;border:1px solid #334155;border-radius:.5rem;padding:1rem;margin-bottom:1rem}
button.primary{background:#0d9488;color:#fff;border:none;padding:.6rem 1.2rem;border-radius:.375rem;cursor:pointer;font-size:.85rem;font-weight:500}
button.primary:hover{background:#0f766e}
button.secondary{background:#334155;color:#e2e8f0;border:none;padding:.5rem 1rem;border-radius:.375rem;cursor:pointer;font-size:.85rem}
label{display:block;margin-bottom:.75rem}
label>span{display:block;font-size:.75rem;color:#94a3b8;margin-bottom:.25rem}
input,select{width:100%;padding:.5rem;background:#0f172a;border:1px solid #334155;color:#e2e8f0;border-radius:.25rem;font-size:.85rem}
table{width:100%;border-collapse:collapse;font-size:.85rem}
th,td{text-align:left;padding:.5rem .5rem;border-bottom:1px solid #334155;vertical-align:middle}
th{color:#94a3b8;font-weight:500;font-size:.75rem;text-transform:uppercase}
td select{width:auto;min-width:150px;padding:.25rem}
td input[type=text]{width:100%;min-width:200px}
.ok{color:#4ade80}.err{color:#f87171}.warn{color:#fbbf24}.muted{color:#64748b}
.log{background:#020617;padding:.75rem;border-radius:.375rem;font-family:ui-monospace,monospace;font-size:.75rem;max-height:500px;overflow-y:auto;white-space:pre-wrap}
.row{display:flex;gap:1rem;align-items:center;margin-bottom:1rem}
.row>.grow{flex:1}
.badge{display:inline-block;padding:.15rem .5rem;border-radius:.25rem;font-size:.7rem;font-weight:500}
.badge.ok{background:#166534;color:#86efac}
.badge.warn{background:#78350f;color:#fcd34d}
.badge.err{background:#7f1d1d;color:#fca5a5}
.badge.muted{background:#334155;color:#94a3b8}
</style></head><body>
<header>
<h1>Vaultune Bridge</h1>
<div style="font-size:.75rem;color:#94a3b8;margin-top:.2rem">Downtify → Picard → Jellyfin Sync</div>
<nav>
<button data-tab="users" class="active">Nutzer</button>
<button data-tab="queue">Queue</button>
<button data-tab="history">Verlauf</button>
<button data-tab="settings">Einstellungen</button>
<button data-tab="log">Log</button>
</nav>
</header>
<main>
<section id="tab-users" class="active">
<h2>Nutzer-Verwaltung</h2>
<div class="card">
<div class="row">
<div class="grow"><span id="users-status">Lade...</span></div>
<button class="secondary" onclick="loadUsers()">↻ Aktualisieren</button>
<button class="primary" onclick="saveMappings()">Speichern</button>
</div>
<div id="users-table">Lade...</div>
</div>
<div class="card" style="font-size:.75rem;color:#94a3b8">
<strong>Custom Pfade:</strong> leer = <code>downloads_dir/&lt;downtify-user&gt;/</code>.
Eigenen Pfad nur setzen wenn Downtify woanders ablegt.<br>
<strong>Zuordnung:</strong> Dropdown auf Jellyfin-User setzen. Auf „— deaktiviert —" → übersprungen.
</div>
</section>
<section id="tab-queue">
<h2>Queue</h2>
<div class="card">
<div class="row">
<div class="grow"><span id="queue-status">Lade...</span></div>
<button class="primary" onclick="runNow()">Jetzt ausführen</button>
<button class="secondary" onclick="loadQueue()">↻ Aktualisieren</button>
</div>
<div id="queue-table">Lade...</div>
</div>
</section>
<section id="tab-history">
<h2>Verlauf</h2>
<div class="card"><div id="history-table">Lade...</div></div>
</section>
<section id="tab-settings">
<h2>Einstellungen</h2>
<div class="card">
<label><span>Jellyfin URL</span><input id="c-jellyfin-url" type="text"></label>
<label><span>Jellyfin API Key</span><input id="c-jellyfin-api-key" type="text"></label>
<label><span>Downloads Basis-Verzeichnis</span><input id="c-downloads-dir" type="text"></label>
<label><span>Jellyfin Bibliothek Verzeichnis</span><input id="c-library-dir" type="text"></label>
<label><span>Stabilität (Sekunden)</span><input id="c-stability-seconds" type="number" min="10"></label>
<label><span>MusicBrainz Picard aktiv</span>
<select id="c-picard-enabled">
<option value="true">An (Preset 2)</option>
<option value="false">Aus</option>
</select></label>
<label><span>Picard Preset-Name</span><input id="c-picard-preset" type="text"></label>
<label><span>Schedule aktiv</span>
<select id="c-schedule-enabled">
<option value="true">An</option>
<option value="false">Aus</option>
</select></label>
<label><span>Intervall (Minuten)</span>
<select id="c-schedule-interval">
<option value="5">5 Min</option>
<option value="15">15 Min</option>
<option value="60">Stündlich</option>
<option value="1440">Täglich</option>
</select></label>
<label><span>Quelle nach Sync löschen</span>
<select id="c-delete-source">
<option value="false">Nein</option>
<option value="true">Ja</option>
</select></label>
<button class="primary" onclick="saveConfig()">Speichern</button>
</div>
</section>
<section id="tab-log">
<h2>Log</h2>
<div class="log" id="log-container">Lade...</div>
</section>
</main>
<script>
const tabs=document.querySelectorAll('nav button');
tabs.forEach(b=>b.onclick=()=>{
  tabs.forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  document.querySelectorAll('section').forEach(s=>s.classList.remove('active'));
  document.getElementById('tab-'+b.dataset.tab).classList.add('active');
  refresh(b.dataset.tab);
});
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function loadUsers(){
  try{
    const r=await fetch('/api/users');const d=await r.json();
    if(!d.downtify_users||d.downtify_users.length===0){
      document.getElementById('users-table').innerHTML='<div class="muted">Keine Downtify-User gefunden.</div>';return;
    }
    const jfu=d.jellyfin_users||[];
    let html='<table><tr><th>Downtify-User</th><th>Custom Pfad</th><th>Jellyfin-User</th><th>Status</th></tr>';
    d.downtify_users.forEach(u=>{
      const opts=jfu.map(j=>`<option value="${esc(j)}" ${u.mapping===j?'selected':''}>${esc(j)}</option>`).join('');
      const selectedDisabled=!u.mapping?'selected':'';
      let badge='';
      if(u.status==='ok') badge='<span class="badge ok">✓</span>';
      else if(u.status==='auto') badge='<span class="badge ok">auto → '+esc(u.mapping)+'</span>';
      else if(u.status==='disabled') badge='<span class="badge muted">deaktiviert</span>';
      else if(u.status==='unmatched') badge='<span class="badge warn">kein Match</span>';
      else if(u.status==='error') badge='<span class="badge err">Ziel fehlt</span>';
      const cp=u.custom_path||'';
      const pn=u.custom_path_exists===false?'<span class="badge err">!</span>':'';
      html+=`<tr>
        <td>${esc(u.name)}</td>
        <td><input type="text" class="user-path" data-user="${esc(u.name)}" value="${esc(cp)}" placeholder="(default)"> ${pn}</td>
        <td><select class="user-mapping" data-user="${esc(u.name)}">
          <option value="" ${selectedDisabled}>— deaktiviert —</option>${opts}
        </select></td>
        <td>${badge}</td></tr>`;
    });
    html+='</table>';
    document.getElementById('users-table').innerHTML=html;
  }catch(e){document.getElementById('users-table').innerHTML='<div class="err">'+esc(e.message)+'</div>';}
}
async function saveMappings(){
  const mappings={},paths={};
  document.querySelectorAll('.user-mapping').forEach(s=>{mappings[s.dataset.user]=s.value;});
  document.querySelectorAll('.user-path').forEach(i=>{const v=i.value.trim();if(v)paths[i.dataset.user]=v;});
  await fetch('/api/users/mappings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mappings,paths})});
  alert('Gespeichert');loadUsers();
}
async function loadQueue(){
  try{
    const r=await fetch('/api/queue');const d=await r.json();
    const q=d.queue||[];
    if(q.length===0){document.getElementById('queue-table').innerHTML='<div class="muted">Keine Playlists.</div>';return;}
    let html='<table><tr><th>Jellyfin</th><th>Downtify</th><th>Playlist</th><th>Dateien</th><th>Status</th></tr>';
    q.forEach(item=>{
      let status='';
      if(!item.resolved) status='<span class="badge err">kein Match</span>';
      else if(!item.stable) status='<span class="badge warn">lädt</span>';
      else status='<span class="badge ok">bereit</span>';
      html+=`<tr><td>${esc(item.jellyfin_user)||'—'}</td><td class="muted">${esc(item.downtify_user)||'—'}</td><td>${esc(item.playlist_name)}</td><td>${item.files}</td><td>${status}</td></tr>`;
    });
    html+='</table>';
    document.getElementById('queue-table').innerHTML=html;
  }catch(e){document.getElementById('queue-table').innerHTML='<div class="err">'+esc(e.message)+'</div>';}
}
async function loadHistory(){
  try{
    const r=await fetch('/api/history');const d=await r.json();
    if(!d.history||d.history.length===0){document.getElementById('history-table').innerHTML='<div class="muted">Leer.</div>';return;}
    let html='<table><tr><th>Zeit</th><th>User</th><th>Playlist</th><th>Dateien</th><th>Status</th></tr>';
    d.history.forEach(h=>{
      const st=h.status==='done'?'<span class="badge ok">✓</span>':'<span class="badge err">✗ '+esc(h.error||'')+'</span>';
      html+=`<tr><td class="muted">${esc(h.time.replace('T',' ').substring(0,16))}</td><td>${esc(h.user)}</td><td>${esc(h.playlist)}</td><td>${h.files}</td><td>${st}</td></tr>`;
    });
    html+='</table>';
    document.getElementById('history-table').innerHTML=html;
  }catch(e){document.getElementById('history-table').innerHTML='<div class="err">'+esc(e.message)+'</div>';}
}
async function loadConfig(){
  const r=await fetch('/api/config');const d=await r.json();
  document.getElementById('c-jellyfin-url').value=d.jellyfin_url||'';
  document.getElementById('c-jellyfin-api-key').value=d.jellyfin_api_key||'';
  document.getElementById('c-downloads-dir').value=d.downloads_dir||'';
  document.getElementById('c-library-dir').value=d.library_dir||'';
  document.getElementById('c-stability-seconds').value=d.stability_seconds||180;
  document.getElementById('c-picard-enabled').value=d.picard_enabled?'true':'false';
  document.getElementById('c-picard-preset').value=d.picard_preset||'Preset 2';
  document.getElementById('c-schedule-enabled').value=d.schedule_enabled?'true':'false';
  document.getElementById('c-schedule-interval').value=d.schedule_interval_minutes||5;
  document.getElementById('c-delete-source').value=d.delete_source_after?'true':'false';
}
async function saveConfig(){
  const cfg={
    jellyfin_url:document.getElementById('c-jellyfin-url').value,
    jellyfin_api_key:document.getElementById('c-jellyfin-api-key').value,
    downloads_dir:document.getElementById('c-downloads-dir').value,
    library_dir:document.getElementById('c-library-dir').value,
    stability_seconds:parseInt(document.getElementById('c-stability-seconds').value)||180,
    picard_enabled:document.getElementById('c-picard-enabled').value==='true',
    picard_preset:document.getElementById('c-picard-preset').value||'Preset 2',
    schedule_enabled:document.getElementById('c-schedule-enabled').value==='true',
    schedule_interval_minutes:parseInt(document.getElementById('c-schedule-interval').value)||5,
    delete_source_after:document.getElementById('c-delete-source').value==='true',
  };
  await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
  alert('Gespeichert');
}
async function loadLog(){
  const r=await fetch('/api/log');const d=await r.json();
  const c=document.getElementById('log-container');
  c.textContent=(d.lines||[]).join('\n')||'(leer)';c.scrollTop=c.scrollHeight;
}
async function runNow(){await fetch('/api/run',{method:'POST'});setTimeout(()=>refresh('queue'),500);}
async function loadStatus(){
  try{
    const r=await fetch('/api/status');const d=await r.json();
    const jf=d.jellyfin_connected?'<span class="ok">● Jellyfin verbunden</span>':'<span class="err">● Jellyfin nicht erreichbar</span>';
    const scan=d.jellyfin_scanning?' <span class="warn">(Scan läuft)</span>':'';
    const pic=d.picard_available?' <span class="ok">● Picard OK</span>':' <span class="warn">● Picard fehlt</span>';
    const last=d.last_run?` · letzter Run: ${d.last_run.started?.substring(0,16).replace('T',' ')}`:''; 
    document.getElementById('users-status').innerHTML=jf+pic+scan+last;
    document.getElementById('queue-status').innerHTML=jf+pic+scan+last;
  }catch(e){}
}
function refresh(tab){
  loadStatus();
  if(tab==='users') loadUsers();
  else if(tab==='queue') loadQueue();
  else if(tab==='history') loadHistory();
  else if(tab==='settings') loadConfig();
  else if(tab==='log') loadLog();
}
refresh('users');
setInterval(()=>{loadStatus();if(document.getElementById('tab-queue').classList.contains('active'))loadQueue();},15000);
</script></body></html>"""


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, HTML_PAGE)
        elif self.path == "/api/config":
            self._json(200, load_config())
        elif self.path == "/api/users":
            cfg = load_config()
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            jf_users = [u["Name"] for u in jf.users()]
            downtify_users_raw = discover_downtify_users(cfg)
            mappings = cfg.get("user_mappings", {}) or {}
            user_paths = cfg.get("user_paths", {}) or {}
            result = []
            for dt_user in downtify_users_raw:
                if dt_user in mappings:
                    mapped = mappings[dt_user]
                    if mapped == "":
                        status = "disabled"
                    elif jf.user_by_name(mapped):
                        status = "ok"
                    else:
                        status = "error"
                    auto = False
                else:
                    if jf.user_by_name(dt_user):
                        mapped = dt_user
                        status = "auto"
                        auto = True
                    else:
                        mapped = ""
                        status = "unmatched"
                        auto = False
                custom_path = user_paths.get(dt_user, "") or ""
                custom_exists = True
                if custom_path:
                    custom_exists = Path(custom_path).is_dir()
                result.append({
                    "name": dt_user, "mapping": mapped, "auto": auto,
                    "status": status, "custom_path": custom_path,
                    "custom_path_exists": custom_exists,
                })
            self._json(200, {"downtify_users": result,
                             "jellyfin_users": sorted(jf_users)})
        elif self.path == "/api/status":
            cfg = load_config()
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            ok, _ = jf.test()
            scanning = jf.is_scanning() if ok else False
            conn = init_db()
            row = conn.execute(
                "SELECT started_at, finished_at, playlists_done, errors "
                "FROM runs ORDER BY id DESC LIMIT 1").fetchone()
            conn.close()
            self._json(200, {
                "jellyfin_connected": ok, "jellyfin_scanning": scanning,
                "picard_available": picard_available(),
                "last_run": {
                    "started": row[0], "finished": row[1],
                    "playlists_done": row[2], "errors": row[3]
                } if row else None,
            })
        elif self.path == "/api/queue":
            cfg = load_config()
            try:
                jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
                playlists = discover_playlists(cfg, jf)
            except Exception as e:
                self._json(200, {"queue": [], "error": str(e)})
                return
            self._json(200, {"queue": playlists})
        elif self.path == "/api/history":
            conn = init_db()
            rows = conn.execute(
                "SELECT jellyfin_user, playlist_name, processed_at, file_count, "
                "status, error FROM playlists_processed "
                "ORDER BY processed_at DESC LIMIT 100").fetchall()
            conn.close()
            self._json(200, {"history": [
                {"user": r[0], "playlist": r[1], "time": r[2],
                 "files": r[3], "status": r[4], "error": r[5] or ""}
                for r in rows
            ]})
        elif self.path == "/api/log":
            if LOG_FILE.exists():
                try:
                    lines = LOG_FILE.read_text(encoding="utf-8").splitlines()[-200:]
                except Exception:
                    lines = []
            else:
                lines = []
            self._json(200, {"lines": lines})
        else:
            self._send(404, "Not found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        try:
            data = json.loads(body) if body else {}
        except Exception:
            data = {}

        if self.path == "/api/config":
            cfg = load_config()
            for k in DEFAULT_CONFIG:
                if k in data and k not in ("user_mappings", "user_paths"):
                    cfg[k] = data[k]
            save_config(cfg)
            self._json(200, {"ok": True})
        elif self.path == "/api/users/mappings":
            cfg = load_config()
            cfg["user_mappings"] = data.get("mappings", {})
            cfg["user_paths"] = data.get("paths", {})
            save_config(cfg)
            self._json(200, {"ok": True})
        elif self.path == "/api/run":
            threading.Thread(target=run_once, args=(load_config(),), daemon=True).start()
            self._json(200, {"ok": True, "message": "Run gestartet"})
        else:
            self._send(404, "Not found")


def main():
    if "--once" in sys.argv:
        ok = run_once(load_config())
        sys.exit(0 if ok else 1)
    if "--show-queue" in sys.argv:
        cfg = load_config()
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
        for p in discover_playlists(cfg, jf):
            print(f"{p['jellyfin_user'] or '-'}/{p['playlist_name']} "
                  f"[{p['files']} files, "
                  f"{'stable' if p['stable'] else 'waiting'}, "
                  f"{'resolved' if p['resolved'] else p['mapping_status']}]")
        return
    cfg = load_config()
    start_scheduler()
    bind = cfg.get("web_bind", "127.0.0.1")
    port = int(cfg.get("web_port", 8099))
    log(f"Web UI: http://{bind}:{port}")
    server = ThreadingHTTPServer((bind, port), WebHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Beende…")


if __name__ == "__main__":
    main()
```

```bash
sudo chmod 755 /opt/vaultune-bridge/vaultune-bridge.py
```

---

## 4. Systemd-Service

```bash
sudo tee /etc/systemd/system/vaultune-bridge.service > /dev/null <<'EOF'
[Unit]
Description=Vaultune Bridge - Downtify → Picard → Jellyfin
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/vaultune-bridge/vaultune-bridge.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now vaultune-bridge.service
```

**Kein Cron nötig** — Scheduler ist im Script. Wenn du cron trotzdem willst (statt Scheduler), im GUI `Schedule aktiv: Aus` setzen und stattdessen:
```bash
*/5 * * * * /usr/bin/python3 /opt/vaultune-bridge/vaultune-bridge.py --once >> /var/log/vaultune-bridge.log 2>&1
```

---

## 5. GUI öffnen + konfigurieren

**`http://127.0.0.1:8099`**

### Einstellungen-Tab

| Feld | Wert |
|---|---|
| Jellyfin URL | `http://127.0.0.1:8096` |
| Jellyfin API Key | *(aus Dashboard → API-Keys)* |
| Downloads Basis-Verzeichnis | `/opt/jfms/data/downtify/downloads` |
| Jellyfin Bibliothek Verzeichnis | `/mnt/media/vaultune/music` |
| Stabilität (Sekunden) | `180` |
| Picard aktiv | `An (Preset 2)` |
| Picard Preset-Name | `Preset 2` |
| Schedule aktiv | `An` |
| Intervall | `5 Min` (oder nach Wunsch) |
| Quelle nach Sync löschen | `Nein` |

**Speichern** klicken.

### Jellyfin-Bibliothek

In Jellyfin: **Dashboard → Bibliotheken → + Bibliothek → Musik:**
- Ordner: `/media/vaultune/music` *(im Jellyfin-Container)*
- Speichern + Scan

### Nutzer-Tab

`↻ Aktualisieren` → Downtify-User erscheinen mit Auto-Mapping-Status:
- `auto → florian` (grün) — gleicher Name in Jellyfin → passt, nichts tun
- `kein Match` (gelb) — kein Jellyfin-User mit dem Namen → Dropdown wählen oder deaktivieren
- `Ziel fehlt` (rot) — Mapping zeigt auf nicht-existenten User → fixen

---

## 6. Test

**In Downtify** (`http://127.0.0.1:8000`):
1. Als User `florian` einloggen
2. Playlist/Album herunterladen → landet in `/downloads/florian/<playlist-name>/`

**Warten** bis `Stabilität` (180s) abgelaufen ist.

**In Vaultune Bridge** (`http://127.0.0.1:8099`):
1. **Queue-Tab** → `↻ Aktualisieren` → Playlist erscheint als `bereit`
2. **„Jetzt ausführen"** klicken
3. Log beobachten:
   ```
   Verarbeite florian/Chill Mix (5 Dateien)
   Picard: source=.../_raw → target=.../_picard (5 Dateien)
   Picard OK: 5 Datei(en)
   Trigger library scan
   Playlist 'Chill Mix': +5 Titel
   Run fertig: 1 OK, 0 Fehler
   ```

**Erwartetes Resultat:**

Library-Struktur:
```
/mnt/media/vaultune/music/florian/Chill Mix/
  Artist Name/
    Album Name/
      01. Song Title.mp3
      02. Song Title.mp3
```

Jellyfin: **Playlist `Chill Mix`** beim User `florian`, **privat**, mit den Tracks.

---

## 7. Verifikation & Troubleshooting

```bash
# Log live
sudo journalctl -u vaultune-bridge -f

# Service-Status
systemctl status vaultune-bridge

# DB inspizieren
sqlite3 /opt/vaultune-bridge/state.sqlite \
  "SELECT jellyfin_user, playlist_name, file_count, status FROM playlists_processed;"

# Queue-Ansicht ohne GUI
sudo python3 /opt/vaultune-bridge/vaultune-bridge.py --show-queue

# Einmalig laufen (ohne Scheduler)
sudo -u root python3 /opt/vaultune-bridge/vaultune-bridge.py --once
```

| Symptom | Ursache | Fix |
|---|---|---|
| `Picard fehlt` | `picard` nicht installiert | `sudo apt install picard libchromaprint-tools` |
| Playlist erscheint nicht in Queue | Ordner leer / keine Audio-Dateien | Dateien in `/downloads/<user>/<playlist>/` prüfen |
| `kein Match` | Username ≠ Jellyfin-User | Im Nutzer-Tab Dropdown setzen |
| `lädt noch` | Datei wurde vor <180s geändert | Warten oder Stabilität senken |
| Scan hängt ewig | Jellyfin-Bibliothek zeigt nicht auf `/media/vaultune/music` | Jellyfin-Bibliothek prüfen |
| Dateien doppelt | Zwei Syncs gleichzeitig | `RUN_LOCK` verhindert — aber zwei Instanzen des Scripts wären problematisch → nur eine systemd-Unit |

---

## Dateien-Übersicht am Ende

```
/opt/jfms/docker-compose.yml                          ← Downtify + Jellyfin etc.
/opt/jfms/data/downtify/downloads/                    ← Downtify-Output
/opt/jfms/data/downtify/data/                         ← Downtify DB
/opt/vaultune-bridge/vaultune-bridge.py               ← Script (siehe §3)
/opt/vaultune-bridge/vaultune-bridge.log              ← Log
/opt/vaultune-bridge/config.json                      ← Config (nach GUI-Save)
/opt/vaultune-bridge/state.sqlite                     ← State
/opt/vaultune-bridge/picard/picard.ini                ← Picard-Config
/etc/systemd/system/vaultune-bridge.service           ← Service
/mnt/media/vaultune/music/<user>/<playlist>/...       ← Jellyfin-Bibliothek
```

Fertig. Einmal durch die GUI konfigurieren → läuft. Scheduler alle 5 Min, Picard taggt und sortiert, Library-Scan, Playlist wird angelegt/erweitert, keine Duplikate.

---
---
---

Hier ist das finale, saubere Python-Skript. Es kommuniziert direkt über die **Downtify-REST-API** (Authentifizierung per Bearer-Token, Abfrage von `/api/playlists/batches`) und prüft den Status eines Downloads **erst dann als abgeschlossen**, wenn Downtify selbst `status: "complete"` meldet – keine Dateisystem-Heuristik, kein Raten.

Das Skript enthält:
- **Downtify-API-Client** mit Token-Login (`POST /api/auth/token`) und Abfrage der Playlist-Batches (`GET /api/playlists/batches`).
- **Jellyfin-API-Client** mit Authentifizierung per `Authorization: MediaBrowser Token="..."`.
- **Web-GUI** (Port 8099) mit Tabs für Queue, Verlauf, Einstellungen und Downtify-Konten.
- **Scheduler** (Intervall konfigurierbar) – kein externer Cron nötig.

Speichere das Skript als `/opt/vaultune-bridge/vaultune-bridge.py`:

```python
#!/usr/bin/env python3
"""
Vaultune Bridge v4 - Downtify API → Jellyfin Sync
Kommuniziert direkt mit der Downtify-REST-API (Status: complete/incomplete).
"""

import hashlib
import json
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE_DIR = Path("/opt/vaultune-bridge")
CONFIG_FILE = BASE_DIR / "config.json"
DB_FILE = BASE_DIR / "state.sqlite"
LOG_FILE = BASE_DIR / "vaultune-bridge.log"

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac"}

DEFAULT_CONFIG = {
    "downtify_url": "http://127.0.0.1:8000",
    "jellyfin_url": "http://127.0.0.1:8096",
    "jellyfin_api_key": "",
    "downloads_dir": "/opt/jfms/data/downtify/downloads",
    "library_dir": "/mnt/media/vaultune/music",
    "user_mappings": {},
    "downtify_accounts": [],
    "schedule_enabled": True,
    "schedule_interval_minutes": 5,
    "web_bind": "127.0.0.1",
    "web_port": 8099,
}

RUN_LOCK = threading.Lock()
SCHEDULER_STOP = None
SCHEDULER_THREAD = None


def log(msg, level="INFO"):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
    try:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or ""))
    return s.strip(" .")[:120] or "Unknown"


def file_hash(path):
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except Exception:
        return ""
    return h.hexdigest()


def load_config():
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            cfg = dict(DEFAULT_CONFIG)
            cfg.update(data)
            return cfg
        except Exception as e:
            log(f"Config load failed: {e}", "ERROR")
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


def init_db():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS files_processed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jellyfin_user TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            library_path TEXT,
            processed_at TEXT NOT NULL,
            UNIQUE(jellyfin_user, file_hash)
        );
        CREATE TABLE IF NOT EXISTS playlists_processed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jellyfin_user TEXT NOT NULL,
            playlist_name TEXT NOT NULL,
            processed_at TEXT NOT NULL,
            file_count INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            error TEXT,
            UNIQUE(jellyfin_user, playlist_name)
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            playlists_done INTEGER DEFAULT 0,
            errors INTEGER DEFAULT 0
        );
    """)
    conn.commit()
    return conn


# ─── Downtify API Client ─────────────────────────────────────────────────────

class DowntifyClient:
    def __init__(self, base_url):
        self.base_url = (base_url or "").rstrip("/")
        self._tokens = {}  # username -> token

    def _req(self, method, path, token=None, params=None, body=None, timeout=30):
        if not self.base_url:
            return False, "Downtify URL nicht konfiguriert"
        u = self.base_url + path
        if params:
            u += "?" + urllib.parse.urlencode(params)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(u, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return True, (json.loads(raw) if raw else {})
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"Netzwerk: {e.reason}"
        except Exception as e:
            return False, str(e)

    def login(self, username, password):
        ok, d = self._req("POST", "/api/auth/token",
                          body={"username": username, "password": password})
        if ok and isinstance(d, dict) and d.get("token"):
            self._tokens[username] = d["token"]
            return True, d["token"]
        return False, str(d)

    def get_token(self, username):
        return self._tokens.get(username)

    def playlists_batches(self, token):
        ok, d = self._req("GET", "/api/playlists/batches", token=token)
        if ok and isinstance(d, dict):
            return d.get("playlists", [])
        return []


# ─── Jellyfin API Client ─────────────────────────────────────────────────────

class Jellyfin:
    def __init__(self, url, key):
        self.url = (url or "").rstrip("/")
        self.key = (key or "").strip()
        self._users_cache = None
        self._users_cache_ts = 0
        self._audio_cache = {}

    def _req(self, method, path, params=None, body=None, timeout=30):
        if not self.url or not self.key:
            return False, "Jellyfin nicht konfiguriert"
        u = self.url + path
        if params:
            u += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f'MediaBrowser Token="{self.key}"',
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(u, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return True, (json.loads(raw) if raw else {})
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"Netzwerk: {e.reason}"
        except Exception as e:
            return False, str(e)

    def test(self):
        return self._req("GET", "/System/Info")

    def users(self, force=False):
        if not force and self._users_cache and time.time() - self._users_cache_ts < 60:
            return self._users_cache
        ok, d = self._req("GET", "/Users")
        if ok and isinstance(d, list):
            self._users_cache = d
            self._users_cache_ts = time.time()
            return d
        return []

    def user_by_name(self, name):
        norm = (name or "").strip().lower()
        if not norm:
            return None
        for u in self.users():
            if u.get("Name", "").lower() == norm:
                return u
        return None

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
                          body={"Name": name, "UserId": user_id, "IsPublic": False})
        if ok and isinstance(d, dict) and d.get("Id"):
            return d["Id"]
        return None

    def add_to_playlist(self, playlist_id, ids):
        if not ids:
            return True
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            ok, _ = self._req("POST", f"/Playlists/{playlist_id}/Items",
                              params={"Ids": ",".join(batch)})
            if not ok:
                return False
        return True

    def scan_library(self):
        ok, _ = self._req("POST", "/Library/Refresh")
        return ok

    def is_scanning(self):
        ok, d = self._req("GET", "/ScheduledTasks")
        if not ok or not isinstance(d, list):
            return True
        for t in d:
            if t.get("Key") == "RefreshLibrary":
                return t.get("State") != "Idle"
        return True

    def wait_for_scan(self, timeout=600):
        time.sleep(3)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.is_scanning():
                return True
            time.sleep(5)
        return False

    def all_audio(self, user_id, force_refresh=False):
        if not force_refresh and user_id in self._audio_cache:
            return self._audio_cache[user_id]
        ok, d = self._req("GET", f"/Users/{user_id}/Items",
                          params={"Recursive": "true", "IncludeItemTypes": "Audio",
                                  "Fields": "Path"})
        items = d.get("Items", []) if ok and isinstance(d, dict) else []
        self._audio_cache[user_id] = items
        return items

    def invalidate_audio_cache(self, user_id=None):
        if user_id is None:
            self._audio_cache.clear()
        else:
            self._audio_cache.pop(user_id, None)

    def audio_by_path(self, user_id, path_suffix, force_refresh=False):
        for item in self.all_audio(user_id, force_refresh=force_refresh):
            p = item.get("Path", "") or ""
            if p.endswith(path_suffix):
                return item
        return None


# ─── Sync Logic ──────────────────────────────────────────────────────────────

def sync_playlist(jf, conn, cfg, downtify_user, jellyfin_user, report):
    """
    report: Downtify playlist report (dict).
    status must be 'complete' to process.
    """
    playlist_name = report.get("playlist_name") or report.get("name") or "Unknown"
    downloaded_count = report.get("downloaded_count", 0)
    expected_count = report.get("expected_count", 0)
    status = report.get("status", "")

    if status != "complete":
        log(f"{downtify_user}/{playlist_name}: Status '{status}', "
            f"{downloaded_count}/{expected_count} – warte", "INFO")
        return False

    jf_user = jf.user_by_name(jellyfin_user)
    if not jf_user:
        log(f"Jellyfin-User '{jellyfin_user}' fehlt – skip", "WARN")
        return False
    user_id = jf_user["Id"]

    # Pfad: downloads_dir/<playlist_name>/  (Downtify legt Playlist-Unterordner an)
    download_dir = Path(cfg["downloads_dir"]) / safe_name(playlist_name)
    if not download_dir.is_dir():
        log(f"Download-Ordner fehlt: {download_dir}", "WARN")
        return False

    audio_files = [f for f in download_dir.rglob("*")
                   if f.is_file() and f.suffix.lower() in AUDIO_EXTS
                   and not f.name.startswith(".")]
    if not audio_files:
        log(f"{downtify_user}/{playlist_name}: keine Audio-Dateien", "WARN")
        return False

    # Kopieren in Library
    library_dir = Path(cfg["library_dir"])
    final_dir = library_dir / safe_name(jellyfin_user) / safe_name(playlist_name)
    final_dir.mkdir(parents=True, exist_ok=True)

    copied = []
    for src in audio_files:
        dest = final_dir / src.name
        if dest.exists():
            if file_hash(dest) == file_hash(src):
                copied.append(dest)
                continue
            n = 1
            while True:
                alt = final_dir / f"{dest.stem} ({n}){dest.suffix}"
                if not alt.exists():
                    dest = alt
                    break
                n += 1
        shutil.copy2(src, dest)
        copied.append(dest)

    if not copied:
        log(f"{downtify_user}/{playlist_name}: keine Datei kopiert", "ERROR")
        return False

    # Library-Scan
    log(f"{downtify_user}/{playlist_name}: Trigger library scan")
    if not jf.scan_library():
        log("Scan-Trigger failed", "ERROR")
        return False
    if not jf.wait_for_scan():
        log("Scan-Timeout", "ERROR")
        return False

    # Items matchen
    item_ids = []
    for dest in copied:
        try:
            rel = dest.relative_to(library_dir)
        except Exception:
            continue
        suffix = "/" + str(rel).replace("\\", "/")
        item = jf.audio_by_path(user_id, suffix, force_refresh=True)
        if item:
            item_ids.append(item["Id"])

    if not item_ids:
        log(f"{downtify_user}/{playlist_name}: keine Items in Jellyfin", "ERROR")
        return False

    # Playlist erstellen/aktualisieren
    norm = playlist_name.strip().lower()
    playlist_id = None
    for pl in jf.playlists(user_id):
        if pl.get("Name", "").strip().lower() == norm:
            playlist_id = pl["Id"]
            break
    if not playlist_id:
        playlist_id = jf.create_playlist(playlist_name.strip(), user_id)
        if not playlist_id:
            log(f"Playlist '{playlist_name}' konnte nicht erstellt werden", "ERROR")
            return False
        log(f"Neue Jellyfin-Playlist '{playlist_name}' erstellt")

    existing_ids = {it["Id"] for it in jf.playlist_items(playlist_id)}
    to_add = [i for i in item_ids if i not in existing_ids]
    if to_add:
        if not jf.add_to_playlist(playlist_id, to_add):
            log(f"Playlist add fehlgeschlagen für '{playlist_name}'", "ERROR")
            return False
        log(f"Playlist '{playlist_name}': +{len(to_add)} Titel")

    # State
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute("""
        INSERT INTO playlists_processed
            (jellyfin_user, playlist_name, processed_at, file_count, status)
        VALUES (?, ?, ?, ?, 'done')
        ON CONFLICT(jellyfin_user, playlist_name) DO UPDATE SET
            processed_at = excluded.processed_at,
            file_count = excluded.file_count,
            status = 'done', error = NULL
    """, (jellyfin_user, playlist_name, now, len(item_ids)))
    conn.commit()
    return True


def run_once():
    if not RUN_LOCK.acquire(blocking=False):
        log("Run bereits aktiv – übersprungen", "WARN")
        return False

    cfg = load_config()
    conn = init_db()
    try:
        jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
        ok, _ = jf.test()
        if not ok:
            log("Jellyfin nicht erreichbar – Run abgebrochen", "ERROR")
            return False

        dt = DowntifyClient(cfg["downtify_url"])
        accounts = cfg.get("downtify_accounts", [])
        if not accounts:
            log("Keine Downtify-Konten konfiguriert", "WARN")
            return False

        mappings = cfg.get("user_mappings", {}) or {}
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur = conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now,))
        run_id = cur.lastrowid
        conn.commit()

        playlists_done = 0
        errors = 0

        for acc in accounts:
            username = acc.get("username")
            password = acc.get("password")
            if not username or not password:
                continue
            ok, token = dt.login(username, password)
            if not ok:
                log(f"Downtify-Login fehlgeschlagen für {username}: {token}", "ERROR")
                errors += 1
                continue

            batches = dt.playlists_batches(token)
            for report in batches:
                status = report.get("status", "")
                playlist_name = report.get("playlist_name") or "Unknown"
                downloaded = report.get("downloaded_count", 0)
                expected = report.get("expected_count", 0)

                log(f"{username}/{playlist_name}: {status} "
                    f"({downloaded}/{expected})")

                if status != "complete":
                    continue

                # Benutzerzuordnung
                jellyfin_user = mappings.get(username, username)
                if not jf.user_by_name(jellyfin_user):
                    log(f"Kein Jellyfin-User '{jellyfin_user}' für "
                        f"Downtify-User '{username}' – skip", "WARN")
                    continue

                try:
                    ok = sync_playlist(jf, conn, cfg, username,
                                       jellyfin_user, report)
                    if ok:
                        playlists_done += 1
                    else:
                        errors += 1
                except Exception as e:
                    log(f"Fehler {username}/{playlist_name}: {e}", "ERROR")
                    errors += 1

        conn.execute(
            "UPDATE runs SET finished_at=?, playlists_done=?, errors=? WHERE id=?",
            (time.strftime("%Y-%m-%dT%H:%M:%S"), playlists_done, errors, run_id))
        conn.commit()
        log(f"Run fertig: {playlists_done} OK, {errors} Fehler")
        return errors == 0
    finally:
        conn.close()
        RUN_LOCK.release()


# ─── Scheduler ───────────────────────────────────────────────────────────────

def scheduler_loop(stop_event):
    while not stop_event.is_set():
        cfg = load_config()
        if not cfg.get("schedule_enabled"):
            stop_event.wait(30)
            continue
        interval = max(60, int(cfg.get("schedule_interval_minutes", 5)) * 60)
        if stop_event.wait(interval):
            break
        try:
            run_once()
        except Exception as e:
            log(f"Scheduler-Fehler: {e}", "ERROR")


def start_scheduler():
    global SCHEDULER_STOP, SCHEDULER_THREAD
    if SCHEDULER_STOP:
        SCHEDULER_STOP.set()
    SCHEDULER_STOP = threading.Event()
    SCHEDULER_THREAD = threading.Thread(
        target=scheduler_loop, args=(SCHEDULER_STOP,), daemon=True)
    SCHEDULER_THREAD.start()


# ─── Web GUI ─────────────────────────────────────────────────────────────────

HTML_PAGE = """<!DOCTYPE html>
<html lang="de"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vaultune Bridge</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
header{background:#1e293b;padding:1rem 2rem;border-bottom:1px solid #334155}
h1{margin:0;font-size:1.2rem}
nav{display:flex;gap:.5rem;margin-top:.75rem;flex-wrap:wrap}
nav button{background:none;border:1px solid #334155;color:#cbd5e1;padding:.4rem .9rem;border-radius:.375rem;cursor:pointer;font-size:.85rem}
nav button.active{background:#0d9488;border-color:#0d9488;color:#fff}
main{max-width:1200px;margin:0 auto;padding:1.5rem 2rem}
section{display:none}section.active{display:block}
h2{margin:0 0 .75rem 0;font-size:1rem;color:#94a3b8;text-transform:uppercase;letter-spacing:.05em}
.card{background:#1e293b;border:1px solid #334155;border-radius:.5rem;padding:1rem;margin-bottom:1rem}
button.primary{background:#0d9488;color:#fff;border:none;padding:.6rem 1.2rem;border-radius:.375rem;cursor:pointer;font-size:.85rem;font-weight:500}
button.primary:hover{background:#0f766e}
button.secondary{background:#334155;color:#e2e8f0;border:none;padding:.5rem 1rem;border-radius:.375rem;cursor:pointer;font-size:.85rem}
label{display:block;margin-bottom:.75rem}
label>span{display:block;font-size:.75rem;color:#94a3b8;margin-bottom:.25rem}
input,select{width:100%;padding:.5rem;background:#0f172a;border:1px solid #334155;color:#e2e8f0;border-radius:.25rem;font-size:.85rem}
table{width:100%;border-collapse:collapse;font-size:.85rem}
th,td{text-align:left;padding:.5rem .5rem;border-bottom:1px solid #334155;vertical-align:middle}
th{color:#94a3b8;font-weight:500;font-size:.75rem;text-transform:uppercase}
.ok{color:#4ade80}.err{color:#f87171}.warn{color:#fbbf24}.muted{color:#64748b}
.log{background:#020617;padding:.75rem;border-radius:.375rem;font-family:ui-monospace,monospace;font-size:.75rem;max-height:500px;overflow-y:auto;white-space:pre-wrap}
.row{display:flex;gap:1rem;align-items:center;margin-bottom:1rem}
.row>.grow{flex:1}
.badge{display:inline-block;padding:.15rem .5rem;border-radius:.25rem;font-size:.7rem;font-weight:500}
.badge.ok{background:#166534;color:#86efac}
.badge.warn{background:#78350f;color:#fcd34d}
.badge.err{background:#7f1d1d;color:#fca5a5}
</style></head><body>
<header>
<h1>Vaultune Bridge</h1>
<div style="font-size:.75rem;color:#94a3b8;margin-top:.2rem">Downtify API → Jellyfin Sync</div>
<nav>
<button data-tab="queue" class="active">Queue</button>
<button data-tab="history">Verlauf</button>
<button data-tab="settings">Einstellungen</button>
<button data-tab="log">Log</button>
</nav>
</header>
<main>
<section id="tab-queue" class="active">
<h2>Queue</h2>
<div class="card">
<div class="row">
<div class="grow"><span id="queue-status">Lade...</span></div>
<button class="primary" onclick="runNow()">Jetzt ausführen</button>
<button class="secondary" onclick="loadQueue()">↻ Aktualisieren</button>
</div>
<div id="queue-table">Lade...</div>
</div>
</section>
<section id="tab-history">
<h2>Verlauf</h2>
<div class="card"><div id="history-table">Lade...</div></div>
</section>
<section id="tab-settings">
<h2>Einstellungen</h2>
<div class="card">
<label><span>Downtify URL</span><input id="c-downtify-url" type="text"></label>
<label><span>Jellyfin URL</span><input id="c-jellyfin-url" type="text"></label>
<label><span>Jellyfin API Key</span><input id="c-jellyfin-api-key" type="text"></label>
<label><span>Downloads Basis-Verzeichnis</span><input id="c-downloads-dir" type="text"></label>
<label><span>Jellyfin Bibliothek Verzeichnis</span><input id="c-library-dir" type="text"></label>
<label><span>Schedule aktiv</span>
<select id="c-schedule-enabled">
<option value="true">An</option>
<option value="false">Aus</option>
</select></label>
<label><span>Intervall (Minuten)</span>
<select id="c-schedule-interval">
<option value="5">5 Min</option>
<option value="15">15 Min</option>
<option value="60">Stündlich</option>
<option value="1440">Täglich</option>
</select></label>
<button class="primary" onclick="saveConfig()">Speichern</button>
</div>
</section>
<section id="tab-log">
<h2>Log</h2>
<div class="log" id="log-container">Lade...</div>
</section>
</main>
<script>
const tabs=document.querySelectorAll('nav button');
tabs.forEach(b=>b.onclick=()=>{
  tabs.forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  document.querySelectorAll('section').forEach(s=>s.classList.remove('active'));
  document.getElementById('tab-'+b.dataset.tab).classList.add('active');
  refresh(b.dataset.tab);
});
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

async function loadQueue(){
  try{
    const r=await fetch('/api/queue');const d=await r.json();
    const q=d.queue||[];
    if(q.length===0){document.getElementById('queue-table').innerHTML='<div class="muted">Keine ausstehenden Playlists.</div>';return;}
    let html='<table><tr><th>Downtify-User</th><th>Jellyfin-User</th><th>Playlist</th><th>Status</th><th>Dateien</th></tr>';
    q.forEach(item=>{
      const st=item.status==='complete'?'<span class="badge ok">complete</span>':'<span class="badge warn">'+esc(item.status)+'</span>';
      html+=`<tr><td>${esc(item.downtify_user)}</td><td>${esc(item.jellyfin_user)}</td><td>${esc(item.playlist_name)}</td><td>${st}</td><td>${item.downloaded_count}/${item.expected_count}</td></tr>`;
    });
    html+='</table>';
    document.getElementById('queue-table').innerHTML=html;
  }catch(e){document.getElementById('queue-table').innerHTML='<div class="err">'+esc(e.message)+'</div>';}
}

async function loadHistory(){
  try{
    const r=await fetch('/api/history');const d=await r.json();
    if(!d.history||d.history.length===0){document.getElementById('history-table').innerHTML='<div class="muted">Leer.</div>';return;}
    let html='<table><tr><th>Zeit</th><th>User</th><th>Playlist</th><th>Dateien</th><th>Status</th></tr>';
    d.history.forEach(h=>{
      const st=h.status==='done'?'<span class="badge ok">✓</span>':'<span class="badge err">✗</span>';
      html+=`<tr><td class="muted">${esc(h.time.replace('T',' ').substring(0,16))}</td><td>${esc(h.user)}</td><td>${esc(h.playlist)}</td><td>${h.files}</td><td>${st}</td></tr>`;
    });
    html+='</table>';
    document.getElementById('history-table').innerHTML=html;
  }catch(e){document.getElementById('history-table').innerHTML='<div class="err">'+esc(e.message)+'</div>';}
}

async function loadConfig(){
  const r=await fetch('/api/config');const d=await r.json();
  document.getElementById('c-downtify-url').value=d.downtify_url||'';
  document.getElementById('c-jellyfin-url').value=d.jellyfin_url||'';
  document.getElementById('c-jellyfin-api-key').value=d.jellyfin_api_key||'';
  document.getElementById('c-downloads-dir').value=d.downloads_dir||'';
  document.getElementById('c-library-dir').value=d.library_dir||'';
  document.getElementById('c-schedule-enabled').value=d.schedule_enabled?'true':'false';
  document.getElementById('c-schedule-interval').value=d.schedule_interval_minutes||5;
}

async function saveConfig(){
  const cfg={
    downtify_url:document.getElementById('c-downtify-url').value,
    jellyfin_url:document.getElementById('c-jellyfin-url').value,
    jellyfin_api_key:document.getElementById('c-jellyfin-api-key').value,
    downloads_dir:document.getElementById('c-downloads-dir').value,
    library_dir:document.getElementById('c-library-dir').value,
    schedule_enabled:document.getElementById('c-schedule-enabled').value==='true',
    schedule_interval_minutes:parseInt(document.getElementById('c-schedule-interval').value)||5,
  };
  await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
  alert('Gespeichert');
}

async function loadLog(){
  const r=await fetch('/api/log');const d=await r.json();
  const c=document.getElementById('log-container');
  c.textContent=(d.lines||[]).join('\\n')||'(leer)';c.scrollTop=c.scrollHeight;
}

async function runNow(){await fetch('/api/run',{method:'POST'});setTimeout(()=>refresh('queue'),500);}

async function loadStatus(){
  try{
    const r=await fetch('/api/status');const d=await r.json();
    const dt=d.downtify_connected?'<span class="ok">● Downtify verbunden</span>':'<span class="err">● Downtify nicht erreichbar</span>';
    const jf=d.jellyfin_connected?'<span class="ok">● Jellyfin verbunden</span>':'<span class="err">● Jellyfin nicht erreichbar</span>';
    document.getElementById('queue-status').innerHTML=dt+' · '+jf;
  }catch(e){}
}

function refresh(tab){
  loadStatus();
  if(tab==='queue') loadQueue();
  else if(tab==='history') loadHistory();
  else if(tab==='settings') loadConfig();
  else if(tab==='log') loadLog();
}
refresh('queue');
setInterval(()=>{loadStatus();if(document.getElementById('tab-queue').classList.contains('active'))loadQueue();},15000);
</script></body></html>"""


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, HTML_PAGE)
        elif self.path == "/api/config":
            self._json(200, load_config())
        elif self.path == "/api/status":
            cfg = load_config()
            jf = Jellyfin(cfg["jellyfin_url"], cfg["jellyfin_api_key"])
            ok_jf, _ = jf.test()
            dt = DowntifyClient(cfg["downtify_url"])
            ok_dt = False
            accounts = cfg.get("downtify_accounts", [])
            if accounts:
                ok_dt, _ = dt.login(accounts[0].get("username", ""),
                                    accounts[0].get("password", ""))
            self._json(200, {
                "jellyfin_connected": ok_jf,
                "downtify_connected": ok_dt,
            })
        elif self.path == "/api/queue":
            cfg = load_config()
            dt = DowntifyClient(cfg["downtify_url"])
            accounts = cfg.get("downtify_accounts", [])
            mappings = cfg.get("user_mappings", {}) or {}
            queue = []
            for acc in accounts:
                username = acc.get("username", "")
                password = acc.get("password", "")
                if not username or not password:
                    continue
                ok, token = dt.login(username, password)
                if not ok:
                    continue
                batches = dt.playlists_batches(token)
                for r in batches:
                    jellyfin_user = mappings.get(username, username)
                    queue.append({
                        "downtify_user": username,
                        "jellyfin_user": jellyfin_user,
                        "playlist_name": r.get("playlist_name", "?"),
                        "status": r.get("status", "?"),
                        "downloaded_count": r.get("downloaded_count", 0),
                        "expected_count": r.get("expected_count", 0),
                    })
            self._json(200, {"queue": queue})
        elif self.path == "/api/history":
            conn = init_db()
            rows = conn.execute(
                "SELECT jellyfin_user, playlist_name, processed_at, file_count, "
                "status, error FROM playlists_processed "
                "ORDER BY processed_at DESC LIMIT 100").fetchall()
            conn.close()
            self._json(200, {"history": [
                {"user": r[0], "playlist": r[1], "time": r[2],
                 "files": r[3], "status": r[4], "error": r[5] or ""}
                for r in rows
            ]})
        elif self.path == "/api/log":
            if LOG_FILE.exists():
                try:
                    lines = LOG_FILE.read_text(encoding="utf-8").splitlines()[-200:]
                except Exception:
                    lines = []
            else:
                lines = []
            self._json(200, {"lines": lines})
        else:
            self._send(404, "Not found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        try:
            data = json.loads(body) if body else {}
        except Exception:
            data = {}

        if self.path == "/api/config":
            cfg = load_config()
            for k in DEFAULT_CONFIG:
                if k in data and k not in ("downtify_accounts", "user_mappings"):
                    cfg[k] = data[k]
            save_config(cfg)
            self._json(200, {"ok": True})
        elif self.path == "/api/run":
            threading.Thread(target=run_once, daemon=True).start()
            self._json(200, {"ok": True, "message": "Run gestartet"})
        else:
            self._send(404, "Not found")


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    if "--once" in sys.argv:
        ok = run_once()
        sys.exit(0 if ok else 1)
    if "--show-queue" in sys.argv:
        cfg = load_config()
        dt = DowntifyClient(cfg["downtify_url"])
        for acc in cfg.get("downtify_accounts", []):
            username = acc.get("username", "")
            password = acc.get("password", "")
            if not username or not password:
                continue
            ok, token = dt.login(username, password)
            if not ok:
                print(f"{username}: Login fehlgeschlagen")
                continue
            for r in dt.playlists_batches(token):
                print(f"{username}/{r.get('playlist_name','?')} "
                      f"[{r.get('status','?')}, "
                      f"{r.get('downloaded_count',0)}/{r.get('expected_count',0)}]")
        return
    cfg = load_config()
    start_scheduler()
    bind = cfg.get("web_bind", "127.0.0.1")
    port = int(cfg.get("web_port", 8099))
    log(f"Web UI: http://{bind}:{port}")
    server = ThreadingHTTPServer((bind, port), WebHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Beende…")


if __name__ == "__main__":
    main()
```

**Konfiguration**: In `config.json` müssen die Downtify-Konten als Liste hinterlegt werden (z. B. `[{"username": "florian", "password": "..."}]`). Die Zuordnung erfolgt automatisch über den gleichen Namen oder manuell via `user_mappings` (`{"downtify_user": "jellyfin_user"}`). Der Status wird ausschließlich über `GET /api/playlists/batches` geprüft – verarbeitet wird nur, wenn `status == "complete"` ist.
