#!/usr/bin/env python3
"""
Vaultune 11.0 — Music Downloader + Library Organizer + Jellyfin Sync
Multi-Account, Auto-Discovery, Picard-Naming, Jellyfin-M3U-Import,
manuelle Dateien mit Custom-Tag, konfigurierbares Entfernen von Titeln.
Debian + Windows, GUI + CLI.
"""
import argparse, json, os, queue, re, shutil, subprocess, sys, threading, time
import urllib.request, urllib.parse, urllib.error, uuid
from pathlib import Path

APP_NAME, VERSION = "Vaultune", "11.0"
ACCENT, BG_MAIN, BG_SIDE, BG_CARD = "#0D9488", "#F8FAFC", "#0F172A", "#FFFFFF"
TEXT_DARK, TEXT_MUTED = "#0F172A", "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
VTAG_KEY = "comment"
VTAG_RE = re.compile(r"\[VAULTUNE:(\w+)\]")

HOME = Path.home()
CONFIG_DIR = (Path(os.environ.get("APPDATA", HOME)) if sys.platform == "win32"
              else Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config"))) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
DATA_DIR = HOME / "Music" / APP_NAME
DOWNLOADS_DIR = DATA_DIR / "downloads"
TEMP_DIR = DATA_DIR / "tmp"
for d in (CONFIG_DIR, DATA_DIR, DOWNLOADS_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------- Helpers ----------
def hidden_popen(cmd, **kw):
    if sys.platform == "win32":
        kw.setdefault("creationflags", CREATE_NO_WINDOW)
    return subprocess.Popen(cmd, **kw)

def run_cmd(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {cmd[0]}"
    except Exception as e:
        return 1, "", str(e)

def sanitize(name, maxlen=80):
    if not name: return "Unknown"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name or "Unknown")[:maxlen]

def normalize(s):
    if not s: return ""
    s = s.lower()
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()

def scan_audio(folder):
    if not folder or not folder.exists(): return []
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                  and not p.name.endswith(".vtmp" + p.suffix))

def detect_source(url):
    if not url: return None
    u = url.lower()
    if "music.apple.com" in u: return "apple"
    if "spotify.com" in u: return "spotify"
    if "youtube.com" in u or "youtu.be" in u: return "youtube"
    if "soundcloud.com" in u: return "soundcloud"
    return None

def which(name): return shutil.which(name)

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
def picard_available(): return which("picard") is not None or which("MusicBrainzPicard") is not None

def open_in_picard(path):
    p = which("picard") or which("MusicBrainzPicard")
    if not p: return False, "MusicBrainz Picard nicht gefunden."
    try:
        subprocess.Popen([p, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "Picard geöffnet."
    except Exception as e: return False, str(e)

# ---------- Metadata + Tagging ----------
_META_CACHE = {}

def get_tags_ffprobe(path, use_cache=True):
    if not ffprobe_available(): return {}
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
        except Exception: pass
    _META_CACHE[key] = tags
    return tags

def write_vaultune_tag(path, origin="vaultune"):
    """Schreibt [VAULTUNE:origin] in comment-Metadaten (via ffmpeg)."""
    if not ffmpeg_available():
        return False
    path = Path(path)
    if not path.exists(): return False
    existing = get_tags_ffprobe(path, use_cache=False).get(VTAG_KEY, "")
    marker = f"[VAULTUNE:{origin}]"
    if marker in existing:
        return True
    new_comment = f"{existing} {marker}".strip() if existing else marker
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
    """Returns {'origin': 'vaultune'|'manual'} or None."""
    comment = get_tags_ffprobe(path).get(VTAG_KEY, "")
    m = VTAG_RE.search(comment)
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

# ---------- Spotify Playlist Discovery ----------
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
    except Exception as e:
        return None, str(e)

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
    def _req(self, method, path, params=None, body=None):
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
        with urllib.request.urlopen(req, timeout=20) as resp:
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
            if not items or start >= (res or {}).get("TotalRecordCount", 0): return mapping

# ---------- M3U Matching ----------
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
    if allow_name_only and len(candidates) == 1:
        return candidates[0][1]
    return None

def import_m3u_to_jellyfin(client, user_id, m3u_path, playlist_name,
                           is_public=False, log=print):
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
    if existing:
        client.update_playlist(existing["Id"], name=playlist_name,
                               ids=ids, is_public=is_public)
        log(f"  ✓ Playlist '{playlist_name}' aktualisiert (privat={not is_public})")
    else:
        client.create_playlist(user_id, playlist_name, ids, is_public=is_public)
        log(f"  ✓ Playlist '{playlist_name}' erstellt (privat={not is_public})")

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
                "on_track_removed": "keep_file",     # keep_file|move_removed|delete
                "manual_file_action": "ask",          # ask|keep|delete|move_removed|ignore
            },
        }
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text("utf-8"))
                self.data.update(loaded)
                self.data.setdefault("settings", {})
                self.data["settings"].setdefault("jellyfin_user_map", {})
                self.data["settings"].setdefault("on_track_removed", "keep_file")
                self.data["settings"].setdefault("manual_file_action", "ask")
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
                "name": name,
                "accounts": {"apple": [], "spotify": []},
                "mediatheks": [],
                "playlists": [],
                "spotify_username": "",
                "apple_username": "",
                "picard_after_sync": False,
                "last_hashes": {},
                "last_tracks": {},   # NEW: {"playlist:Name": [...], "mediathek:src-acc": [...]}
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

# ---------- Task ----------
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

# ---------- DownloadManager ----------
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

# ---------- Track Removal Handler ----------
def handle_removed_tracks(cfg, user_name, key, removed_tracks, log=print):
    """Behandelt aus Playlist entfernte Titel gemäß on_track_removed."""
    if not removed_tracks: return
    action = cfg.settings.get("on_track_removed", "keep_file")
    music_root = cfg.settings.get("music_root", "")
    if not music_root: return
    music_user_dir = Path(music_root) / user_name
    if not music_user_dir.exists(): return

    index = {}
    for f in scan_audio(music_user_dir):
        artist, _, _, title = extract_meta(f)
        index[normalize(f"{artist} - {title}")] = f

    for tname in removed_tracks:
        key_norm = normalize(tname)
        hit = index.get(key_norm)
        if not hit:
            # Fallback: nur Titel
            hit = next((f for f in scan_audio(music_user_dir)
                        if normalize(f.stem) == key_norm), None)
        if not hit:
            log(f"  ⚠ Entfernt: '{tname}' (Datei nicht gefunden)"); continue
        if action == "keep_file":
            log(f"  ℹ Entfernt aus Playlist, Datei bleibt: {hit.name}")
        elif action == "move_removed":
            removed_dir = music_user_dir / "_removed"
            removed_dir.mkdir(exist_ok=True)
            try:
                shutil.move(str(hit), str(removed_dir / hit.name))
                log(f"  → {hit.name} → _removed/")
            except Exception as e:
                log(f"  ✗ {e}")
        elif action == "delete":
            try:
                hit.unlink(); log(f"  🗑 {hit.name}")
            except Exception as e:
                log(f"  ✗ {e}")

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
                    log(f"  ➖ {len(removed)} entfernt, behandle…")
                    handle_removed_tracks(cfg, user_name, key, removed, log)
                if added:
                    log(f"  ➕ {len(added)} neu")
            hashes[key] = h
            last_tracks[key] = list(titles)
            changed = True

    for med in u.get("mediatheks", []):
        ck = cfg.account_value(user_name, "spotify", med["account"]) if med["source"] == "spotify" else ""
        check_one("Mediathek", f"{med['source']}-{med['account']}",
                  med["url"], med["source"], ck)
    for pl in u.get("playlists", []):
        ck = cfg.account_value(user_name, "spotify", pl["account"]) if pl["source"] == "spotify" else ""
        check_one("Playlist", pl["name"], pl["url"], pl["source"], ck)

    if changed: cfg.save()
    return changed

# ---------- Manual File Detection ----------
def scan_manual_files(music_user_dir):
    if not music_user_dir.exists(): return []
    manual = []
    for f in scan_audio(music_user_dir):
        if read_vaultune_tag(f) is None:
            manual.append(f)
    return manual

def handle_manual_files(cfg, user_name, music_user_dir, log=print, gui_callback=None):
    manual = scan_manual_files(music_user_dir)
    if not manual:
        return
    log(f"ℹ {len(manual)} manuelle Datei(en) in {music_user_dir}")
    for f in manual[:50]:
        log(f"  - {f.name}")
    if len(manual) > 50:
        log(f"  … und {len(manual) - 50} weitere")

    action = cfg.settings.get("manual_file_action", "ask")
    if action == "ask":
        if gui_callback:
            action = gui_callback(manual)
        else:
            action = "keep"

    if action == "keep":
        for f in manual: write_vaultune_tag(f, "manual")
        log(f"✓ {len(manual)} Datei(en) getaggt als [VAULTUNE:manual]")
    elif action == "delete":
        for f in manual:
            try: f.unlink()
            except Exception: pass
        log(f"🗑 {len(manual)} Datei(en) gelöscht")
    elif action == "move_removed":
        removed_dir = music_user_dir / "_removed"
        removed_dir.mkdir(exist_ok=True)
        for f in manual:
            try: shutil.move(str(f), str(removed_dir / f.name))
            except Exception: pass
        log(f"→ {len(manual)} Datei(en) nach _removed/")
    elif action == "ignore":
        log(f"ℹ Manuelle Datei(en) ignoriert")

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
                        force=False, auto_map=False, log=print,
                        manual_callback=None):
    if not playlist_root: playlist_root = music_root
    map_music, sug_m = detect_user_folder_mapping(music_root, user_names, auto_map)
    map_play, sug_p = detect_user_folder_mapping(playlist_root, user_names, auto_map)
    if sug_m or sug_p:
        log(f"Schema-Erkennung: {len(sug_m)} Musik-, {len(sug_p)} Playlist-Mappings")
        for u, v in sug_m + sug_p: log(f"  '{u}' -> '{v}'")

    exported = 0
    for user in user_names:
        if not cfg.get_user(user): continue
        music_dir = Path(music_root) / map_music.get(user, user)
        play_dir = Path(playlist_root) / map_play.get(user, user)
        music_dir.mkdir(parents=True, exist_ok=True)
        play_dir.mkdir(parents=True, exist_ok=True)

        user_dl = DOWNLOADS_DIR / user
        if not user_dl.exists():
            # Keine Downloads, aber manuelle Dateien evtl. vorhanden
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
                        except Exception as e:
                            log(f"✗ {f}: {e}")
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

        # Manuelle Dateien im User-Ordner behandeln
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

# ---------- GUI ----------
def run_gui():
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog
    except Exception as e:
        print("Tkinter nicht verfügbar:", e); return 1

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
        if hasattr(v, "on_show"): v.on_show()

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

    for k, i, l in [("download", "⬇️", "Download"), ("jobs", "📋", "Jobs"),
                    ("users", "👤", "Nutzer"), ("export", "📦", "Export"),
                    ("jellyfin", "🎬", "Jellyfin"), ("settings", "⚙", "Einstellungen")]:
        nav_btn(k, i, l)

    # ---------- Download View ----------
    f_dl = ttk.Frame(content, padding=24); views["download"] = f_dl
    ttk.Label(f_dl, text="Download / Sync", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_dl, text="Nutzer wählen und Aktionen ausführen.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    dl_user_var = tk.StringVar()
    ttk.Label(f_dl, text="Nutzer:", style="Bold.TLabel").pack(anchor="w")
    dl_user_cb = ttk.Combobox(f_dl, textvariable=dl_user_var, state="readonly")
    dl_user_cb.pack(fill="x", pady=(2, 12))

    opt_frame = ttk.LabelFrame(f_dl, text="Auszuführende Aktionen", padding=10)
    opt_frame.pack(fill="x", pady=(0, 12))
    opt_mediathek = tk.BooleanVar(value=True)
    opt_playlists = tk.BooleanVar(value=True)
    opt_check = tk.BooleanVar(value=False)
    opt_jellyfin = tk.BooleanVar(value=False)
    ttk.Checkbutton(opt_frame, text="Mediatheken synchronisieren", variable=opt_mediathek).pack(anchor="w")
    ttk.Checkbutton(opt_frame, text="Playlists synchronisieren", variable=opt_playlists).pack(anchor="w")
    ttk.Checkbutton(opt_frame, text="Auf Updates prüfen", variable=opt_check).pack(anchor="w")
    ttk.Checkbutton(opt_frame, text="Nach Jellyfin synchronisieren", variable=opt_jellyfin).pack(anchor="w")

    btn_row = ttk.Frame(f_dl); btn_row.pack(fill="x", pady=(0, 12))
    ttk.Button(btn_row, text="▶ Ausführen", style="Accent.TButton",