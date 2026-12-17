#!/usr/bin/env python3
"""
Vaultune 16.0 — Final
Setup-Wizard, vereinfachte GUI, Smart-Jellyfin-Merge, direktes Cron-Management,
Scan-Coalescing, getrennte Removal-Entscheidungen, Spotify-Discovery.
Debian + Windows, GUI + CLI.

Start:
 - chmod +x Vaultune.py
 - ./Vaultune.py

CLI:
 - GUI: ./Vaultune.py (oder Doppelklick)
 - Setup erneut: ./Vaultune.py --setup
 - Cron-Update (wie vom Cronjob aufgerufen): ./Vaultune.py update --all
 - Nur Sync: ./Vaultune.py sync alice
 - Nur Export: ./Vaultune.py export alice --music-root /mnt/music
 - CLI-Hilfe: ./Vaultune.py --help
"""
import argparse, json, os, re, shutil, subprocess, sys, threading, time
import urllib.request, urllib.parse, urllib.error, uuid
from pathlib import Path

APP_NAME, VERSION = "Vaultune", "16.0"
ACCENT, BG_MAIN, BG_SIDE = "#0D9488", "#F8FAFC", "#0F172A"
TEXT_DARK, TEXT_MUTED = "#0F172A", "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
VTAG_KEY = "comment"
VTAG_RE = re.compile(r"\[VAULTUNE:(\w+)\]")
VAULTUNE_CRON_MARKER = "# VAULTUNE_CRON"

HOME = Path.home()
CONFIG_DIR = (Path(os.environ.get("APPDATA", HOME)) if sys.platform == "win32"
              else Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config"))) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
DATA_DIR = HOME / "Music" / APP_NAME
DOWNLOADS_DIR = DATA_DIR / "downloads"
TEMP_DIR = DATA_DIR / "tmp"
for d in (CONFIG_DIR, DATA_DIR, DOWNLOADS_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------- Basic helpers ----------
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

def ffprobe_available(): return which("ffprobe") is not None
def ffmpeg_available(): return which("ffmpeg") is not None
def picard_available(): return which("picard") or which("MusicBrainzPicard") is not None

def open_in_picard(path):
    p = which("picard") or which("MusicBrainzPicard")
    if not p: return False, "MusicBrainz Picard nicht gefunden."
    try:
        subprocess.Popen([p, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "Picard geöffnet."
    except Exception as e: return False, str(e)

def sanitize(name, maxlen=80):
    if not name: return "Unknown"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name or "Unknown")[:maxlen]

def normalize(s):
    if not s: return ""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", s.lower())).strip()

def scan_audio(folder):
    if not folder or not folder.exists(): return []
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                  and ".vtmp." not in p.name)

def detect_source(url):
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
    except Exception:
        return False

def _apt_install(*packages):
    if not packages: return True
    if not which("apt-get"): return False
    cmd = ["apt-get", "install", "-y"] + list(packages)
    if os.geteuid() != 0:
        if which("pkexec"): cmd = ["pkexec"] + cmd
        elif which("sudo"): cmd = ["sudo"] + cmd
        else: return False
    try:
        r = subprocess.run(cmd, timeout=600)
        return r.returncode == 0
    except Exception:
        return False

def _ask(prompt, default="", valid=None):
    while True:
        suffix = f" [{default}]" if default else ""
        try:
            ans = input(f"  {prompt}{suffix}: ").strip()
        except EOFError:
            return default
        if not ans: ans = default
        if valid and ans not in valid:
            print(f"    ✗ Ungültig. Erlaubt: {', '.join(sorted(valid))}")
            continue
        return ans

def _ask_yn(prompt, default="n"):
    val = _ask(prompt, default, valid={"j", "n", "J", "N", "y", "Y"}).lower()
    return val in ("j", "y")

# ---------- Crontab helpers ----------
def _get_crontab():
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""

def _set_crontab(content):
    try:
        r = subprocess.run(["crontab", "-"], input=content, text=True,
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False

def _install_cron(line):
    existing = _get_crontab()
    lines = [l for l in existing.splitlines()
             if VAULTUNE_CRON_MARKER not in l and "Vaultune.py update" not in l]
    lines.append(f"{line} {VAULTUNE_CRON_MARKER}")
    return _set_crontab("\n".join(lines) + "\n")

def _remove_cron():
    existing = _get_crontab()
    if not existing: return True
    lines = [l for l in existing.splitlines()
             if VAULTUNE_CRON_MARKER not in l and "Vaultune.py update" not in l]
    return _set_crontab("\n".join(lines) + "\n")

def _current_cron():
    for l in _get_crontab().splitlines():
        if VAULTUNE_CRON_MARKER in l:
            return l.replace(VAULTUNE_CRON_MARKER, "").strip()
    return ""

def _build_cron_line(hour, minute):
    script = Path(__file__).resolve()
    log_path = DATA_DIR / "cron.log"
    return f"{minute} {hour} * * * {sys.executable} {script} update --all >> {log_path} 2>&1"

# ---------- Metadata + Tagging ----------
_META_CACHE = {}

def get_tags_ffprobe(path, use_cache=True):
    if not ffprobe_available(): return {}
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
    if not ffmpeg_available(): return False
    path = Path(path)
    if not path.exists(): return False
    existing = get_tags_ffprobe(path, use_cache=False).get(VTAG_KEY, "")
    marker = f"[VAULTUNE:{origin}]"
    if marker in existing: return True
    new_comment = f"{existing} {marker}".strip() if existing else marker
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

def picard_naming_path(path, root, user):
    artist, album, track, title = extract_meta(path)
    return root.joinpath(sanitize(user), sanitize(artist), sanitize(album),
                         f"{track}. {sanitize(title)}{path.suffix.lower()}")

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

def _strip_from_m3u8(m3u_path, titles_to_remove, base_dir=None):
    """Entfernt Einträge aus einer M3U8 wenn Titel matcht ODER Datei fehlt."""
    m3u_path = Path(m3u_path)
    if not m3u_path.exists(): return False
    try: lines = m3u_path.read_text(encoding="utf-8").splitlines()
    except Exception: return False
    norm_remove = {normalize(t) for t in titles_to_remove}
    base = Path(base_dir) if base_dir else m3u_path.parent
    out, removed, i = [], 0, 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF"):
            path_line = lines[i+1].strip() if i+1 < len(lines) else ""
            title_match = normalize(Path(path_line).stem) in norm_remove
            file_missing = False
            if path_line and not path_line.startswith("#"):
                try:
                    p = Path(path_line)
                    if not p.is_absolute(): p = base / p
                    file_missing = not p.exists()
                except Exception:
                    pass
            if title_match or file_missing:
                removed += 1; i += 2; continue
        out.append(line); i += 1
    if removed == 0: return False
    m3u_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return True

# ---------- Spotify Discovery ----------
def fetch_spotify_playlists(username):
    url = f"https://open.spotify.com/user/{username}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", errors="replace")
        ids = re.findall(r"/playlist/([a-zA-Z0-9]+)", html)
        seen, result = set(), []
        for pid in ids:
            if pid in seen: continue
            seen.add(pid)
            result.append(f"https://open.spotify.com/playlist/{pid}")
        return result, None
    except Exception as e: return None, str(e)

# ---------- Track Listing ----------
def list_tracks_ytdlp(url):
    rc, out, err = run_cmd(["yt-dlp", "--flat-playlist", "--print", "%(title)s", url], timeout=120)
    if rc != 0: return None, err or "yt-dlp Fehler"
    return [l.strip() for l in out.splitlines() if l.strip()], None

def list_tracks_spotdl(url, cookies=""):
    tmp = TEMP_DIR / f"spotdl_{uuid.uuid4().hex[:8]}.spotdl"
    cmd = ["spotdl", "save", url, "--save-file", str(tmp)]
    ck_file = None
    if cookies:
        ck_file = TEMP_DIR / f"ck_{uuid.uuid4().hex[:8]}.txt"
        ck_file.write_text(cookies, "utf-8")
        cmd += ["--cookie-file", str(ck_file)]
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
    if ck_file: ck_file.unlink(missing_ok=True)
    if rc != 0: return None, err or "spotdl Fehler"
    return titles, None

def list_tracks(source, url, cookies=""):
    if source in ("youtube", "soundcloud"): return list_tracks_ytdlp(url)
    if source == "spotify": return list_tracks_spotdl(url, cookies)
    return None, "Apple: kein Listing ohne Token"

# ---------- Jellyfin Client ----------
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

    def update_playlist(self, playlist_id, name=None, ids=None, is_public=None):
        body = {}
        if name is not None: body["Name"] = name
        if ids is not None: body["Ids"] = ids
        if is_public is not None: body["IsPublic"] = is_public
        self._req("POST", f"/Playlists/{playlist_id}", body=body)

    def get_playlist_items(self, playlist_id, user_id):
        res = self._req("GET", f"/Playlists/{playlist_id}/Items",
                        {"UserId": user_id, "Fields": "Path"})
        return (res or {}).get("Items", [])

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
                if (key == "refreshlibrary" or "library" in cat) and \
                   state in ("Running", "Cancelling"):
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
                if (key == "refreshlibrary" or "library" in cat) and \
                   state in ("Running", "Cancelling"):
                    return True, t.get("CurrentProgressPercentage"), t.get("Name", "")
            return False, None, ""
        except Exception:
            return False, None, ""

class JellyfinScanService:
    def __init__(self, client, log=print):
        self.client = client; self.log = log
        self._lock = threading.Lock()
        self._scan_in_progress = False

    def scan_and_wait(self, timeout=300):
        with self._lock:
            if self._scan_in_progress:
                self.log("ℹ Scan läuft bereits")
            running = self.client.is_scan_running()
            if running:
                self.log("ℹ Library-Scan läuft bereits — warte…")
            else:
                if not self.client.trigger_library_scan():
                    self.log("✗ Scan konnte nicht gestartet werden")
                    return False
                self.log("→ Library-Scan gestartet")
                time.sleep(1.5)
            self._scan_in_progress = True
        start = time.time(); last_log = 0
        while time.time() - start < timeout:
            time.sleep(2)
            running, pct, name = self.client.scan_progress()
            if not running:
                self.log(f"✓ Scan fertig ({time.time()-start:.0f}s)")
                with self._lock: self._scan_in_progress = False
                return True
            if time.time() - last_log > 15:
                if pct is not None:
                    self.log(f"⏳ Scan: {pct:.0f}% ({name})")
                else:
                    self.log(f"⏳ Scan läuft ({time.time()-start:.0f}s)")
                last_log = time.time()
        self.log(f"⚠ Scan-Timeout nach {timeout}s")
        with self._lock: self._scan_in_progress = False
        return False

# ---------- M3U Matching + Merge ----------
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

def _merge_ids(current_ids, target_ids, prev_vaultune_ids, mode="smart"):
    """Berechnet finale ID-Liste für Jellyfin-Playlist.

    mode: smart | append_only | overwrite
    Returns: (final_ids, added, removed, manual_count)
    """
    current_set = set(current_ids)
    target_set = set(target_ids)
    prev_set = set(prev_vaultune_ids or [])

    if mode == "overwrite":
        return (list(target_ids),
                len(target_set - current_set),
                len(current_set - target_set),
                0)

    if prev_set:
        manual_set = current_set - prev_set
    else:
        manual_set = current_set - target_set

    if mode == "append_only":
        to_add = [i for i in target_ids if i not in current_set]
        final = list(current_ids) + to_add
        return final, len(to_add), 0, len(manual_set)

    # smart: target zuerst, dann manual (nicht in target)
    final = []; seen = set()
    for i in target_ids:
        if i not in seen:
            final.append(i); seen.add(i)
    for i in current_ids:
        if i not in seen and i in manual_set:
            final.append(i); seen.add(i)

    added = len(set(final) - current_set)
    removed = len(current_set - set(final))
    return final, added, removed, len(manual_set)

def import_m3u_to_jellyfin(client, user_id, m3u_path, playlist_name,
                           is_public=False, log=print, mode="smart",
                           sync_state_prev=None, sync_state_out=None):
    """Importiert M3U8 als Jellyfin-Playlist mit Smart-Merge.

    mode:
      smart       — target ∪ manual_adds (Vaultune entfernt eigene weggefallene Tracks)
      append_only — current ∪ target (nie entfernen)
      overwrite   — target (exakt ersetzen)
    """
    tracks = _read_m3u(m3u_path)
    if not tracks:
        log(f"ℹ Keine Tracks in {m3u_path}"); return
    lib = client.library_audio_paths(user_id)
    index = _build_index(lib)
    ids, missing = [], 0
    for line in tracks:
        hit = _find_match(line, index)
        if hit is None: missing += 1; continue
        ids.append(hit)
    log(f"  M3U: {len(tracks)} Tracks, matched: {len(tracks)-missing}, fehlend: {missing}")

    existing = client.find_playlist(user_id, playlist_name)
    if not existing:
        client.create_playlist(user_id, playlist_name, ids, is_public=is_public)
        log(f"  ✓ '{playlist_name}' erstellt ({len(ids)} Tracks)")
        if sync_state_out is not None:
            sync_state_out[playlist_name] = list(ids)
        return

    pl_id = existing["Id"]
    current_items = client.get_playlist_items(pl_id, user_id)
    current_ids = [it["Id"] for it in current_items]

    if not current_ids:
        log(f"  ℹ '{playlist_name}' existiert aber ist leer — wird befüllt")

    final_ids, added, removed, manual = _merge_ids(
        current_ids, ids, sync_state_prev, mode
    )

    if final_ids == current_ids:
        log(f"  ✓ '{playlist_name}': unverändert "
            f"({len(current_ids)} Tracks, {manual} manuell)")
    else:
        client.update_playlist(pl_id, name=playlist_name,
                               ids=final_ids, is_public=is_public)
        extra = f", {manual} manuell erhalten" if manual else ""
        log(f"  ✓ '{playlist_name}': +{added} / -{removed} "
            f"(mode={mode}{extra}, jetzt {len(final_ids)} Tracks)")

    if sync_state_out is not None:
        if mode == "append_only":
            prev = sync_state_prev or []
            sync_state_out[playlist_name] = list(set(prev) | set(ids))
        else:
            sync_state_out[playlist_name] = list(ids)

# ---------- Config ----------
class Config:
    def __init__(self):
        self.data = {
            "users": {},
            "settings": {
                "music_root": "", "playlist_root": "", "auto_map": False,
                "default_format": "mp3",
                "jellyfin_url": "", "jellyfin_api_key": "",
                "jellyfin_user_map": {},
                "on_track_removed_file": "keep_file",
                "on_track_removed_from_local_playlist": True,
                "on_track_removed_from_jellyfin_playlist": True,
                "manual_file_action": "keep",
                "scan_after_download": True,
                "jellyfin_after_scan": True,
                "scan_timeout": 300,
                "scan_per_download": False,
                "opt_mediathek": True,
                "opt_playlists": True,
                "opt_check": False,
            },
        }
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text("utf-8"))
                self.data.update(loaded)
                self.data.setdefault("settings", {})
                s = self.data["settings"]
                # Migration: alt -> neu
                if "on_track_removed" in s and "on_track_removed_file" not in s:
                    s["on_track_removed_file"] = s["on_track_removed"]
                s.pop("on_track_removed", None)
                for k, v in [("jellyfin_user_map", {}), ("scan_after_download", True),
                             ("jellyfin_after_scan", True), ("scan_timeout", 300),
                             ("scan_per_download", False),
                             ("on_track_removed_file", "keep_file"),
                             ("on_track_removed_from_local_playlist", True),
                             ("on_track_removed_from_jellyfin_playlist", True),
                             ("manual_file_action", "keep"),
                             ("opt_mediathek", True), ("opt_playlists", True),
                             ("opt_check", False)]:
                    s.setdefault(k, v)
                for uname, u in self.data.get("users", {}).items():
                    u.setdefault("jellyfin_sync_state", {})
            except Exception: pass

    def save(self):
        try: CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e: print(f"Warnung: {e}")

    @property
    def users(self): return self.data["users"]
    @property
    def settings(self): return self.data["settings"]
    def get_user(self, name): return self.users.get(name)

    def add_user(self, name):
        if name not in self.users:
            self.users[name] = {
                "name": name, "accounts": {"apple": [], "spotify": []},
                "mediatheks": [], "playlists": [],
                "spotify_username": "", "apple_username": "",
                "picard_after_sync": False,
                "last_hashes": {}, "last_tracks": {},
                "jellyfin_sync_state": {},
            }
            self.save()
        return self.users[name]

    def remove_user(self, name):
        if name in self.users:
            del self.users[name]; self.save(); return True
        return False

    def add_account(self, user, source, label, value):
        u = self.add_user(user)
        for acc in u["accounts"].get(source, []):
            if acc["label"] == label:
                acc["token" if source == "apple" else "cookies"] = value
                self.save(); return
        acc = {"label": label}
        acc["token" if source == "apple" else "cookies"] = value
        u["accounts"].setdefault(source, []).append(acc)
        self.save()

    def account_value(self, user, source, label):
        u = self.get_user(user)
        if not u: return ""
        for acc in u["accounts"].get(source, []):
            if acc["label"] == label:
                return acc.get("token" if source == "apple" else "cookies", "")
        return ""

    def add_mediathek(self, user, source, account, url):
        u = self.add_user(user)
        if not any(m["source"] == source and m["account"] == account and m["url"] == url
                   for m in u["mediatheks"]):
            u["mediatheks"].append({"source": source, "account": account, "url": url})
            self.save()

    def add_playlist(self, user, name, source, account, url):
        u = self.add_user(user)
        if not any(p["url"] == url for p in u["playlists"]):
            u["playlists"].append({"name": name, "source": source,
                                   "account": account, "url": url, "auto": False})
            self.save()

# ---------- Setup Wizard ----------
def needs_setup(cfg):
    return (not cfg.users or not cfg.settings.get("music_root"))

def _install_missing_tools():
    print("  Prüfe Abhängigkeiten…")
    apt_packages = []
    if not _has_tkinter(): apt_packages.append("python3-tk")
    if not ffmpeg_available(): apt_packages.append("ffmpeg")
    if apt_packages:
        print(f"  → apt-get install: {' '.join(apt_packages)}")
        if _apt_install(*apt_packages):
            print("  ✓ apt-Pakete installiert")
        else:
            print("  ⚠ apt fehlgeschlagen — bitte manuell:")
            print(f"     sudo apt-get install {' '.join(apt_packages)}")
    pip_missing = [p for p in ("gamdl", "spotdl", "yt-dlp") if not tool_installed(p)]
    if pip_missing:
        print(f"  → pip install: {' '.join(pip_missing)}")
        for p in pip_missing:
            rc, _, err = run_cmd([sys.executable, "-m", "pip", "install",
                                  "--upgrade", "--user", p], timeout=600)
            if rc != 0:
                rc, _, err = run_cmd([sys.executable, "-m", "pip", "install",
                                      "--upgrade", p], timeout=600)
            if rc == 0: print(f"  ✓ {p}")
            else: print(f"  ⚠ {p}: {(err or '')[:80]}")
    if not ffmpeg_available():
        print("  ⚠ ffmpeg/ffprobe nicht gefunden — Audio-Konvertierung scheitert.")
    else:
        print("  ✓ ffmpeg vorhanden")

def first_run_setup(cfg):
    print("=" * 64)
    print(f"  {APP_NAME} {VERSION} — Ersteinrichtung")
    print("=" * 64); print()

    print("→ Schritt 1/7: Abhängigkeiten installieren")
    _install_missing_tools(); print()

    print("→ Schritt 2/7: Musik-Zielordner")
    default_music = str(HOME / "Music" / APP_NAME / "library")
    music_root = _ask("Musik-Zielordner", default_music)
    try: Path(music_root).mkdir(parents=True, exist_ok=True)
    except Exception as e: print(f"  ⚠ {e}")
    cfg.settings["music_root"] = music_root
    print(f"  ✓ {music_root}"); print()

    print("→ Schritt 3/7: Playlist-Zielordner (Enter = wie Musik)")
    playlist_root = _ask("Playlist-Zielordner", music_root)
    try: Path(playlist_root).mkdir(parents=True, exist_ok=True)
    except Exception as e: print(f"  ⚠ {e}")
    cfg.settings["playlist_root"] = playlist_root
    print(f"  ✓ {playlist_root}"); print()

    print("→ Schritt 4/7: Standardverhalten")
    print()
    print("  Manuelle Dateien (nicht von Vaultune geladen):")
    print("    keep = behalten + taggen (empfohlen)")
    print("    move_removed = nach _removed/")
    print("    delete = löschen")
    print("    ask = jedes Mal fragen")
    print("    ignore = ignorieren")
    mfa = _ask("Aktion", "keep",
               valid={"keep", "move_removed", "delete", "ask", "ignore"})
    cfg.settings["manual_file_action"] = mfa; print()

    print("  Entfernte Titel (aus Source-Playlist gelöscht):")
    print("    Datei-Aktion:")
    print("      keep_file = Datei behalten (empfohlen)")
    print("      move_removed = nach _removed/")
    print("      delete = löschen")
    otr = _ask("Datei-Aktion", "keep_file",
               valid={"keep_file", "move_removed", "delete"})
    cfg.settings["on_track_removed_file"] = otr
    cfg.settings["on_track_removed_from_local_playlist"] = _ask_yn(
        "Auch aus lokaler Playlist (.m3u8) entfernen?", "j")
    cfg.settings["on_track_removed_from_jellyfin_playlist"] = _ask_yn(
        "Auch aus Jellyfin-Playlist entfernen? (n = append-only, nichts wird gelöscht)", "j")
    print()

    print("→ Schritt 5/7: Jellyfin (optional, Enter = überspringen)")
    jf_url = _ask("Server-URL (z.B. http://127.0.0.1:8096)", "")
    if jf_url:
        jf_key = _ask("API-Key", "")
        if jf_key:
            cfg.settings["jellyfin_url"] = jf_url
            cfg.settings["jellyfin_api_key"] = jf_key
            print("  ✓ Jellyfin konfiguriert (User-Mapping später im Tab 'Jellyfin')")
        else:
            print("  ⚠ Kein API-Key — übersprungen")
    else:
        print("  ℹ Jellyfin übersprungen")
    print()

    print("→ Schritt 6/7: Erster Vaultune-Nutzer (erforderlich)")
    while True:
        uname = _ask("Nutzer-Name", "user").strip()
        if uname: break
        print("  ✗ Name darf nicht leer sein.")
    u = cfg.add_user(uname)
    print(f"  ✓ Nutzer '{uname}' angelegt")
    sp_user = _ask("Spotify-Username (optional, Enter = leer)", "")
    if sp_user:
        u["spotify_username"] = sp_user
        print(f"  ✓ Spotify-Username: {sp_user}")
    print()
    print("  Weitere Accounts/Playlists danach in GUI (Tab 'Nutzer') oder CLI.")
    print()

    print("→ Schritt 7/7: Automatischer Cronjob (optional)")
    if _ask_yn("Täglich automatisch 'update --all' ausführen?", "n"):
        hour = _ask("Stunde (0-23)", "4")
        minute = _ask("Minute (0-59)", "0")
        try:
            h, m = int(hour), int(minute)
            if not (0 <= h <= 23 and 0 <= m <= 59): raise ValueError()
            line = _build_cron_line(h, m)
            if _install_cron(line):
                print(f"  ✓ Cronjob installiert: {m} {h} * * *")
            else:
                print("  ⚠ Cronjob konnte nicht installiert werden")
        except ValueError:
            print("  ⚠ Ungültige Zeit")
    else:
        print("  ℹ Cronjob übersprungen (in Einstellungen → Cron konfigurierbar)")
    print()

    cfg.save()
    print("=" * 64)
    print("  ✓ Einrichtung abgeschlossen!")
    print("=" * 64); print()
    print("  Nächste Schritte:")
    print(f"    - GUI: python3 {Path(__file__).name}")
    print(f"    - Accounts/Playlists in GUI (Tab 'Nutzer') hinzufügen")
    print()

def _open_terminal_for_setup():
    script = os.path.abspath(__file__)
    cmds = [
        ["gnome-terminal", "--wait", "--", sys.executable, script, "--setup"],
        ["konsole", "--hold", "-e", sys.executable, script, "--setup"],
        ["xfce4-terminal", "-x", sys.executable, script, "--setup"],
        ["xterm", "-e", f"{sys.executable} {script} --setup"],
    ]
    for cmd in cmds:
        if which(cmd[0]):
            try: subprocess.Popen(cmd); return True
            except Exception: continue
    return False

# ---------- Task + DownloadManager ----------
class Task:
    def __init__(self, user, source, kind, name, url, account_label="", fmt="mp3"):
        self.id = str(uuid.uuid4())[:8]
        self.user = user; self.source = source; self.kind = kind
        self.name = name; self.url = url; self.account_label = account_label
        self.format = fmt; self.status = "queued"; self.log = []
        self.expected = None; self.actual = 0; self.error = None
        self.token = ""; self.cookies = ""
        self.output_dir = DOWNLOADS_DIR / user / source / kind / sanitize(name)
    def resolve(self, cfg):
        if self.source == "apple":
            self.token = cfg.account_value(self.user, "apple", self.account_label)
        elif self.source == "spotify":
            self.cookies = cfg.account_value(self.user, "spotify", self.account_label)

class DownloadManager:
    def __init__(self, cfg, on_update=None, on_log=None, on_done=None):
        self.cfg = cfg; self.tasks = []; self.current = None; self.proc = None
        self.lock = threading.Lock()
        self.on_update = on_update or (lambda: None)
        self.on_log = on_log or (lambda t, l: None)
        self.on_done = on_done or (lambda t: None)

    def add_task(self, t):
        t.resolve(self.cfg)
        with self.lock: self.tasks.append(t)
        self.on_update(); self._schedule()

    def _schedule(self):
        with self.lock:
            if self.current: return
            for t in self.tasks:
                if t.status == "queued": self._start(t); return

    def _start(self, t):
        self.current = t; t.status = "running"; t.log = []
        t.expected = None; t.actual = 0; t.error = None
        t.output_dir.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._worker, args=(t,), daemon=True).start()
        self.on_update()

    def _worker(self, t):
        try:
            if t.source == "apple":
                if not t.token:
                    self._log(t, "ℹ Kein Apple-Token — Fallback auf yt-dlp")
                    self._run_ytdlp(t)
                else: self._run_apple(t)
            elif t.source == "spotify": self._run_spotdl(t)
            elif t.source in ("youtube", "soundcloud"): self._run_ytdlp(t)
            else: raise ValueError(f"Unbekannte Quelle: {t.source}")

            if t.source != "apple" or t.token:
                titles, _ = list_tracks(t.source, t.url, t.cookies)
                if titles is not None: t.expected = len(titles)
            files = scan_audio(t.output_dir); t.actual = len(files)
            if t.status != "stopped":
                if t.expected is not None:
                    t.status = "done" if t.actual >= t.expected else "partial"
                else:
                    t.status = "done" if t.actual > 0 else "failed"
                    if t.status == "failed" and not t.error: t.error = "Keine Dateien geladen"
        except Exception as e:
            t.status = "failed"; t.error = str(e); self._log(t, f"✗ {e}")
        finally:
            self.current = None; self.proc = None
            self.on_update(); self.on_done(t); self._schedule()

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
            t.error = f"Tool nicht gefunden: {cmd[0]}"; self._log(t, f"✗ {t.error}"); return
        self.proc = proc
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line: self._log(t, line)
        proc.wait()

    def _run_ytdlp(self, t):
        out = t.output_dir
        cmd = ["yt-dlp", "-x", "--audio-format", t.format, "--audio-quality", "0",
               "-o", f"{out}/%(title)s.%(ext)s", t.url]
        self._run_proc(t, cmd)

    def _run_spotdl(self, t):
        out = t.output_dir
        cmd = ["spotdl", "download", t.url, "--output", str(out), "--format", t.format]
        ck_file = None
        if t.cookies:
            ck_file = TEMP_DIR / f"{t.id}_ck.txt"; ck_file.write_text(t.cookies, "utf-8")
            cmd += ["--cookie-file", str(ck_file)]
        try: self._run_proc(t, cmd)
        finally:
            if ck_file: ck_file.unlink(missing_ok=True)
            for f in TEMP_DIR.glob(f"{t.id}_*"): f.unlink(missing_ok=True)

    def _run_apple(self, t):
        out = t.output_dir
        gamdl_conf = Path.home() / ".gamdl" / "config.yml"
        backup = gamdl_conf.read_text("utf-8") if gamdl_conf.exists() else None
        gamdl_conf.parent.mkdir(parents=True, exist_ok=True)
        lines = ["auth:", "  mode: media-user-token", f"  media_user_token: '{t.token}'"]
        if t.cookies:
            ck = TEMP_DIR / f"{t.id}_ck.txt"; ck.write_text(t.cookies, "utf-8")
            lines.append(f"  cookies_path: '{ck.as_posix()}'")
        lines += ["download:", "  song_codec_priority:", f"    - {t.format}",
                  "output:", f"  directory: '{out.as_posix()}'", "  save_playlist: true"]
        gamdl_conf.write_text("\n".join(lines) + "\n", "utf-8")
        try:
            cmd = ["gamdl", t.url] if t.url else ["gamdl", "--use-library"]
            self._run_proc(t, cmd)
        finally:
            if backup is not None: gamdl_conf.write_text(backup, "utf-8")
            else: gamdl_conf.unlink(missing_ok=True)
            for f in TEMP_DIR.glob(f"{t.id}_*"): f.unlink(missing_ok=True)

    def wait_all(self):
        while True:
            with self.lock:
                if not self.current and not any(t.status == "queued" for t in self.tasks):
                    break
            time.sleep(0.2)

# ---------- Track Removal + Manual Files ----------
def handle_removed_tracks(cfg, user_name, key, removed_tracks, log=print):
    if not removed_tracks: return
    file_action = cfg.settings.get("on_track_removed_file", "keep_file")
    local_pl_action = cfg.settings.get("on_track_removed_from_local_playlist", True)

    music_root = cfg.settings.get("music_root", "")
    if not music_root: return
    music_user_dir = Path(music_root) / user_name
    if not music_user_dir.exists(): return

    # --- 1) Datei-Aktion ---
    index = {}
    for f in scan_audio(music_user_dir):
        artist, _, _, title = extract_meta(f)
        index[normalize(f"{artist} - {title}")] = f
    for tname in removed_tracks:
        hit = index.get(normalize(tname))
        if not hit:
            hit = next((f for f in scan_audio(music_user_dir)
                        if normalize(f.stem) == normalize(tname)), None)
        if not hit:
            log(f"  ⚠ Entfernt: '{tname}' (Datei nicht gefunden)"); continue
        if file_action == "keep_file":
            log(f"  ℹ Datei bleibt: {hit.name}")
        elif file_action == "move_removed":
            rd = music_user_dir / "_removed"; rd.mkdir(exist_ok=True)
            try: shutil.move(str(hit), str(rd / hit.name)); log(f"  → {hit.name} → _removed/")
            except Exception as e: log(f"  ✗ {e}")
        elif file_action == "delete":
            try: hit.unlink(); log(f"  🗑 {hit.name}")
            except Exception as e: log(f"  ✗ {e}")

    # --- 2) Lokale Playlist aktualisieren ---
    if local_pl_action:
        playlist_root = Path(cfg.settings.get("playlist_root", "") or music_root)
        play_user_dir = playlist_root / user_name
        if play_user_dir.exists():
            kind = key.split(":", 1)[0] if ":" in key else "Playlist"
            if kind == "Mediathek":
                candidates = [play_user_dir / "Mediathek.m3u8"]
            else:
                candidates = list(play_user_dir.glob("*.m3u8"))
            for m3u in candidates:
                if _strip_from_m3u8(m3u, removed_tracks):
                    log(f"  ✎ lokale Playlist aktualisiert: {m3u.name}")

def scan_manual_files(music_user_dir):
    if not music_user_dir.exists(): return []
    return [f for f in scan_audio(music_user_dir) if read_vaultune_tag(f) is None]

def handle_manual_files(cfg, user_name, music_user_dir, log=print, gui_callback=None):
    manual = scan_manual_files(music_user_dir)
    if not manual: return
    log(f"ℹ {len(manual)} manuelle Datei(en) in {music_user_dir}")
    for f in manual[:50]: log(f"  - {f.name}")
    if len(manual) > 50: log(f"  … und {len(manual) - 50} weitere")
    action = cfg.settings.get("manual_file_action", "keep")
    if action == "ask":
        action = gui_callback(manual) if gui_callback else "keep"
    if action == "keep":
        for f in manual: write_vaultune_tag(f, "manual")
        log(f"✓ {len(manual)} Datei(en) getaggt")
    elif action == "delete":
        for f in manual:
            try: f.unlink()
            except Exception: pass
        log(f"🗑 {len(manual)} Datei(en) gelöscht")
    elif action == "move_removed":
        rd = music_user_dir / "_removed"; rd.mkdir(exist_ok=True)
        for f in manual:
            try: shutil.move(str(f), str(rd / f.name))
            except Exception: pass
        log(f"→ {len(manual)} Datei(en) nach _removed/")
    elif action == "ignore":
        log(f"ℹ Manuelle Datei(en) ignoriert")

# ---------- Update-Check ----------
def check_user_updates(cfg, user_name, log=print, handle_removals=True):
    u = cfg.get_user(user_name)
    if not u: return
    hashes = u.setdefault("last_hashes", {})
    last_tracks = u.setdefault("last_tracks", {})
    changed = False
    def check_one(kind, name, url, source, cookies):
        nonlocal changed
        titles, err = list_tracks(source, url, cookies)
        if titles is None:
            log(f"ℹ {kind} '{name}': {err}"); return
        key = f"{kind}:{name}"
        h = str(hash(tuple(sorted(titles))))
        old_hash = hashes.get(key)
        old_tracks = last_tracks.get(key, [])
        if old_hash != h:
            log(f"🔄 {kind} '{name}' geändert ({len(titles)} Titel)")
            if old_tracks and handle_removals:
                removed = list(set(old_tracks) - set(titles))
                added = list(set(titles) - set(old_tracks))
                if removed:
                    log(f"  ➖ {len(removed)} entfernt")
                    handle_removed_tracks(cfg, user_name, key, removed, log)
                if added: log(f"  ➕ {len(added)} neu")
            hashes[key] = h
            last_tracks[key] = list(titles)
            changed = True
    for med in u.get("mediatheks", []):
        ck = cfg.account_value(user_name, "spotify", med["account"]) if med["source"] == "spotify" else ""
        check_one("Mediathek", f"{med['source']}-{med['account']}", med["url"], med["source"], ck)
    for pl in u.get("playlists", []):
        ck = cfg.account_value(user_name, "spotify", pl["account"]) if pl["source"] == "spotify" else ""
        check_one("Playlist", pl["name"], pl["url"], pl["source"], ck)
    if changed: cfg.save()
    return changed

# ---------- Export ----------
def detect_user_folder_mapping(root, users, auto_map=False):
    if not root or not Path(root).exists(): return {}, []
    existing = {p.name.lower(): p.name for p in Path(root).iterdir() if p.is_dir()}
    mapping, suggestions = {}, []
    for u in users:
        if u in existing.values(): continue
        if u.lower() in existing:
            mapping[u] = existing[u.lower()]
            suggestions.append((u, existing[u.lower()]))
    return (mapping if auto_map else {}), suggestions

def organize_and_export(cfg, user_names, music_root, playlist_root,
                        force=False, auto_map=False, log=print, manual_callback=None):
    if not playlist_root: playlist_root = music_root
    map_music, sug_m = detect_user_folder_mapping(music_root, user_names, auto_map)
    map_play, sug_p = detect_user_folder_mapping(playlist_root, user_names, auto_map)
    if sug_m or sug_p:
        log(f"Schema-Erkennung: {len(sug_m)} Musik-, {len(sug_p)} Playlist-Mappings")
    exported = 0
    for user in user_names:
        if not cfg.get_user(user): continue
        music_dir = Path(music_root) / map_music.get(user, user)
        play_dir = Path(playlist_root) / map_play.get(user, user)
        music_dir.mkdir(parents=True, exist_ok=True)
        play_dir.mkdir(parents=True, exist_ok=True)
        user_dl = DOWNLOADS_DIR / user
        if not user_dl.exists():
            handle_manual_files(cfg, user, music_dir, log, manual_callback)
            continue
        mediathek_files = []
        for source_dir in user_dl.iterdir():
            if not source_dir.is_dir(): continue
            for kind_dir in source_dir.iterdir():
                if not kind_dir.is_dir(): continue
                for job_dir in kind_dir.iterdir():
                    if not job_dir.is_dir(): continue
                    files = scan_audio(job_dir)
                    if not files: continue
                    new_paths = []
                    for f in files:
                        dest = picard_naming_path(f, music_dir, user)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        if dest.exists() and not force:
                            new_paths.append(dest); continue
                        try:
                            shutil.move(str(f), str(dest))
                            write_vaultune_tag(dest, "vaultune")
                            exported += 1; new_paths.append(dest)
                        except Exception as e: log(f"✗ {f}: {e}")
                    if kind_dir.name == "mediathek":
                        mediathek_files.extend(new_paths)
                    else:
                        pl_path = play_dir / f"{sanitize(job_dir.name)}.m3u8"
                        if pl_path.exists() and not force:
                            log(f"⚠ Playlist existiert: {pl_path}")
                        else:
                            write_m3u8(new_paths, pl_path, base=play_dir)
                            log(f"✓ Playlist: {pl_path}")
                    try:
                        for root, dirs, _ in os.walk(job_dir, topdown=False):
                            if not os.listdir(root): os.rmdir(root)
                    except Exception: pass
        if mediathek_files:
            med_path = play_dir / "Mediathek.m3u8"
            if med_path.exists() and not force:
                log(f"⚠ Mediathek existiert: {med_path}")
            else:
                write_m3u8(mediathek_files, med_path, base=play_dir)
                log(f"✓ Mediathek: {med_path}")
        handle_manual_files(cfg, user, music_dir, log, manual_callback)
    return exported

# ---------- Task Building ----------
def build_tasks_for_user(cfg, user_name, only=None):
    u = cfg.get_user(user_name)
    if not u: return []
    tasks = []
    fmt = cfg.settings.get("default_format", "mp3")
    for med in u.get("mediatheks", []):
        if only and only.lower() not in ("mediathek", med["source"].lower()): continue
        tasks.append(Task(user_name, med["source"], "mediathek",
                          f"Mediathek-{med['source']}", med["url"],
                          account_label=med["account"],
                          fmt="aac" if med["source"] == "apple" else fmt))
    for pl in u.get("playlists", []):
        if only and only.lower() != pl["name"].lower() and only.lower() != "playlist": continue
        tasks.append(Task(user_name, pl["source"], "playlist", pl["name"], pl["url"],
                          account_label=pl["account"],
                          fmt="aac" if pl["source"] == "apple" else fmt))
    return tasks

# ---------- Jellyfin Sync ----------
def jellyfin_sync_user(cfg, vaultune_user, log=print, scan_first=True, timeout=None):
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        log("✗ Jellyfin nicht konfiguriert."); return
    jf_name = cfg.settings.get("jellyfin_user_map", {}).get(vaultune_user)
    if not jf_name:
        log(f"✗ Kein Jellyfin-Benutzer für '{vaultune_user}'."); return
    try:
        client = JellyfinClient(url, key)
        if scan_first:
            JellyfinScanService(client, log).scan_and_wait(
                timeout=timeout or int(cfg.settings.get("scan_timeout", 300)))
        jf_user = client.find_user(jf_name)
        if not jf_user:
            log(f"✗ Jellyfin-Benutzer '{jf_name}' nicht gefunden."); return
        user_id = jf_user["Id"]
        play_dir = Path(cfg.settings.get("playlist_root", "")) / vaultune_user
        if not play_dir.exists():
            log(f"ℹ Kein Playlist-Ordner für '{vaultune_user}'."); return

        u = cfg.get_user(vaultune_user)
        if u is None:
            log(f"✗ Vaultune-Nutzer '{vaultune_user}' nicht gefunden."); return

        sync_state = u.get("jellyfin_sync_state") or {}
        new_state = {}
        keep_removed = cfg.settings.get("on_track_removed_from_jellyfin_playlist", True)
        mode = "smart" if keep_removed else "append_only"

        for m3u in sorted(play_dir.glob("*.m3u8")):
            pl_name = m3u.stem
            prev = sync_state.get(pl_name, [])
            log(f"→ '{pl_name}' (mode={mode})…")
            import_m3u_to_jellyfin(client, user_id, m3u, pl_name,
                                   is_public=False, log=log, mode=mode,
                                   sync_state_prev=prev,
                                   sync_state_out=new_state)

        u["jellyfin_sync_state"] = new_state
        cfg.save()
    except Exception as e:
        log(f"✗ Jellyfin-Fehler: {e}")

def preview_jellyfin_link(cfg, vaultune_user, log=print):
    """Zeigt was beim Sync passieren würde, ohne zu ändern."""
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        log("✗ Jellyfin nicht konfiguriert."); return
    jf_name = cfg.settings.get("jellyfin_user_map", {}).get(vaultune_user)
    if not jf_name:
        log(f"✗ Kein Jellyfin-Benutzer für '{vaultune_user}'."); return
    play_dir = Path(cfg.settings.get("playlist_root", "")) / vaultune_user
    if not play_dir.exists():
        log(f"ℹ Kein Playlist-Ordner für '{vaultune_user}'."); return
    m3us = sorted(play_dir.glob("*.m3u8"))
    if not m3us:
        log(f"ℹ Keine Playlists für '{vaultune_user}'."); return

    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user:
            log(f"✗ Jellyfin-Benutzer '{jf_name}' nicht gefunden."); return
        user_id = jf_user["Id"]
        u = cfg.get_user(vaultune_user) or {}
        sync_state = u.get("jellyfin_sync_state") or {}
        keep_removed = cfg.settings.get("on_track_removed_from_jellyfin_playlist", True)
        mode = "smart" if keep_removed else "append_only"

        lib = client.library_audio_paths(user_id)
        if not lib:
            log("ℹ Jellyfin-Library leer — bitte zuerst einen Scan ausführen")
        index = _build_index(lib)

        log(f"Vorschau — Jellyfin-Benutzer: '{jf_name}', Modus: {mode}")
        log(f"  Vaultune-User: {vaultune_user}, {len(m3us)} Playlist(s)"); log("")

        for m3u in m3us:
            pl_name = m3u.stem
            tracks = _read_m3u(m3u)
            ids = []
            for line in tracks:
                hit = _find_match(line, index)
                if hit: ids.append(hit)
            matched = len(ids); missing = len(tracks) - matched

            existing = client.find_playlist(user_id, pl_name)
            if not existing:
                log(f"  '{pl_name}': NEU ({matched} gematcht, {missing} fehlend)")
                continue

            current_items = client.get_playlist_items(existing["Id"], user_id)
            current_ids = [it["Id"] for it in current_items]
            prev = sync_state.get(pl_name, [])
            final_ids, added, removed, manual = _merge_ids(
                current_ids, ids, prev, mode
            )
            if final_ids == current_ids:
                log(f"  '{pl_name}': unverändert ({len(current_ids)} Tracks, "
                    f"{manual} manuell)")
            else:
                extra = f", {manual} manuell erhalten" if manual else ""
                log(f"  '{pl_name}': +{added} / -{removed} "
                    f"({len(current_ids)} → {len(final_ids)}{extra})")

        vaultune_names = {m.stem.lower() for m in m3us}
        orphans = [pl["Name"] for pl in client.list_playlists(user_id)
                   if pl["Name"].lower() not in vaultune_names]
        if orphans:
            log("")
            log(f"ℹ {len(orphans)} Jellyfin-Playlist(s) ohne Vaultune-Quelle "
                f"(werden NICHT angefasst):")
            for n in orphans[:10]: log(f"    - {n}")
    except Exception as e:
        log(f"✗ {e}")

def discover_spotify_playlists(cfg, user_name):
    """Sucht öffentliche Spotify-Playlists. Returns (added, total, message)."""
    u = cfg.get_user(user_name)
    if not u: return 0, 0, "Nutzer nicht gefunden."
    uname = u.get("spotify_username", "")
    if not uname:
        return 0, 0, "Kein Spotify-Username gesetzt (Tab 'Profil')."
    found, err = fetch_spotify_playlists(uname)
    if found is None:
        return 0, 0, (f"Profil '{uname}' nicht erreichbar: {err}\n"
                      "Nur öffentliche Playlists können erkannt werden.")
    if not found:
        return 0, 0, (f"Keine öffentlichen Playlists für '{uname}'.\n"
                      "Private Playlists bitte manuell hinzufügen.")
    accs = u["accounts"].get("spotify", [])
    label = accs[0]["label"] if accs else "default"
    added = 0
    for url in found:
        if not any(p["url"] == url for p in u["playlists"]):
            pname = url.rstrip("/").split("/")[-1][:30]
            cfg.add_playlist(user_name, f"Auto-{pname}", "spotify", label, url)
            added += 1
    return added, len(found), f"{added} neue(s) aus {len(found)} Playlist(s) hinzugefügt."

# ---------- Update Flow ----------
def update_user(cfg, user_name, log=print,
                override_scan=None, override_jellyfin=None,
                override_only=None, override_per_download=None):
    u = cfg.get_user(user_name)
    if not u:
        log(f"✗ Nutzer '{user_name}' nicht gefunden."); return False
    tasks = build_tasks_for_user(cfg, user_name, only=override_only or None)
    if not tasks:
        log(f"ℹ Keine Tasks für '{user_name}'"); return False
    scan_per_download = (override_per_download if override_per_download is not None
                         else cfg.settings.get("scan_per_download", False))
    do_scan = override_scan if override_scan is not None else cfg.settings.get("scan_after_download", True)
    do_jf = override_jellyfin if override_jellyfin is not None else cfg.settings.get("jellyfin_after_scan", True)
    jf_url = cfg.settings.get("jellyfin_url", "")
    jf_key = cfg.settings.get("jellyfin_api_key", "")
    can_scan = bool(jf_url and jf_key)

    if scan_per_download and (do_scan or do_jf):
        log(f"▶ {len(tasks)} Task(s) (scan-per-download)")
        for t in tasks:
            mgr = DownloadManager(cfg,
                on_log=lambda tt, l: log(f"[{tt.user}/{tt.name}] {l}"),
                on_done=lambda tt: log(f"✓ {tt.name}: {tt.status} ({tt.actual}/{tt.expected})"))
            mgr.add_task(t); mgr.wait_all()
            if t.actual > 0 and can_scan:
                if do_scan:
                    try:
                        c = JellyfinClient(jf_url, jf_key)
                        JellyfinScanService(c, log).scan_and_wait(
                            timeout=int(cfg.settings.get("scan_timeout", 300)))
                    except Exception as e: log(f"✗ Scan: {e}")
                if do_jf:
                    jellyfin_sync_user(cfg, user_name, log=log, scan_first=False)
    else:
        log(f"▶ {len(tasks)} Task(s) (Batch)")
        mgr = DownloadManager(cfg,
            on_log=lambda t, l: log(f"[{t.user}/{t.name}] {l}"),
            on_done=lambda t: log(f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})"))
        for t in tasks: mgr.add_task(t)
        mgr.wait_all()
        any_files = any(t.actual > 0 for t in tasks)
        log(f"✓ Downloads: {sum(1 for t in tasks if t.actual > 0)}/{len(tasks)}")
        if any_files and can_scan and do_scan:
            try:
                c = JellyfinClient(jf_url, jf_key)
                JellyfinScanService(c, log).scan_and_wait(
                    timeout=int(cfg.settings.get("scan_timeout", 300)))
            except Exception as e: log(f"✗ Scan: {e}")
        if do_jf:
            jellyfin_sync_user(cfg, user_name, log=log, scan_first=False)
    log(f"✓ Update abgeschlossen für '{user_name}'")
    return True

# ---------- GUI ----------
def run_gui():
    if not _has_tkinter():
        if which("apt-get"):
            print("ℹ Tkinter fehlt — installiere python3-tk…")
            _apt_install("python3-tk")
        if not _has_tkinter():
            print("✗ Tkinter nicht verfügbar. Bitte: sudo apt-get install python3-tk")
            return 1
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog
    except Exception as e:
        print(f"✗ Tkinter-Import: {e}"); return 1

    cfg = Config()
    mgr = DownloadManager(cfg)
    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION}"); root.geometry("1240x820"); root.configure(bg=BG_MAIN)

    s = ttk.Style()
    try: s.theme_use("clam")
    except tk.TclError: pass
    s.configure(".", font=("Segoe UI", 9), background=BG_MAIN)
    s.configure("TFrame", background=BG_MAIN); s.configure("TLabel", background=BG_MAIN)
    s.configure("TButton", padding=(10, 6))
    s.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), background=ACCENT, foreground="white")
    s.map("Accent.TButton", background=[("active", "#0F766E")])
    s.configure("H1.TLabel", font=("Segoe UI", 18, "bold"))
    s.configure("Muted.TLabel", foreground=TEXT_MUTED)
    s.configure("Treeview", rowheight=28)
    s.configure("TLabelframe", background=BG_MAIN)
    s.configure("TLabelframe.Label", font=("Segoe UI", 9, "bold"), foreground=TEXT_DARK)

    side = tk.Frame(root, bg=BG_SIDE, width=210); side.pack(side="left", fill="y"); side.pack_propagate(False)
    tk.Label(side, text="🎵", bg=BG_SIDE, fg="#2DD4BF", font=("Segoe UI Emoji", 22)).pack(pady=(20, 4))
    tk.Label(side, text=APP_NAME, bg=BG_SIDE, fg="#FFFFFF", font=("Segoe UI", 14, "bold")).pack()
    tk.Label(side, text=f"v{VERSION}", bg=BG_SIDE, fg="#64748B", font=("Segoe UI", 8)).pack(pady=(2, 20))

    content = tk.Frame(root, bg=BG_MAIN); content.pack(side="left", fill="both", expand=True)
    views = {}; current_view = {"name": None}

    def show_view(name):
        if current_view["name"] == name: return
        for v in views.values(): v.pack_forget()
        v = views[name]; v.pack(fill="both", expand=True)
        current_view["name"] = name

    def nav_btn(key, icon, label):
        f = tk.Frame(side, bg=BG_SIDE, cursor="hand2"); f.pack(fill="x", padx=10, pady=1)
        il = tk.Label(f, text=icon, bg=BG_SIDE, fg="#94A3B8", font=("Segoe UI Emoji", 11))
        il.pack(side="left", padx=(8, 8), pady=8)
        tl = tk.Label(f, text=label, bg=BG_SIDE, fg="#CBD5E1", font=("Segoe UI", 9), anchor="w")
        tl.pack(side="left", fill="x", expand=True, pady=8)
        def on_click(e): show_view(key)
        def on_hover(e): [x.configure(bg="#1E293B") for x in (f, il, tl)]
        def on_leave(e):
            if current_view["name"] != key: [x.configure(bg=BG_SIDE) for x in (f, il, tl)]
        for w in (f, il, tl):
            w.bind("<Button-1>", on_click); w.bind("<Enter>", on_hover); w.bind("<Leave>", on_leave)

    for k, i, l in [("download", "⬇️", "Sync"), ("jobs", "📋", "Jobs"),
                    ("users", "👤", "Nutzer"), ("export", "📦", "Export"),
                    ("jellyfin", "🎬", "Jellyfin"), ("settings", "⚙", "Einstellungen")]:
        nav_btn(k, i, l)

    # ---------- Download Tab ----------
    f_dl = ttk.Frame(content, padding=24); views["download"] = f_dl
    ttk.Label(f_dl, text="Sync", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_dl, text="Nutzer wählen und Synchronisation starten.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    dl_user_var = tk.StringVar()
    ttk.Label(f_dl, text="Nutzer:", style="Bold.TLabel").pack(anchor="w")
    dl_user_cb = ttk.Combobox(f_dl, textvariable=dl_user_var, state="readonly")
    dl_user_cb.pack(fill="x", pady=(2, 12))
    hint_frame = ttk.Frame(f_dl); hint_frame.pack(fill="x", pady=(0, 12))
    ttk.Label(hint_frame, text="ℹ Aktionen werden aus den Einstellungen gelesen.",
              style="Muted.TLabel").pack(side="left")
    ttk.Button(hint_frame, text="⚙ Einstellungen",
               command=lambda: show_view("settings")).pack(side="right")
    btn_row = ttk.Frame(f_dl); btn_row.pack(fill="x", pady=(0, 12))
    btn_run = ttk.Button(btn_row, text="▶ Sync starten", style="Accent.TButton")
    btn_run.pack(side="left")
    ttk.Button(btn_row, text="🎵 Picard öffnen",
               command=lambda: _open_picard()).pack(side="left", padx=(6, 0))
    status_lbl = ttk.Label(btn_row, text="Bereit", style="Muted.TLabel")
    status_lbl.pack(side="left", padx=(14, 0))
    dl_log = tk.Text(f_dl, height=14, font=("Consolas", 9),
                     bg="#0F172A", fg="#E2E8F0", state="disabled")
    dl_log.pack(fill="both", expand=True)

    def dl_log_append(msg): root.after(0, lambda: _append_log(dl_log, msg))
    def _append_log(w, msg):
        w.configure(state="normal"); w.insert("end", msg + "\n"); w.see("end"); w.configure(state="disabled")

    def refresh_dl_users():
        names = list(cfg.users.keys()); dl_user_cb["values"] = names
        if names and dl_user_var.get() not in names: dl_user_var.set(names[0])

    def _open_picard():
        name = dl_user_var.get()
        if not name: messagebox.showinfo("Info", "Nutzer wählen."); return
        target = DOWNLOADS_DIR / name
        if not target.exists(): messagebox.showinfo("Info", "Keine Downloads."); return
        ok, msg = open_in_picard(target); dl_log_append(msg)

    def start_sync():
        name = dl_user_var.get()
        if not name:
            messagebox.showerror("Fehler", "Bitte einen Nutzer auswählen."); return
        med = cfg.settings.get("opt_mediathek", True)
        pl = cfg.settings.get("opt_playlists", True)
        do_scan = cfg.settings.get("scan_after_download", True)
        do_chk = cfg.settings.get("opt_check", False)
        do_jf = cfg.settings.get("jellyfin_after_scan", True)
        per_dl = cfg.settings.get("scan_per_download", False)
        btn_run.configure(state="disabled", text="⏳ Läuft…")
        status_lbl.config(text="Läuft…")
        def worker():
            try:
                tasks = [t for t in build_tasks_for_user(cfg, name)
                         if (t.kind == "mediathek" and med) or (t.kind == "playlist" and pl)]
                any_files = False
                if tasks:
                    if per_dl and (do_scan or do_jf):
                        dl_log_append(f"▶ {len(tasks)} Task(s) (scan-per-download)")
                        for t in tasks:
                            m2 = DownloadManager(cfg,
                                on_log=lambda tt, l: dl_log_append(f"[{tt.user}/{tt.name}] {l}"),
                                on_done=lambda tt: dl_log_append(f"✓ {tt.name}: {tt.status} ({tt.actual}/{tt.expected})"))
                            m2.add_task(t); m2.wait_all()
                            if t.actual > 0:
                                any_files = True
                                if do_scan and cfg.settings.get("jellyfin_url"):
                                    try:
                                        c = JellyfinClient(cfg.settings["jellyfin_url"],
                                                           cfg.settings["jellyfin_api_key"])
                                        JellyfinScanService(c, dl_log_append).scan_and_wait(
                                            timeout=int(cfg.settings.get("scan_timeout", 300)))
                                    except Exception as e: dl_log_append(f"✗ Scan: {e}")
                                if do_jf:
                                    jellyfin_sync_user(cfg, name, log=dl_log_append, scan_first=False)
                    else:
                        dl_log_append(f"▶ {len(tasks)} Task(s) (Batch)")
                        for t in tasks: mgr.add_task(t)
                        mgr.wait_all()
                        any_files = any(t.actual > 0 for t in tasks)
                        dl_log_append(f"✓ Downloads: {sum(1 for t in tasks if t.actual > 0)}/{len(tasks)}")
                if any_files and do_scan and not per_dl:
                    if cfg.settings.get("jellyfin_url") and cfg.settings.get("jellyfin_api_key"):
                        try:
                            c = JellyfinClient(cfg.settings["jellyfin_url"],
                                               cfg.settings["jellyfin_api_key"])
                            JellyfinScanService(c, dl_log_append).scan_and_wait(
                                timeout=int(cfg.settings.get("scan_timeout", 300)))
                        except Exception as e: dl_log_append(f"✗ Scan: {e}")
                    else:
                        dl_log_append("ℹ Jellyfin nicht konfiguriert — kein Scan")
                if do_chk:
                    dl_log_append(f"🔄 Prüfe Updates für {name}…")
                    check_user_updates(cfg, name, dl_log_append)
                if do_jf and not per_dl:
                    dl_log_append(f"🎬 Jellyfin-Sync für {name}…")
                    jellyfin_sync_user(cfg, name, log=dl_log_append, scan_first=False)
                dl_log_append("✓ Fertig")
            except Exception as e:
                dl_log_append(f"✗ Fehler: {e}")
            finally:
                root.after(0, lambda: (btn_run.configure(state="normal", text="▶ Sync starten"),
                                       status_lbl.config(text="Bereit")))
        threading.Thread(target=worker, daemon=True).start()

    btn_run.configure(command=start_sync)

    # ---------- Jobs Tab ----------
    f_jobs = ttk.Frame(content, padding=24); views["jobs"] = f_jobs
    ttk.Label(f_jobs, text="Jobs", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_jobs, text="Aktive und abgeschlossene Downloads",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    cols = ("user", "source", "kind", "name", "status", "progress")
    job_tree = ttk.Treeview(f_jobs, columns=cols, show="headings", selectmode="browse")
    for c, h, w in [("user", "Nutzer", 90), ("source", "Quelle", 80), ("kind", "Art", 90),
                    ("name", "Name", 180), ("status", "Status", 90), ("progress", "Fortschritt", 110)]:
        job_tree.heading(c, text=h); job_tree.column(c, width=w, anchor="w")
    job_tree.pack(fill="both", expand=True)
    job_log = tk.Text(f_jobs, height=8, font=("Consolas", 9),
                      bg="#0F172A", fg="#E2E8F0", state="disabled")
    job_log.pack(fill="both", expand=False, pady=(10, 0))

    def refresh_jobs():
        job_tree.delete(*job_tree.get_children())
        for t in mgr.tasks:
            prog = f"{t.actual}/{t.expected}" if t.expected is not None else f"{t.actual}/?"
            job_tree.insert("", "end", iid=t.id, values=(t.user, t.source, t.kind, t.name, t.status, prog))

    # ---------- Users Tab ----------
    f_users = ttk.Frame(content, padding=24); views["users"] = f_users
    ttk.Label(f_users, text="Nutzer", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_users, text="Mehrere Accounts, Mediatheken und Playlists pro Nutzer.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    body = ttk.Frame(f_users); body.pack(fill="both", expand=True)
    left = ttk.Frame(body); left.pack(side="left", fill="y", padx=(0, 16))
    users_tree = ttk.Treeview(left, columns=("name",), show="headings", height=20, selectmode="browse")
    users_tree.heading("name", text="Nutzer"); users_tree.column("name", width=200)
    users_tree.pack(fill="y", expand=True)

    # Inline-Add (kein Dialog)
    ttk.Label(left, text="Neuer Nutzer:", style="Muted.TLabel").pack(anchor="w", pady=(10, 2))
    new_user_var = tk.StringVar()
    add_row = ttk.Frame(left); add_row.pack(fill="x", pady=(0, 6))
    ttk.Entry(add_row, textvariable=new_user_var).pack(side="left", fill="x", expand=True)
    def add_user_inline():
        name = new_user_var.get().strip()
        if not name:
            messagebox.showinfo("Info", "Name eingeben."); return
        if name in cfg.users:
            messagebox.showinfo("Info", f"'{name}' existiert bereits."); return
        cfg.add_user(name); new_user_var.set("")
        refresh_users(select=name); refresh_dl_users()
    ttk.Button(add_row, text="➕", width=3, command=add_user_inline).pack(side="left", padx=(4, 0))
    ttk.Button(left, text="🗑 Ausgewählten entfernen",
               command=lambda: remove_user()).pack(fill="x", pady=(4, 0))

    right = ttk.Frame(body); right.pack(side="left", fill="both", expand=True)
    nb = ttk.Notebook(right); nb.pack(fill="both", expand=True)

    tab_acc = ttk.Frame(nb, padding=10); nb.add(tab_acc, text="Konten")
    ttk.Label(tab_acc, text="Apple Music Accounts", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 6))
    apple_tree = ttk.Treeview(tab_acc, columns=("label", "mask"), show="headings", height=5)
    apple_tree.heading("label", text="Label"); apple_tree.column("label", width=120)
    apple_tree.heading("mask", text="Token"); apple_tree.column("mask", width=300)
    apple_tree.pack(fill="x")
    br = ttk.Frame(tab_acc); br.pack(fill="x", pady=(6, 14))
    ttk.Button(br, text="➕", width=4, command=lambda: add_account("apple")).pack(side="left")
    ttk.Button(br, text="✎", width=4, command=lambda: edit_account("apple")).pack(side="left", padx=4)
    ttk.Button(br, text="🗑", width=4, command=lambda: remove_account("apple")).pack(side="left")
    ttk.Label(tab_acc, text="Spotify Accounts", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 6))
    spot_tree = ttk.Treeview(tab_acc, columns=("label", "mask"), show="headings", height=5)
    spot_tree.heading("label", text="Label"); spot_tree.column("label", width=120)
    spot_tree.heading("mask", text="Cookies"); spot_tree.column("mask", width=300)
    spot_tree.pack(fill="x")
    br2 = ttk.Frame(tab_acc); br2.pack(fill="x", pady=(6, 0))
    ttk.Button(br2, text="➕", width=4, command=lambda: add_account("spotify")).pack(side="left")
    ttk.Button(br2, text="✎", width=4, command=lambda: edit_account("spotify")).pack(side="left", padx=4)
    ttk.Button(br2, text="🗑", width=4, command=lambda: remove_account("spotify")).pack(side="left")

    tab_med = ttk.Frame(nb, padding=10); nb.add(tab_med, text="Mediatheken")
    med_tree = ttk.Treeview(tab_med, columns=("source", "account", "url"), show="headings", height=10)
    for c, h, w in [("source", "Quelle", 80), ("account", "Account", 90), ("url", "URL", 380)]:
        med_tree.heading(c, text=h); med_tree.column(c, width=w, anchor="w")
    med_tree.pack(fill="both", expand=True)
    mr = ttk.Frame(tab_med); mr.pack(fill="x", pady=(6, 0))
    ttk.Button(mr, text="➕ Mediathek hinzufügen", command=lambda: add_mediathek()).pack(side="left")
    ttk.Button(mr, text="🗑 Entfernen", command=lambda: remove_mediathek()).pack(side="left", padx=6)

    tab_pl = ttk.Frame(nb, padding=10); nb.add(tab_pl, text="Playlists")
    pl_tree = ttk.Treeview(tab_pl, columns=("name", "source", "account", "url"), show="headings", height=10)
    for c, h, w in [("name", "Name", 130), ("source", "Quelle", 70),
                    ("account", "Account", 80), ("url", "URL", 300)]:
        pl_tree.heading(c, text=h); pl_tree.column(c, width=w, anchor="w")
    pl_tree.pack(fill="both", expand=True)
    pr = ttk.Frame(tab_pl); pr.pack(fill="x", pady=(6, 0))
    ttk.Button(pr, text="➕ Playlist hinzufügen", command=lambda: add_playlist()).pack(side="left")
    ttk.Button(pr, text="🗑 Entfernen", command=lambda: remove_playlist()).pack(side="left", padx=6)
    ttk.Button(pr, text="🌐 Von Profil laden", command=lambda: discover_playlists()).pack(side="left")

    tab_prof = ttk.Frame(nb, padding=10); nb.add(tab_prof, text="Profil")
    ttk.Label(tab_prof, text="Öffentliche Playlists automatisch finden",
              font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 10))
    row = ttk.Frame(tab_prof); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Spotify Username:", width=18).pack(side="left")
    spot_user_var = tk.StringVar()
    ttk.Entry(row, textvariable=spot_user_var, width=30).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="Speichern",
               command=lambda: save_username("spotify_username", spot_user_var.get())).pack(side="left", padx=(6, 0))
    picard_var = tk.BooleanVar()
    ttk.Checkbutton(tab_prof, text="Nach Sync automatisch in Picard öffnen",
                    variable=picard_var,
                    command=lambda: save_picard(picard_var.get())).pack(anchor="w", pady=(10, 0))

    def _sel_user():
        sel = users_tree.selection(); return sel[0] if sel else None

    def _refresh_user_tabs(name):
        if not name: return
        u = cfg.get_user(name)
        if not u: return
        apple_tree.delete(*apple_tree.get_children())
        for acc in u["accounts"].get("apple", []):
            tk_ = acc.get("token", "")
            apple_tree.insert("", "end", iid=acc["label"], values=(acc["label"], (tk_[:12] + "…") if tk_ else ""))
        spot_tree.delete(*spot_tree.get_children())
        for acc in u["accounts"].get("spotify", []):
            ck_ = acc.get("cookies", "")
            spot_tree.insert("", "end", iid=acc["label"], values=(acc["label"], (ck_[:12] + "…") if ck_ else ""))
        med_tree.delete(*med_tree.get_children())
        for i, m in enumerate(u.get("mediatheks", [])):
            med_tree.insert("", "end", iid=str(i), values=(m["source"], m["account"], m["url"]))
        pl_tree.delete(*pl_tree.get_children())
        for i, p in enumerate(u.get("playlists", [])):
            pl_tree.insert("", "end", iid=str(i), values=(p["name"], p["source"], p["account"], p["url"]))
        spot_user_var.set(u.get("spotify_username", ""))
        picard_var.set(u.get("picard_after_sync", False))

    def refresh_users(select=None):
        users_tree.delete(*users_tree.get_children())
        for name in cfg.users: users_tree.insert("", "end", iid=name, values=(name,))
        if select and users_tree.exists(select): users_tree.selection_set(select); _refresh_user_tabs(select)
        elif list(cfg.users.keys()):
            first = list(cfg.users.keys())[0]; users_tree.selection_set(first); _refresh_user_tabs(first)

    def on_user_select(e=None):
        sel = _sel_user()
        if sel: _refresh_user_tabs(sel)

    def remove_user():
        sel = _sel_user()
        if not sel: return
        if not messagebox.askyesno("Löschen", f"Nutzer '{sel}' löschen?"): return
        cfg.remove_user(sel); refresh_users(); refresh_dl_users()

    def add_account(source):
        name = _sel_user()
        if not name: messagebox.showinfo("Info", "Nutzer auswählen."); return
        label = simpledialog.askstring("Account", "Label (z.B. main, family):")
        if not label: return
        value = simpledialog.askstring("Account",
                                       "Token:" if source == "apple" else "Cookies (Netscape):",
                                       show="*" if source == "apple" else None)
        if not value: return
        cfg.add_account(name, source, label, value); _refresh_user_tabs(name)

    def edit_account(source):
        name = _sel_user()
        if not name: return
        tree = apple_tree if source == "apple" else spot_tree
        sel = tree.selection()
        if not sel: messagebox.showinfo("Info", "Account auswählen."); return
        label = sel[0]
        value = simpledialog.askstring("Account", "Neuer Wert:",
                                       show="*" if source == "apple" else None)
        if not value: return
        cfg.add_account(name, source, label, value); _refresh_user_tabs(name)

    def remove_account(source):
        name = _sel_user()
        if not name: return
        tree = apple_tree if source == "apple" else spot_tree
        sel = tree.selection()
        if not sel: return
        label = sel[0]
        if not messagebox.askyesno("Löschen", f"Account '{label}' löschen?"): return
        u = cfg.get_user(name)
        u["accounts"][source] = [a for a in u["accounts"][source] if a["label"] != label]
        cfg.save(); _refresh_user_tabs(name)

    def add_mediathek():
        name = _sel_user()
        if not name: return
        source = simpledialog.askstring("Mediathek", "Quelle (apple/spotify/youtube/soundcloud):")
        if source not in ("apple", "spotify", "youtube", "soundcloud"): return
        u = cfg.get_user(name)
        accs = u["accounts"].get(source, [])
        label = accs[0]["label"] if accs else "default"
        if len(accs) > 1:
            label = simpledialog.askstring("Mediathek", f"Account ({[a['label'] for a in accs]}):") or label
        url = simpledialog.askstring("Mediathek", "URL:")
        if not url: return
        cfg.add_mediathek(name, source, label, url); _refresh_user_tabs(name)

    def remove_mediathek():
        name = _sel_user()
        if not name: return
        sel = med_tree.selection()
        if not sel: return
        u = cfg.get_user(name); idx = int(sel[0])
        if 0 <= idx < len(u["mediatheks"]):
            del u["mediatheks"][idx]; cfg.save(); _refresh_user_tabs(name)

    def add_playlist():
        name = _sel_user()
        if not name: return
        pname = simpledialog.askstring("Playlist", "Name:")
        if not pname: return
        url = simpledialog.askstring("Playlist", "URL:")
        if not url: return
        source = detect_source(url)
        if not source: messagebox.showerror("Fehler", "Quelle nicht erkannt."); return
        u = cfg.get_user(name)
        accs = u["accounts"].get(source, [])
        label = accs[0]["label"] if accs else "default"
        if len(accs) > 1:
            label = simpledialog.askstring("Playlist", f"Account ({[a['label'] for a in accs]}):") or label
        cfg.add_playlist(name, pname, source, label, url); _refresh_user_tabs(name)

    def remove_playlist():
        name = _sel_user()
        if not name: return
        sel = pl_tree.selection()
        if not sel: return
        u = cfg.get_user(name); idx = int(sel[0])
        if 0 <= idx < len(u["playlists"]):
            del u["playlists"][idx]; cfg.save(); _refresh_user_tabs(name)

    def discover_playlists():
        name = _sel_user()
        if not name: return
        def worker():
            added, total, msg = discover_spotify_playlists(cfg, name)
            root.after(0, lambda: messagebox.showinfo("Discovery", msg))
            root.after(0, lambda: _refresh_user_tabs(name))
        threading.Thread(target=worker, daemon=True).start()

    def save_username(field, value):
        name = _sel_user()
        if not name: return
        u = cfg.get_user(name); u[field] = value.strip(); cfg.save()
        messagebox.showinfo("Gespeichert", f"{field} = {value}")

    def save_picard(val):
        name = _sel_user()
        if not name: return
        u = cfg.get_user(name); u["picard_after_sync"] = val; cfg.save()

    users_tree.bind("<<TreeviewSelect>>", on_user_select)
    refresh_users()

    # ---------- Jellyfin Tab ----------
    f_jf = ttk.Frame(content, padding=24); views["jellyfin"] = f_jf
    ttk.Label(f_jf, text="Jellyfin", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_jf, text="Server konfigurieren und Playlists synchronisieren.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    jf_url_var = tk.StringVar(value=cfg.settings.get("jellyfin_url", ""))
    jf_key_var = tk.StringVar(value=cfg.settings.get("jellyfin_api_key", ""))
    row = ttk.Frame(f_jf); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Server-URL:", width=16).pack(side="left")
    ttk.Entry(row, textvariable=jf_url_var).pack(side="left", fill="x", expand=True)
    row = ttk.Frame(f_jf); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="API-Key:", width=16).pack(side="left")
    ttk.Entry(row, textvariable=jf_key_var, show="*").pack(side="left", fill="x", expand=True)
    def save_jellyfin():
        cfg.settings["jellyfin_url"] = jf_url_var.get().strip()
        cfg.settings["jellyfin_api_key"] = jf_key_var.get().strip()
        cfg.save(); messagebox.showinfo("Gespeichert", "Jellyfin-Konfiguration gespeichert.")
    ttk.Button(f_jf, text="💾 Server speichern", command=save_jellyfin).pack(anchor="w", pady=(6, 12))
    jf_user_var = tk.StringVar()
    row = ttk.Frame(f_jf); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Jellyfin-Benutzer:", width=16).pack(side="left")
    jf_user_cb = ttk.Combobox(row, textvariable=jf_user_var, state="readonly")
    jf_user_cb.pack(side="left", fill="x", expand=True)
    def load_jf_users():
        url = jf_url_var.get().strip(); key = jf_key_var.get().strip()
        if not url or not key: messagebox.showinfo("Info", "Server + Key speichern."); return
        try:
            client = JellyfinClient(url, key)
            users = client.list_users()
            names = [u["Name"] for u in users]
            jf_user_cb["values"] = names
            if names and jf_user_var.get() not in names: jf_user_var.set(names[0])
            messagebox.showinfo("OK", f"{len(names)} Benutzer geladen.")
        except Exception as e: messagebox.showerror("Fehler", str(e))
    ttk.Button(row, text="🔄 Laden", command=load_jf_users).pack(side="left", padx=(6, 0))
    ttk.Label(f_jf, text="Vaultune → Jellyfin Mapping", style="Bold.TLabel").pack(anchor="w", pady=(10, 4))
    jf_map_tree = ttk.Treeview(f_jf, columns=("vaultune", "jellyfin"), show="headings", height=5)
    jf_map_tree.heading("vaultune", text="Vaultune"); jf_map_tree.column("vaultune", width=150)
    jf_map_tree.heading("jellyfin", text="Jellyfin"); jf_map_tree.column("jellyfin", width=150)
    jf_map_tree.pack(fill="x")
    def refresh_jf_map():
        jf_map_tree.delete(*jf_map_tree.get_children())
        for vu, ju in cfg.settings.get("jellyfin_user_map", {}).items():
            jf_map_tree.insert("", "end", values=(vu, ju))
    def add_jf_mapping():
        vu = simpledialog.askstring("Mapping", "Vaultune-Benutzer:")
        if not vu: return
        ju = simpledialog.askstring("Mapping", "Jellyfin-Benutzer:")
        if not ju: return
        cfg.settings.setdefault("jellyfin_user_map", {})[vu] = ju
        cfg.save(); refresh_jf_map()
    ttk.Button(f_jf, text="➕ Mapping", command=add_jf_mapping).pack(anchor="w", pady=(4, 0))
    jf_log = tk.Text(f_jf, height=10, font=("Consolas", 9),
                     bg="#0F172A", fg="#E2E8F0", state="disabled")
    jf_log.pack(fill="both", expand=True, pady=(10, 0))
    def jf_log_append(msg): root.after(0, lambda: _append_log(jf_log, msg))
    def jf_sync_click():
        vu = dl_user_var.get()
        if not vu: messagebox.showinfo("Info", "Nutzer im Sync-Tab wählen."); return
        threading.Thread(target=lambda: jellyfin_sync_user(cfg, vu, log=jf_log_append, scan_first=True),
                         daemon=True).start()
    def jf_preview_click():
        vu = dl_user_var.get()
        if not vu: messagebox.showinfo("Info", "Nutzer im Sync-Tab wählen."); return
        threading.Thread(target=lambda: preview_jellyfin_link(cfg, vu, jf_log_append),
                         daemon=True).start()
    btn_row_jf = ttk.Frame(f_jf); btn_row_jf.pack(fill="x", pady=(10, 0))
    ttk.Button(btn_row_jf, text="🔍 Was würde passieren?",
               command=jf_preview_click).pack(side="left")
    ttk.Button(btn_row_jf, text="🎬 Jellyfin-Sync starten (mit Scan)",
               style="Accent.TButton", command=jf_sync_click).pack(side="left", padx=(6, 0))
    refresh_jf_map()

    # ---------- Export Tab ----------
    f_exp = ttk.Frame(content, padding=24); views["export"] = f_exp
    ttk.Label(f_exp, text="Export", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_exp, text="Picard-Naming: [album-artist]/[album]/[track #]. [title]",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    exp_music_var = tk.StringVar(value=cfg.settings.get("music_root", ""))
    exp_play_var = tk.StringVar(value=cfg.settings.get("playlist_root", ""))
    exp_auto_var = tk.BooleanVar(value=cfg.settings.get("auto_map", False))
    exp_force_var = tk.BooleanVar(value=False)
    row = ttk.Frame(f_exp); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Musik-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=exp_music_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3,
               command=lambda: exp_music_var.set(filedialog.askdirectory() or exp_music_var.get())).pack(side="left", padx=(4, 0))
    row = ttk.Frame(f_exp); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Playlist-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=exp_play_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3,
               command=lambda: exp_play_var.set(filedialog.askdirectory() or exp_play_var.get())).pack(side="left", padx=(4, 0))
    ttk.Checkbutton(f_exp, text="Ordner-Schema automatisch erkennen",
                    variable=exp_auto_var).pack(anchor="w", pady=(6, 0))
    ttk.Checkbutton(f_exp, text="Bestehende überschreiben",
                    variable=exp_force_var).pack(anchor="w", pady=(2, 0))
    exp_log = tk.Text(f_exp, height=10, font=("Consolas", 9),
                      bg="#0F172A", fg="#E2E8F0", state="disabled")
    exp_log.pack(fill="both", expand=True, pady=(10, 0))
    def exp_log_append(msg): root.after(0, lambda: _append_log(exp_log, msg))
    def do_export():
        mr = exp_music_var.get().strip(); pr = exp_play_var.get().strip()
        if not mr: messagebox.showerror("Fehler", "Musik-Zielordner erforderlich."); return
        cfg.settings["music_root"] = mr; cfg.settings["playlist_root"] = pr
        cfg.settings["auto_map"] = exp_auto_var.get(); cfg.save()
        users = list(cfg.users.keys())
        if not users: messagebox.showinfo("Info", "Keine Nutzer."); return
        exp_log_append("Starte Export…")
        def worker():
            try:
                n = organize_and_export(cfg, users, mr, pr,
                                        force=exp_force_var.get(),
                                        auto_map=exp_auto_var.get(),
                                        log=exp_log_append)
                exp_log_append(f"✓ Export: {n} Datei(en)")
            except Exception as e: exp_log_append(f"✗ {e}")
        threading.Thread(target=worker, daemon=True).start()
    ttk.Button(f_exp, text="📦 Export starten", style="Accent.TButton",
               command=do_export).pack(anchor="w", pady=(10, 0))

    # ---------- Settings Tab ----------
    f_set = ttk.Frame(content, padding=24); views["settings"] = f_set
    ttk.Label(f_set, text="Einstellungen", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_set, text="Alle Aktionen und Pfade an einem Ort.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    sub_nb = ttk.Notebook(f_set); sub_nb.pack(fill="both", expand=True)

    # Aktionen
    tab_act = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_act, text="Aktionen")
    ttk.Label(tab_act, text="Was beim Sync ausgeführt wird:",
              style="Bold.TLabel").pack(anchor="w", pady=(0, 8))
    opt_med_var = tk.BooleanVar(value=cfg.settings.get("opt_mediathek", True))
    opt_pl_var = tk.BooleanVar(value=cfg.settings.get("opt_playlists", True))
    opt_scan_var = tk.BooleanVar(value=cfg.settings.get("scan_after_download", True))
    opt_chk_var = tk.BooleanVar(value=cfg.settings.get("opt_check", False))
    opt_jf_var = tk.BooleanVar(value=cfg.settings.get("jellyfin_after_scan", True))
    opt_per_dl_var = tk.BooleanVar(value=cfg.settings.get("scan_per_download", False))
    ttk.Checkbutton(tab_act, text="Mediatheken synchronisieren", variable=opt_med_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_act, text="Playlists synchronisieren", variable=opt_pl_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_act, text="Nach Downloads: Library-Scan (warten)", variable=opt_scan_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_act, text="Auf Updates prüfen (Check)", variable=opt_chk_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_act, text="Jellyfin-Playlists aktualisieren (nach Scan)", variable=opt_jf_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_act, text="Scan pro Download (statt einmal am Ende)", variable=opt_per_dl_var).pack(anchor="w", pady=(8, 2))

    # Pfade + Defaults
    tab_paths = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_paths, text="Pfade & Defaults")
    ttk.Label(tab_paths, text="Pfade", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    set_music_var = tk.StringVar(value=cfg.settings.get("music_root", ""))
    set_play_var = tk.StringVar(value=cfg.settings.get("playlist_root", ""))
    row = ttk.Frame(tab_paths); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Musik-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=set_music_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3,
               command=lambda: set_music_var.set(filedialog.askdirectory() or set_music_var.get())).pack(side="left", padx=(4, 0))
    row = ttk.Frame(tab_paths); row.pack(fill="x", pady=(0, 12))
    ttk.Label(row, text="Playlist-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=set_play_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3,
               command=lambda: set_play_var.set(filedialog.askdirectory() or set_play_var.get())).pack(side="left", padx=(4, 0))

    ttk.Label(tab_paths, text="Standardverhalten", style="Bold.TLabel").pack(anchor="w", pady=(6, 6))
    ttk.Label(tab_paths, text="Manuelle Dateien:").pack(anchor="w")
    man_var = tk.StringVar(value=cfg.settings.get("manual_file_action", "keep"))
    ttk.Combobox(tab_paths, textvariable=man_var, state="readonly",
                 values=["keep", "move_removed", "delete", "ask", "ignore"]).pack(anchor="w", pady=(2, 10))
    ttk.Label(tab_paths, text="Entfernte Titel — Datei-Aktion:").pack(anchor="w")
    rem_var = tk.StringVar(value=cfg.settings.get("on_track_removed_file", "keep_file"))
    ttk.Combobox(tab_paths, textvariable=rem_var, state="readonly",
                 values=["keep_file", "move_removed", "delete"]).pack(anchor="w", pady=(2, 6))
    rem_local_var = tk.BooleanVar(value=cfg.settings.get("on_track_removed_from_local_playlist", True))
    rem_jf_var = tk.BooleanVar(value=cfg.settings.get("on_track_removed_from_jellyfin_playlist", True))
    ttk.Checkbutton(tab_paths, text="Auch aus lokaler Playlist (.m3u8) entfernen",
                    variable=rem_local_var).pack(anchor="w", pady=1)
    ttk.Checkbutton(tab_paths, text="Auch aus Jellyfin-Playlist entfernen "
                                    "(aus = append-only, nichts wird gelöscht)",
                    variable=rem_jf_var).pack(anchor="w", pady=(1, 10))
    ttk.Label(tab_paths, text="Scan-Timeout (Sekunden):").pack(anchor="w")
    st_var = tk.StringVar(value=str(cfg.settings.get("scan_timeout", 300)))
    ttk.Entry(tab_paths, textvariable=st_var, width=10).pack(anchor="w", pady=(2, 0))

    def save_settings():
        cfg.settings["opt_mediathek"] = opt_med_var.get()
        cfg.settings["opt_playlists"] = opt_pl_var.get()
        cfg.settings["scan_after_download"] = opt_scan_var.get()
        cfg.settings["opt_check"] = opt_chk_var.get()
        cfg.settings["jellyfin_after_scan"] = opt_jf_var.get()
        cfg.settings["scan_per_download"] = opt_per_dl_var.get()
        cfg.settings["music_root"] = set_music_var.get().strip()
        cfg.settings["playlist_root"] = set_play_var.get().strip() or set_music_var.get().strip()
        cfg.settings["manual_file_action"] = man_var.get()
        cfg.settings["on_track_removed_file"] = rem_var.get()
        cfg.settings["on_track_removed_from_local_playlist"] = rem_local_var.get()
        cfg.settings["on_track_removed_from_jellyfin_playlist"] = rem_jf_var.get()
        try: cfg.settings["scan_timeout"] = int(st_var.get())
        except ValueError: pass
        cfg.save()
        messagebox.showinfo("Gespeichert", "Einstellungen gespeichert.")

    ttk.Button(tab_paths, text="💾 Einstellungen speichern",
               style="Accent.TButton", command=save_settings).pack(anchor="w", pady=(14, 0))

    # Cron
    tab_cron = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_cron, text="Cron")
    ttk.Label(tab_cron, text="Automatischer täglicher Sync",
              style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    cur_cron = _current_cron()
    cron_status_lbl = ttk.Label(tab_cron,
        text=f"Aktuell: {cur_cron or 'nicht aktiv'}",
        style="Muted.TLabel", wraplength=600)
    cron_status_lbl.pack(anchor="w", pady=(0, 10))
    cron_frame = ttk.Frame(tab_cron); cron_frame.pack(fill="x", pady=(0, 8))
    ttk.Label(cron_frame, text="Stunde (0-23):").pack(side="left")
    cron_h_var = tk.StringVar(value="4")
    ttk.Entry(cron_frame, textvariable=cron_h_var, width=4).pack(side="left", padx=(4, 12))
    ttk.Label(cron_frame, text="Minute (0-59):").pack(side="left")
    cron_m_var = tk.StringVar(value="0")
    ttk.Entry(cron_frame, textvariable=cron_m_var, width=4).pack(side="left", padx=(4, 12))
    ttk.Label(cron_frame, text="→ täglich um HH:MM").pack(side="left")
    def set_cron():
        try:
            h = int(cron_h_var.get()); m = int(cron_m_var.get())
            if not (0 <= h <= 23 and 0 <= m <= 59): raise ValueError()
        except ValueError:
            messagebox.showerror("Fehler", "Ungültige Zeit (0-23 / 0-59)."); return
        line = _build_cron_line(h, m)
        if _install_cron(line):
            messagebox.showinfo("OK", f"Cronjob installiert: {m} {h} * * *")
            cron_status_lbl.config(text=f"Aktuell: {line}")
        else:
            messagebox.showerror("Fehler", "Cronjob konnte nicht gesetzt werden.")
    def del_cron():
        if _remove_cron():
            messagebox.showinfo("OK", "Cronjob entfernt.")
            cron_status_lbl.config(text="Aktuell: nicht aktiv")
        else:
            messagebox.showerror("Fehler", "Cronjob konnte nicht entfernt werden.")
    btn_cron = ttk.Frame(tab_cron); btn_cron.pack(fill="x", pady=(4, 0))
    ttk.Button(btn_cron, text="Cronjob setzen", command=set_cron).pack(side="left")
    ttk.Button(btn_cron, text="Cronjob entfernen", command=del_cron).pack(side="left", padx=(6, 0))
    ttk.Separator(tab_cron, orient="horizontal").pack(fill="x", pady=12)
    ttk.Label(tab_cron,
              text="Hinweis: Der Cronjob führt 'Vaultune.py update --all' aus und\n"
                   "verwendet alle aktuellen Einstellungen (Aktionen, Pfade, Jellyfin).",
              style="Muted.TLabel", justify="left").pack(anchor="w")

    # Tools
    tab_tools = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_tools, text="Tools")
    ttk.Label(tab_tools, text="Abhängigkeiten", style="Bold.TLabel").pack(anchor="w", pady=(0, 8))
    for tool, label in [("gamdl", "gamdl"), ("spotdl", "spotdl"), ("yt-dlp", "yt-dlp")]:
        ttk.Label(tab_tools, text=f"{'✓' if tool_installed(tool) else '✗'} {label}").pack(anchor="w")
    ttk.Label(tab_tools, text=f"{'✓' if ffmpeg_available() else '✗'} ffmpeg/ffprobe").pack(anchor="w")
    ttk.Label(tab_tools, text=f"{'✓' if picard_available() else '✗'} MusicBrainz Picard").pack(anchor="w")
    ttk.Separator(tab_tools, orient="horizontal").pack(fill="x", pady=12)
    ttk.Label(tab_tools, text="Erneut einrichten:", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    ttk.Label(tab_tools,
              text=f"Terminal: python3 {Path(__file__).name} --setup",
              style="Muted.TLabel").pack(anchor="w")

    # Manager-Callbacks
    def ui_update(): root.after(0, refresh_jobs)
    def ui_log(t, line): root.after(0, lambda: _append_log(job_log, f"[{t.user}/{t.name}] {line}"))
    def ui_done(t): root.after(0, lambda: (refresh_jobs(),
                                            _append_log(job_log, f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})")))
    mgr.on_update = ui_update; mgr.on_log = ui_log; mgr.on_done = ui_done

    refresh_dl_users(); refresh_jobs(); show_view("download")
    root.protocol("WM_DELETE_WINDOW",
                  lambda: (mgr.current and not messagebox.askyesno("Beenden", "Download läuft. Beenden?") or root.destroy()))
    root.mainloop()
    return 0

# ---------- CLI ----------
def cli_main(argv=None):
    p = argparse.ArgumentParser(prog=APP_NAME, description=f"{APP_NAME} {VERSION}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="Ersteinrichtung erneut ausführen")
    sub.add_parser("list-users")
    pa = sub.add_parser("add-user"); pa.add_argument("name")
    pa.add_argument("--apple-account", action="append", default=[])
    pa.add_argument("--spotify-account", action="append", default=[])
    pa.add_argument("--apple-token", default="")
    pa.add_argument("--spotify-cookies", default="")
    pa.add_argument("--mediathek", action="append", default=[])
    pa.add_argument("--mediathek-url", default="")
    pa.add_argument("--playlist", action="append", default=[])
    pa.add_argument("--spotify-username", default="")
    pa.add_argument("--picard", action="store_true")
    pr = sub.add_parser("remove-user"); pr.add_argument("name")
    ps = sub.add_parser("sync")
    ps.add_argument("user", nargs="?"); ps.add_argument("--all", action="store_true")
    ps.add_argument("--only", default="")
    ps.add_argument("--only-mediathek", action="store_true")
    ps.add_argument("--only-playlists", action="store_true")
    ps.add_argument("--only-check", action="store_true")
    ps.add_argument("--only-jellyfin", action="store_true")
    pe = sub.add_parser("export")
    pe.add_argument("user", nargs="?"); pe.add_argument("--all", action="store_true")
    pe.add_argument("--music-root", required=True)
    pe.add_argument("--playlist-root", default="")
    pe.add_argument("--force", action="store_true"); pe.add_argument("--auto-map", action="store_true")
    pc = sub.add_parser("check")
    pc.add_argument("user", nargs="?"); pc.add_argument("--all", action="store_true")
    pj = sub.add_parser("jellyfin-sync")
    pj.add_argument("user", nargs="?"); pj.add_argument("--all", action="store_true")
    pj.add_argument("--no-scan", action="store_true")
    pprev = sub.add_parser("preview-jellyfin",
                           help="Zeigt was der nächste Jellyfin-Sync tun würde")
    pprev.add_argument("user", nargs="?"); pprev.add_argument("--all", action="store_true")
    pu = sub.add_parser("update", help="Full: Download → Scan → Jellyfin-Sync")
    pu.add_argument("user", nargs="?"); pu.add_argument("--all", action="store_true")
    pu.add_argument("--only-mediathek", action="store_true")
    pu.add_argument("--only-playlists", action="store_true")
    pu.add_argument("--no-scan", action="store_true")
    pu.add_argument("--no-jellyfin", action="store_true")
    pu.add_argument("--scan-per-download", action="store_true")
    pp = sub.add_parser("open-picard"); pp.add_argument("user")
    sub.add_parser("gui")

    args = p.parse_args(argv)
    cfg = Config()

    if args.cmd == "setup":
        if not sys.stdin.isatty():
            print("✗ setup braucht ein Terminal."); return 1
        first_run_setup(cfg); return 0
    if args.cmd == "gui":
        if needs_setup(cfg):
            if not sys.stdin.isatty():
                print("✗ Ersteinrichtung braucht ein Terminal."); return 1
            first_run_setup(cfg)
        return run_gui()
    if args.cmd == "list-users":
        for name, u in cfg.users.items():
            print(f"- {name}: apple={len(u['accounts'].get('apple', []))} "
                  f"spotify={len(u['accounts'].get('spotify', []))} "
                  f"mediatheks={len(u.get('mediatheks', []))} "
                  f"playlists={len(u.get('playlists', []))}")
        return 0
    if args.cmd == "add-user":
        cfg.add_user(args.name)
        for spec in args.apple_account:
            if ":" in spec:
                label, val = spec.split(":", 1); cfg.add_account(args.name, "apple", label, val)
        if args.apple_token: cfg.add_account(args.name, "apple", "default", args.apple_token)
        for spec in args.spotify_account:
            if ":" in spec:
                label, val = spec.split(":", 1); cfg.add_account(args.name, "spotify", label, val)
        if args.spotify_cookies: cfg.add_account(args.name, "spotify", "default", args.spotify_cookies)
        for spec in args.mediathek:
            parts = spec.split(":", 2)
            if len(parts) == 3 and parts[0] in ("apple", "spotify", "youtube", "soundcloud"):
                cfg.add_mediathek(args.name, parts[0], parts[1], parts[2])
        if args.mediathek_url:
            src = detect_source(args.mediathek_url) or "youtube"
            cfg.add_mediathek(args.name, src, "default", args.mediathek_url)
        for spec in args.playlist:
            parts = spec.split(":", 3)
            if len(parts) == 4 and parts[1] in ("apple", "spotify", "youtube", "soundcloud"):
                cfg.add_playlist(args.name, parts[0], parts[1], parts[2], parts[3])
        if args.spotify_username: cfg.get_user(args.name)["spotify_username"] = args.spotify_username
        if args.picard: cfg.get_user(args.name)["picard_after_sync"] = True
        cfg.save()
        print(f"✓ Nutzer '{args.name}' gespeichert."); return 0
    if args.cmd == "remove-user":
        ok = cfg.remove_user(args.name)
        print(("✓ entfernt" if ok else "✗ nicht gefunden")); return 0 if ok else 1
    if args.cmd == "sync":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names:
            if not (args.only_playlists or args.only_check or args.only_jellyfin or args.only_mediathek):
                args.only_mediathek = args.only_playlists = True
            if args.only_mediathek or args.only_playlists:
                mgr = DownloadManager(cfg, on_log=lambda t, l: print(f"[{t.user}/{t.name}] {l}"),
                                      on_done=lambda t: print(f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})"))
                for t in build_tasks_for_user(cfg, name, only=args.only or None):
                    if args.only_mediathek and t.kind != "mediathek": continue
                    if args.only_playlists and t.kind != "playlist": continue
                    mgr.add_task(t)
                mgr.wait_all()
            if args.only_check: check_user_updates(cfg, name, log=print)
            if args.only_jellyfin: jellyfin_sync_user(cfg, name, log=print, scan_first=True)
        return 0
    if args.cmd == "export":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        cfg.settings["music_root"] = args.music_root
        cfg.settings["playlist_root"] = args.playlist_root or args.music_root
        cfg.settings["auto_map"] = args.auto_map; cfg.save()
        n = organize_and_export(cfg, names, args.music_root,
                                args.playlist_root or args.music_root,
                                force=args.force, auto_map=args.auto_map, log=print)
        print(f"✓ Export: {n} Datei(en)"); return 0
    if args.cmd == "check":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names: check_user_updates(cfg, name, log=print)
        return 0
    if args.cmd == "jellyfin-sync":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names:
            jellyfin_sync_user(cfg, name, log=print, scan_first=not args.no_scan)
        return 0
    if args.cmd == "preview-jellyfin":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names:
            print(f"\n=== Vorschau: {name} ===")
            preview_jellyfin_link(cfg, name, log=print)
        return 0
    if args.cmd == "update":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        only = "mediathek" if args.only_mediathek else ("playlist" if args.only_playlists else None)
        for name in names:
            print(f"\n=== Update: {name} ===")
            update_user(cfg, name, log=print,
                        override_scan=False if args.no_scan else None,
                        override_jellyfin=False if args.no_jellyfin else None,
                        override_only=only,
                        override_per_download=True if args.scan_per_download else None)
        return 0
    if args.cmd == "open-picard":
        target = DOWNLOADS_DIR / args.user
        if not target.exists(): print("✗ Kein Download-Ordner."); return 1
        ok, msg = open_in_picard(target); print(("✓ " if ok else "✗ ") + msg)
        return 0 if ok else 1
    p.print_help(); return 0

def main():
    cfg = Config()
    if len(sys.argv) > 1 and sys.argv[1] == "--setup":
        if not sys.stdin.isatty():
            print("✗ --setup braucht ein Terminal."); return 1
        first_run_setup(cfg); return 0
    if len(sys.argv) == 1:
        if needs_setup(cfg):
            if sys.stdin.isatty():
                first_run_setup(cfg)
            elif _open_terminal_for_setup():
                return 0
            else:
                print("✗ Ersteinrichtung braucht Terminal.")
                print(f"  python3 {os.path.abspath(__file__)} --setup")
                return 1
        if sys.platform == "win32" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            try: return run_gui()
            except Exception as e:
                print("GUI konnte nicht gestartet werden:", e)
                return cli_main(["--help"])
        else: return cli_main(["--help"])
    return cli_main(sys.argv[1:])

if __name__ == "__main__":
    sys.exit(main())
