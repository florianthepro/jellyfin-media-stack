#!/usr/bin/env python3
"""
Vaultune 18.0 — Final
=====================
Ziel: Bestehende Jellyfin-Playlists übernehmen, lokal syncen, Live-Status sehen.

Setup:
    python3 Vaultune.py --setup          (oder einfach beim ersten Start)
    → Tools installieren (apt: python3-tk, ffmpeg; pip: gamdl, spotdl, yt-dlp)
    → Jellyfin (optional): URL + API-Key → bestehende Playlists werden übernommen
    → Musikordner wählen (default: ~/Music/Vaultune)
    → Systembenutzer = Vaultune-Nutzer (1:1 Jellyfin-User)
    → Cron einrichten (default: täglich 04:00)

Danach:
    python3 Vaultune.py                  → GUI mit Live-Übersicht
    python3 Vaultune.py update --all     → Cron-Aufruf (macht alles)
    python3 Vaultune.py --help

Ordnerstruktur:
    <music_root>/<user>/
      ├── songs/<artist>/<album>/<track>. <title>.<ext>
      ├── playlists/<name>.m3u8
      └── state.json       (Live-Status: fehlend, nur lokal, entfernt)

Was passiert automatisch (via Cron oder GUI "Jetzt aktualisieren"):
    1. Alle Quellen prüfen (Spotify / Apple / YouTube / SoundCloud)
    2. Neue Tracks herunterladen → in <songs>/ einsortieren (Picard-Naming)
    3. Entfernte Tracks behandeln (Datei behalten / löschen / verschieben)
    4. M3U8-Playlists aktualisieren
    5. Jellyfin-Library scannen (falls konfiguriert)
    6. Jellyfin-Playlists mergen (smart: manuelle User-Adds bleiben)
    7. State.json neu berechnen → GUI zeigt Live-Status
"""
import argparse, json, os, re, shutil, subprocess, sys, threading, time
import urllib.request, urllib.parse, urllib.error, uuid
from pathlib import Path

APP_NAME, VERSION = "Vaultune", "18.0"
ACCENT, BG_MAIN, BG_SIDE = "#0D9488", "#F8FAFC", "#0F172A"
TEXT_DARK, TEXT_MUTED = "#0F172A", "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
VTAG_KEY = "comment"
VTAG_RE = re.compile(r"\[VAULTUNE:(\w+)\]")
VAULTUNE_CRON_MARKER = "# VAULTUNE_CRON"

SERVICES = {
    "spotify":    {"label": "Spotify",       "icon": "🎧", "cred_kind": "cookies"},
    "apple":      {"label": "Apple Music",   "icon": "🍎", "cred_kind": "token"},
    "youtube":    {"label": "YouTube Music", "icon": "▶️", "cred_kind": None},
    "soundcloud": {"label": "SoundCloud",    "icon": "☁️", "cred_kind": None},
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

def ffmpeg_ok(): return which("ffmpeg") is not None and which("ffprobe") is not None
def picard_ok(): return which("picard") or which("MusicBrainzPicard") is not None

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

def _ask(prompt, default="", valid=None):
    while True:
        suffix = f" [{default}]" if default else ""
        try: ans = input(f"  {prompt}{suffix}: ").strip()
        except EOFError: return default
        if not ans: ans = default
        if valid and ans not in valid:
            print(f"    ✗ Ungültig. Erlaubt: {', '.join(sorted(valid))}")
            continue
        return ans

def _ask_yn(prompt, default="n"):
    val = _ask(prompt, default, valid={"j", "n", "J", "N", "y", "Y"}).lower()
    return val in ("j", "y")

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
    log = DATA_DIR / "cron.log"
    return f"{minute} {hour} * * * {sys.executable} {script} update --all >> {log} 2>&1"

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
    if not which("ffmpeg"): return False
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

def picard_naming_path(path, songs_root, user):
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

# ============================================================
# M3U8 Matching + Smart Merge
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

def _merge_ids(current_ids, target_ids, prev_vaultune_ids, mode="smart"):
    current_set = set(current_ids); target_set = set(target_ids)
    prev_set = set(prev_vaultune_ids or [])
    if mode == "overwrite":
        return (list(target_ids), len(target_set - current_set),
                len(current_set - target_set), 0)
    if prev_set: manual_set = current_set - prev_set
    else: manual_set = current_set - target_set
    if mode == "append_only":
        to_add = [i for i in target_ids if i not in current_set]
        return list(current_ids) + to_add, len(to_add), 0, len(manual_set)
    final = []; seen = set()
    for i in target_ids:
        if i not in seen: final.append(i); seen.add(i)
    for i in current_ids:
        if i not in seen and i in manual_set:
            final.append(i); seen.add(i)
    return final, len(set(final) - current_set), len(current_set - set(final)), len(manual_set)

def import_m3u_to_jellyfin(client, user_id, m3u_path, playlist_name,
                           is_public=False, log=print, mode="smart",
                           sync_state_prev=None, sync_state_out=None):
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
        if sync_state_out is not None: sync_state_out[playlist_name] = list(ids)
        return

    pl_id = existing["Id"]
    current_ids = [it["Id"] for it in client.get_playlist_items(pl_id, user_id)]
    if not current_ids:
        log(f"  ℹ '{playlist_name}' existiert leer — wird befüllt")

    final_ids, added, removed, manual = _merge_ids(current_ids, ids, sync_state_prev, mode)
    if final_ids == current_ids:
        log(f"  ✓ '{playlist_name}': unverändert ({len(current_ids)}, {manual} manuell)")
    else:
        client.update_playlist(pl_id, name=playlist_name, ids=final_ids, is_public=is_public)
        extra = f", {manual} manuell erhalten" if manual else ""
        log(f"  ✓ '{playlist_name}': +{added}/-{removed} "
            f"(mode={mode}{extra}, jetzt {len(final_ids)})")
    if sync_state_out is not None:
        if mode == "append_only":
            prev = sync_state_prev or []
            sync_state_out[playlist_name] = list(set(prev) | set(ids))
        else:
            sync_state_out[playlist_name] = list(ids)

# ============================================================
# Config
# ============================================================
def new_source(service, type_, label, url="", account="default",
               auto=False, from_profile=None):
    return {
        "id": str(uuid.uuid4())[:8], "service": service, "type": type_,
        "label": label, "url": url, "account": account, "active": True,
        "auto": auto, "from_profile": from_profile,
        "last_tracks": [], "all_seen_tracks": [],
    }

class Config:
    def __init__(self):
        self.data = {
            "users": {},
            "settings": {
                "music_root": str(DATA_DIR / "library"),
                "jellyfin_url": "", "jellyfin_api_key": "",
                "on_track_removed_file": "keep_file",
                "on_track_removed_from_local_playlist": True,
                "on_track_removed_from_jellyfin_playlist": True,
                "manual_file_action": "keep",
                "scan_after_download": True,
                "jellyfin_after_scan": True,
                "scan_timeout": 300,
                "default_format": "mp3",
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
        # Fallback: alter playlist_root → music_root
        if not s.get("music_root"):
            s["music_root"] = str(DATA_DIR / "library")
        s.pop("playlist_root", None)
        # 1:1 Jellyfin
        old_map = s.pop("jellyfin_user_map", {})
        for uname, u in self.data.get("users", {}).items():
            u.setdefault("jellyfin_user", old_map.get(uname, uname))
            u.setdefault("jellyfin_sync_state", {})
            u.setdefault("sources", [])

    def save(self):
        try: CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e: print(f"Warnung: {e}")

    @property
    def users(self): return self.data["users"]
    @property
    def settings(self): return self.data["settings"]
    def get_user(self, name): return self.users.get(name)

    def add_user(self, name, jellyfin_user=None):
        if name not in self.users:
            self.users[name] = {
                "name": name,
                "jellyfin_user": jellyfin_user if jellyfin_user is not None else name,
                "accounts": {"spotify": [], "apple": []},
                "sources": [],
                "jellyfin_sync_state": {},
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
                   account="default", auto=False, from_profile=None):
        u = self.add_user(user)
        for s in u["sources"]:
            if s["service"] == service and s["type"] == type_ and s["url"] == url:
                return s
        src = new_source(service, type_, label, url, account, auto, from_profile)
        u["sources"].append(src)
        self.save()
        return src

    def music_root(self): return Path(self.settings["music_root"])
    def user_dir(self, user): return self.music_root() / user
    def songs_dir(self, user): return self.user_dir(user) / "songs"
    def playlists_dir(self, user): return self.user_dir(user) / "playlists"
    def state_file(self, user): return self.user_dir(user) / "state.json"

# ============================================================
# Live State
# ============================================================
def compute_user_state(cfg, user_name, log=print):
    """Berechnet Live-Status: pro Playlist + User-weite local_only.

    Returns dict:
      {
        "last_sync": ts,
        "playlists": {
          source_id: {
            "label", "service", "type", "status", "error",
            "in_source": int, "loaded": int,
            "missing": [{"title", "artist"}],
            "removed_from_source": [{"title", "path"}],
          }
        },
        "local_only": [{"title", "path"}],
      }
    """
    u = cfg.get_user(user_name)
    if not u: return {"last_sync": 0, "playlists": {}, "local_only": []}

    songs_dir = cfg.songs_dir(user_name)
    all_files = {}  # normalized "artist - title" → Path
    for f in scan_audio(songs_dir):
        artist, _, _, title = extract_meta(f)
        all_files[normalize(f"{artist} - {title}")] = f

    state = {"last_sync": time.time(), "playlists": {}, "local_only": []}
    in_any_source = set()

    for src in u["sources"]:
        if src["type"] == "profile" or not src.get("active", True): continue
        # Track-Liste holen
        titles = None; err = None
        if src["service"] == "spotify":
            ck = cfg.account_value(user_name, "spotify", src["account"])
            titles, err = list_tracks_spotdl(src["url"], ck)
        elif src["service"] == "apple":
            err = "Apple: kein Listing ohne Token"
        else:
            titles, err = list_tracks_ytdlp(src["url"])

        if titles is None:
            state["playlists"][src["id"]] = {
                "label": src["label"], "service": src["service"],
                "type": src["type"], "status": "error",
                "error": err or "unbekannt",
                "in_source": 0, "loaded": 0,
                "missing": [], "removed_from_source": [],
            }
            continue

        # Diff
        old = set(src.get("last_tracks", []))
        new = set(titles)
        removed = list(old - new)

        # Update source tracks
        src["last_tracks"] = list(titles)
        all_seen = set(src.get("all_seen_tracks", []))
        all_seen |= new | old
        src["all_seen_tracks"] = list(all_seen)

        # Matching: Track in Datei vorhanden?
        loaded = 0; missing = []
        for t in titles:
            if normalize(t) in all_files:
                loaded += 1
                in_any_source.add(normalize(t))
            else:
                missing.append({"title": t, "artist": ""})

        removed_still_local = []
        for t in removed:
            if normalize(t) in all_files:
                f = all_files[normalize(t)]
                removed_still_local.append({"title": t, "path": str(f)})

        status = "ok" if not missing else "partial"
        state["playlists"][src["id"]] = {
            "label": src["label"], "service": src["service"],
            "type": src["type"], "status": status, "error": None,
            "in_source": len(titles), "loaded": loaded,
            "missing": missing,
            "removed_from_source": removed_still_local,
        }

    # local_only: Files die in keiner Source sind
    all_removed_set = set()
    for pl in state["playlists"].values():
        for t in pl.get("removed_from_source", []):
            all_removed_set.add(normalize(t["title"]))
    for key, path in all_files.items():
        if key not in in_any_source and key not in all_removed_set:
            state["local_only"].append({"title": path.stem, "path": str(path)})

    # Persist
    try:
        cfg.state_file(user_name).parent.mkdir(parents=True, exist_ok=True)
        cfg.state_file(user_name).write_text(json.dumps(state, indent=2), "utf-8")
        cfg.save()
    except Exception as e:
        log(f"⚠ State konnte nicht gespeichert werden: {e}")
    return state

def load_user_state(cfg, user_name):
    p = cfg.state_file(user_name)
    if not p.exists(): return None
    try: return json.loads(p.read_text("utf-8"))
    except Exception: return None

# ============================================================
# Setup
# ============================================================
def needs_setup(cfg):
    return (not cfg.users or not cfg.settings.get("music_root")
            or not Path(cfg.settings["music_root"]).exists())

def _install_tools():
    print("  Prüfe Abhängigkeiten…")
    apt_packages = []
    if not _has_tkinter(): apt_packages.append("python3-tk")
    if not which("ffmpeg"): apt_packages.append("ffmpeg")
    if apt_packages:
        print(f"  → apt-get install: {' '.join(apt_packages)}")
        if _apt_install(*apt_packages): print("  ✓ installiert")
        else: print("  ⚠ apt fehlgeschlagen — bitte manuell installieren")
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

def first_run_setup(cfg):
    print("=" * 64)
    print(f"  {APP_NAME} {VERSION} — Ersteinrichtung")
    print("=" * 64); print()

    print("→ Schritt 1/5: Tools installieren")
    _install_tools(); print()

    print("→ Schritt 2/5: Jellyfin (optional)")
    jf_users = []
    if _ask_yn("Jellyfin-Server vorhanden und nutzen?", "j"):
        jf_url = _ask("Server-URL", "http://localhost:8096")
        jf_key = _ask("API-Key", "")
        if jf_url and jf_key:
            try:
                client = JellyfinClient(jf_url, jf_key)
                users = client.list_users()
                jf_users = [u["Name"] for u in users]
                cfg.settings["jellyfin_url"] = jf_url
                cfg.settings["jellyfin_api_key"] = jf_key
                print(f"  ✓ Verbunden — {len(jf_users)} Benutzer: {', '.join(jf_users[:8])}")
                # Bestehende Playlists
                if jf_users:
                    try:
                        jf_u = client.find_user(jf_users[0])
                        if jf_u:
                            pls = client.list_playlists(jf_u["Id"])
                            print(f"  ℹ {len(pls)} bestehende Jellyfin-Playlist(s)")
                            for pl in pls[:10]:
                                print(f"    - {pl['Name']}")
                    except Exception: pass
            except Exception as e:
                print(f"  ⚠ {e}")
                if not _ask_yn("Trotzdem speichern?", "n"):
                    cfg.settings["jellyfin_url"] = ""
                    cfg.settings["jellyfin_api_key"] = ""
    else:
        print("  ℹ Nur lokale Nutzung")
    print()

    print("→ Schritt 3/5: Musikordner")
    default_music = str(HOME / "Music" / APP_NAME)
    music_root = _ask("Musikordner", default_music)
    try: Path(music_root).mkdir(parents=True, exist_ok=True)
    except Exception as e: print(f"  ⚠ {e}")
    cfg.settings["music_root"] = music_root
    print(f"  ✓ {music_root}")
    print(f"  ℹ Struktur: <user>/songs/, <user>/playlists/")
    print()

    print("→ Schritt 4/5: Erster Nutzer")
    sys_user = os.environ.get("USER", "user")
    uname = _ask("Name", sys_user).strip() or sys_user
    jf_match = uname if uname in jf_users else None
    if jf_users and not jf_match:
        print(f"  Jellyfin-User: {', '.join(jf_users)}")
        jfu = _ask(f"Jellyfin-User für '{uname}'", uname)
        if jfu in jf_users: jf_match = jfu
    u = cfg.add_user(uname, jellyfin_user=jf_match or uname)
    print(f"  ✓ Nutzer '{uname}' angelegt")
    if jf_match: print(f"  ✓ Jellyfin-Verknüpfung: {uname} → {jf_match}")
    print()

    print("→ Schritt 5/5: Automatischer Sync (Cron)")
    print("  Empfohlen: täglich alle Quellen prüfen, laden, Jellyfin aktualisieren.")
    if _ask_yn("Cronjob einrichten?", "j"):
        hour = _ask("Stunde (0-23)", "4")
        minute = _ask("Minute (0-59)", "0")
        try:
            h, m = int(hour), int(minute)
            if not (0 <= h <= 23 and 0 <= m <= 59): raise ValueError()
            line = _build_cron_line(h, m)
            if _install_cron(line): print(f"  ✓ Cronjob: täglich um {h:02d}:{m:02d}")
            else: print("  ⚠ Konnte nicht installiert werden")
        except ValueError: print("  ⚠ Ungültige Zeit")
    else:
        print("  ℹ Übersprungen (in Einstellungen nachtragbar)")
    print()

    cfg.save()
    print("=" * 64)
    print(f"  ✓ Einrichtung abgeschlossen!")
    print("=" * 64); print()
    print(f"  Nächste Schritte:")
    print(f"    GUI starten: python3 {Path(__file__).name}")
    print(f"    → Quellen hinzufügen (Spotify/Apple/YouTube/SoundCloud)")
    print(f"    → Programm prüft + lädt + sortiert automatisch")
    print()

def _open_terminal_for_setup():
    script = os.path.abspath(__file__)
    for cmd in [
        ["gnome-terminal", "--wait", "--", sys.executable, script, "--setup"],
        ["konsole", "--hold", "-e", sys.executable, script, "--setup"],
        ["xfce4-terminal", "-x", sys.executable, script, "--setup"],
        ["xterm", "-e", f"{sys.executable} {script} --setup"],
    ]:
        if which(cmd[0]):
            try: subprocess.Popen(cmd); return True
            except Exception: continue
    return False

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
                if not t.token:
                    self._log(t, "ℹ Kein Apple-Token — Fallback auf yt-dlp")
                    self._run_ytdlp(t)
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
            t.error = f"Tool nicht gefunden: {cmd[0]}"; self._log(t, f"✗ {t.error}"); return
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
# Sync Logic
# ============================================================
def handle_removed_tracks(cfg, user_name, removed_tracks, log=print):
    if not removed_tracks: return
    file_action = cfg.settings.get("on_track_removed_file", "keep_file")
    local_pl = cfg.settings.get("on_track_removed_from_local_playlist", True)
    songs_dir = cfg.songs_dir(user_name)

    index = {}
    for f in scan_audio(songs_dir):
        artist, _, _, title = extract_meta(f)
        index[normalize(f"{artist} - {title}")] = f

    for tname in removed_tracks:
        hit = index.get(normalize(tname))
        if not hit:
            hit = next((f for f in scan_audio(songs_dir)
                        if normalize(f.stem) == normalize(tname)), None)
        if not hit: continue
        if file_action == "keep_file":
            log(f"  ℹ bleibt: {hit.name}")
        elif file_action == "move_removed":
            rd = songs_dir / "_removed"; rd.mkdir(exist_ok=True)
            try: shutil.move(str(hit), str(rd / hit.name)); log(f"  → _removed/: {hit.name}")
            except Exception as e: log(f"  ✗ {e}")
        elif file_action == "delete":
            try: hit.unlink(); log(f"  🗑 {hit.name}")
            except Exception as e: log(f"  ✗ {e}")

def handle_manual_files(cfg, user_name, log=print):
    """Taggt manuelle Files mit [VAULTUNE:manual]."""
    songs_dir = cfg.songs_dir(user_name)
    if not songs_dir.exists(): return
    manual = [f for f in scan_audio(songs_dir) if read_vaultune_tag(f) is None]
    if not manual: return
    action = cfg.settings.get("manual_file_action", "keep")
    log(f"ℹ {len(manual)} manuelle Datei(en)")
    if action == "keep" or action == "ask":
        for f in manual: write_vaultune_tag(f, "manual")
        log(f"✓ {len(manual)} als manuell getaggt")
    elif action == "delete":
        for f in manual:
            try: f.unlink()
            except Exception: pass
        log(f"🗑 {len(manual)} gelöscht")
    elif action == "move_removed":
        rd = songs_dir / "_removed"; rd.mkdir(exist_ok=True)
        for f in manual:
            try: shutil.move(str(f), str(rd / f.name))
            except Exception: pass
        log(f"→ {len(manual)} nach _removed/")

def sync_user(cfg, user_name, log=print):
    """Vollständiger Sync: Discover → Download → Sort → M3U8 → State → Jellyfin."""
    u = cfg.get_user(user_name)
    if not u: log(f"✗ Nutzer '{user_name}' nicht gefunden."); return

    songs_dir = cfg.songs_dir(user_name)
    playlists_dir = cfg.playlists_dir(user_name)
    songs_dir.mkdir(parents=True, exist_ok=True)
    playlists_dir.mkdir(parents=True, exist_ok=True)

    # 1) Profile discovery
    for src in u["sources"]:
        if src["type"] == "profile" and src.get("active", True):
            log(f"→ Profil '{src['label']}' scannen…")
            discover_profile(cfg, user_name, src["id"], log)

    # 2) Downloads + Einsortieren
    for src in u["sources"]:
        if src["type"] == "profile" or not src.get("active", True): continue
        log(f"→ Quelle: {src['label']} ({src['service']})")
        task = Task(
            user=user_name, service=src["service"],
            kind="mediathek" if src["type"] == "mediathek" else "playlist",
            name=src["label"], url=src["url"], account_label=src["account"],
            fmt="aac" if src["service"] == "apple" else cfg.settings.get("default_format", "mp3"),
        )
        mgr = DownloadManager(cfg,
            on_log=lambda t, l: log(f"[{t.name}] {l}"),
            on_done=lambda t: log(f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})"))
        mgr.add_task(task); mgr.wait_all()

        # Dateien einsortieren (Picard-Naming in songs_dir)
        new_files = []
        if task.out_dir.exists():
            for f in scan_audio(task.out_dir):
                dest = picard_naming_path(f, songs_dir, user_name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    # Existiert schon — überspringen (User hat es schon)
                    try: f.unlink()
                    except Exception: pass
                    new_files.append(dest)
                    continue
                try:
                    shutil.move(str(f), str(dest))
                    write_vaultune_tag(dest, "vaultune")
                    new_files.append(dest)
                except Exception as e: log(f"✗ {e}")
            # Job-Ordner aufräumen
            try: shutil.rmtree(task.out_dir)
            except Exception: pass

        # M3U8 im playlists_dir schreiben
        if new_files:
            safe_name = sanitize(src["label"])
            m3u_path = playlists_dir / f"{safe_name}.m3u8"
            write_m3u8(new_files, m3u_path, base=playlists_dir)
            log(f"✓ Playlist: {safe_name}.m3u8 ({len(new_files)} Tracks)")

    # 3) Manuelle Files taggen
    handle_manual_files(cfg, user_name, log)

    # 4) State berechnen
    log("→ Berechne Live-Status…")
    state = compute_user_state(cfg, user_name, log)
    total_pl = len(state["playlists"])
    total_missing = sum(len(pl["missing"]) for pl in state["playlists"].values())
    log(f"✓ State: {total_pl} Playlist(s), {total_missing} fehlend, "
        f"{len(state['local_only'])} nur lokal")

    # 5) Jellyfin-Sync (falls konfiguriert)
    if cfg.settings.get("jellyfin_url") and cfg.settings.get("jellyfin_api_key") \
       and cfg.settings.get("jellyfin_after_scan", True):
        log("→ Jellyfin-Scan + Sync…")
        jellyfin_sync_user(cfg, user_name, log, scan_first=True)

def discover_profile(cfg, user_name, source_id, log=print):
    u = cfg.get_user(user_name)
    if not u: return 0
    src = next((s for s in u["sources"] if s["id"] == source_id), None)
    if not src or src["type"] != "profile": return 0
    result, err = fetch_profile_playlists(src["service"], src["url"])
    if result is None:
        log(f"⚠ Profil '{src['label']}': {err}"); return 0
    if not result:
        log(f"ℹ Keine öffentlichen Playlists für '{src['label']}'"); return 0
    added = 0
    for name, url in result:
        if any(s["url"] == url for s in u["sources"]): continue
        new_src = new_source(src["service"], "playlist", name, url,
                             src["account"], auto=True, from_profile=source_id)
        u["sources"].append(new_src)
        added += 1
    if added: cfg.save()
    log(f"✓ {added} Playlist(s) aus '{src['label']}' erkannt")
    return added

def fetch_profile_playlists(service, url):
    if service == "spotify":
        m = re.search(r"/user/([^/?#]+)", url)
        if not m: return None, "Profil-URL ungültig (erwartet: .../user/NAME)"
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
                # Name aus og:title
                name = f"Playlist-{pid}"
                try:
                    req2 = urllib.request.Request(purl,
                                                  headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req2, timeout=10) as r2:
                        h2 = r2.read().decode("utf-8", errors="replace")
                    mm = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', h2)
                    if mm: name = mm.group(1)
                except Exception: pass
                out.append((name, purl))
            return out, None
        except Exception as e: return None, str(e)
    return [], None  # YouTube/SoundCloud: nicht via Profil

# ============================================================
# Jellyfin Sync
# ============================================================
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

def jellyfin_sync_user(cfg, vaultune_user, log=print, scan_first=True, timeout=None):
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key:
        log("✗ Jellyfin nicht konfiguriert."); return
    u = cfg.get_user(vaultune_user)
    if not u: log(f"✗ Nutzer '{vaultune_user}' fehlt."); return
    jf_name = u.get("jellyfin_user") or vaultune_user
    try:
        client = JellyfinClient(url, key)
        if scan_first:
            JellyfinScanService(client, log).scan_and_wait(
                timeout=timeout or int(cfg.settings.get("scan_timeout", 300)))
        jf_user = client.find_user(jf_name)
        if not jf_user:
            log(f"✗ Jellyfin-User '{jf_name}' nicht gefunden."); return
        user_id = jf_user["Id"]
        play_dir = cfg.playlists_dir(vaultune_user)
        if not play_dir.exists():
            log(f"ℹ Kein Playlist-Ordner."); return
        sync_state = u.get("jellyfin_sync_state") or {}
        new_state = {}
        keep_removed = cfg.settings.get("on_track_removed_from_jellyfin_playlist", True)
        mode = "smart" if keep_removed else "append_only"
        for m3u in sorted(play_dir.glob("*.m3u8")):
            pl_name = m3u.stem
            prev = sync_state.get(pl_name, [])
            log(f"→ Jellyfin: '{pl_name}' (mode={mode})")
            import_m3u_to_jellyfin(client, user_id, m3u, pl_name,
                                   is_public=False, log=log, mode=mode,
                                   sync_state_prev=prev, sync_state_out=new_state)
        u["jellyfin_sync_state"] = new_state
        cfg.save()
    except Exception as e:
        log(f"✗ Jellyfin: {e}")

def preview_jellyfin(cfg, vaultune_user, log=print):
    url = cfg.settings.get("jellyfin_url", "")
    key = cfg.settings.get("jellyfin_api_key", "")
    if not url or not key: log("✗ Jellyfin nicht konfiguriert."); return
    u = cfg.get_user(vaultune_user)
    if not u: return
    jf_name = u.get("jellyfin_user") or vaultune_user
    play_dir = cfg.playlists_dir(vaultune_user)
    if not play_dir.exists(): log("ℹ Kein Playlist-Ordner."); return
    m3us = sorted(play_dir.glob("*.m3u8"))
    if not m3us: log("ℹ Keine Playlists."); return
    try:
        client = JellyfinClient(url, key)
        jf_user = client.find_user(jf_name)
        if not jf_user: log(f"✗ Jellyfin-User '{jf_name}' nicht gefunden."); return
        user_id = jf_user["Id"]
        sync_state = u.get("jellyfin_sync_state") or {}
        mode = "smart" if cfg.settings.get("on_track_removed_from_jellyfin_playlist", True) else "append_only"
        lib = client.library_audio_paths(user_id)
        index = _build_index(lib)
        log(f"Vorschau — Jellyfin '{jf_name}', Modus: {mode}"); log("")
        for m3u in m3us:
            pl_name = m3u.stem
            ids = [h for line in _read_m3u(m3u) if (h := _find_match(line, index))]
            existing = client.find_playlist(user_id, pl_name)
            if not existing:
                log(f"  '{pl_name}': NEU ({len(ids)} Tracks)"); continue
            current_ids = [it["Id"] for it in client.get_playlist_items(existing["Id"], user_id)]
            prev = sync_state.get(pl_name, [])
            final_ids, added, removed, manual = _merge_ids(current_ids, ids, prev, mode)
            if final_ids == current_ids:
                log(f"  '{pl_name}': unverändert ({len(current_ids)}, {manual} manuell)")
            else:
                extra = f", {manual} manuell" if manual else ""
                log(f"  '{pl_name}': +{added}/-{removed} ({len(current_ids)}→{len(final_ids)}{extra})")
        # Playlists ohne Vaultune-Quelle
        vaultune_names = {m.stem.lower() for m in m3us}
        orphans = [pl["Name"] for pl in client.list_playlists(user_id)
                   if pl["Name"].lower() not in vaultune_names]
        if orphans:
            log(f"\nℹ {len(orphans)} Jellyfin-Playlist(s) ohne Vaultune-Quelle (werden nicht angefasst):")
            for n in orphans[:10]: log(f"    - {n}")
    except Exception as e:
        log(f"✗ {e}")

# ============================================================
# GUI
# ============================================================
def run_gui():
    if not _has_tkinter():
        if which("apt-get"):
            print("ℹ Installiere python3-tk…")
            _apt_install("python3-tk")
        if not _has_tkinter():
            print("✗ Tkinter nicht verfügbar."); return 1
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog
    except Exception as e:
        print(f"✗ Tkinter: {e}"); return 1

    cfg = Config()
    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION}")
    root.geometry("1240x820")
    root.configure(bg=BG_MAIN)

    s = ttk.Style()
    try: s.theme_use("clam")
    except tk.TclError: pass
    s.configure(".", font=("Segoe UI", 9), background=BG_MAIN)
    s.configure("TFrame", background=BG_MAIN); s.configure("TLabel", background=BG_MAIN)
    s.configure("TButton", padding=(10, 6))
    s.configure("Accent.TButton", font=("Segoe UI", 10, "bold"),
                background=ACCENT, foreground="white")
    s.map("Accent.TButton", background=[("active", "#0F766E")])
    s.configure("H1.TLabel", font=("Segoe UI", 18, "bold"))
    s.configure("Bold.TLabel", font=("Segoe UI", 9, "bold"))
    s.configure("Muted.TLabel", foreground=TEXT_MUTED)
    s.configure("Treeview", rowheight=30)

    # Sidebar
    side = tk.Frame(root, bg=BG_SIDE, width=210)
    side.pack(side="left", fill="y"); side.pack_propagate(False)
    tk.Label(side, text="🎵", bg=BG_SIDE, fg="#2DD4BF",
             font=("Segoe UI Emoji", 22)).pack(pady=(20, 4))
    tk.Label(side, text=APP_NAME, bg=BG_SIDE, fg="#FFFFFF",
             font=("Segoe UI", 14, "bold")).pack()
    tk.Label(side, text=f"v{VERSION}", bg=BG_SIDE, fg="#64748B",
             font=("Segoe UI", 8)).pack(pady=(2, 20))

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

    for k, i, l in [("overview", "🏠", "Übersicht"), ("sources", "🔗", "Quellen"),
                    ("jellyfin", "🎬", "Jellyfin"), ("settings", "⚙", "Einstellungen")]:
        nav_btn(k, i, l)

    active_user = {"name": list(cfg.users.keys())[0] if cfg.users else None}

    def _append_log(w, msg):
        w.configure(state="normal"); w.insert("end", msg + "\n"); w.see("end"); w.configure(state="disabled")

    # ============ ÜBERSICHT TAB ============
    f_ov = ttk.Frame(content, padding=24); views["overview"] = f_ov
    ttk.Label(f_ov, text="Übersicht", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_ov, text="Live-Status aller Playlists und Quellen.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    ov_top = ttk.Frame(f_ov); ov_top.pack(fill="x", pady=(0, 12))
    ttk.Label(ov_top, text="Nutzer:").pack(side="left")
    ov_user_var = tk.StringVar()
    ov_user_cb = ttk.Combobox(ov_top, textvariable=ov_user_var, state="readonly", width=20)
    ov_user_cb.pack(side="left", padx=(6, 16))
    ov_status_lbl = ttk.Label(ov_top, text="", style="Muted.TLabel")
    ov_status_lbl.pack(side="left", padx=(0, 16))
    btn_update = ttk.Button(ov_top, text="🔄 Jetzt aktualisieren", style="Accent.TButton")
    btn_update.pack(side="right")

    ov_tree = ttk.Treeview(f_ov, columns=("label", "service", "in_source", "loaded",
                                          "missing", "removed", "status"),
                           show="headings", selectmode="browse", height=10)
    for c, h, w in [("label", "Playlist", 220), ("service", "Quelle", 90),
                    ("in_source", "In Source", 90), ("loaded", "Geladen", 90),
                    ("missing", "Fehlend", 90), ("removed", "Entfernt", 90),
                    ("status", "Status", 140)]:
        ov_tree.heading(c, text=h); ov_tree.column(c, width=w, anchor="w")
    ov_tree.pack(fill="both", expand=True)

    # Legende
    leg = ttk.Frame(f_ov); leg.pack(fill="x", pady=(8, 0))
    ttk.Label(leg, text="Legende:", style="Bold.TLabel").pack(side="left")
    ttk.Label(leg, text="✓ = alles geladen", style="Muted.TLabel").pack(side="left", padx=(8, 16))
    ttk.Label(leg, text="⚠ N fehlend = nicht ladbar", style="Muted.TLabel").pack(side="left", padx=(0, 16))
    ttk.Label(leg, text="📁 N lokal = nur lokal", style="Muted.TLabel").pack(side="left", padx=(0, 16))

    # Local-only Panel
    lo_frame = ttk.LabelFrame(f_ov, text="Nur lokal vorhanden (nicht in Quellen)", padding=8)
    lo_frame.pack(fill="x", pady=(12, 8))
    lo_count = ttk.Label(lo_frame, text="0 Dateien", style="Bold.TLabel")
    lo_count.pack(anchor="w")
    lo_tree = ttk.Treeview(lo_frame, columns=("title", "path"), show="headings", height=4)
    lo_tree.heading("title", text="Titel"); lo_tree.column("title", width=300)
    lo_tree.heading("path", text="Pfad"); lo_tree.column("path", width=500)
    lo_tree.pack(fill="x")

    ov_log = tk.Text(f_ov, height=8, font=("Consolas", 9),
                     bg="#0F172A", fg="#E2E8F0", state="disabled")
    ov_log.pack(fill="both", expand=True, pady=(8, 0))

    def ov_log_append(msg): root.after(0, lambda: _append_log(ov_log, msg))

    def refresh_overview():
        u_name = active_user["name"]
        names = list(cfg.users.keys())
        ov_user_cb["values"] = names
        if names and u_name not in names: u_name = names[0]; ov_user_var.set(u_name)
        elif u_name: ov_user_var.set(u_name)
        ov_tree.delete(*ov_tree.get_children())
        lo_tree.delete(*lo_tree.get_children())
        if not u_name:
            ov_status_lbl.config(text="Kein Nutzer aktiv")
            lo_count.config(text="0 Dateien")
            return
        state = load_user_state(cfg, u_name)
        if not state:
            ov_status_lbl.config(text="Noch kein Sync — klicke 'Jetzt aktualisieren'")
            return
        ts = state.get("last_sync", 0)
        age = int(time.time() - ts) if ts else 0
        if age < 60: age_s = "gerade eben"
        elif age < 3600: age_s = f"vor {age//60} Min"
        elif age < 86400: age_s = f"vor {age//3600} Std"
        else: age_s = f"vor {age//86400} Tag(en)"
        ov_status_lbl.config(text=f"Letzter Sync: {age_s}")

        for sid, pl in state.get("playlists", {}).items():
            n_missing = len(pl.get("missing", []))
            n_removed = len(pl.get("removed_from_source", []))
            in_source = pl.get("in_source", 0)
            loaded = pl.get("loaded", 0)
            if pl.get("status") == "error":
                status = f"⚠ {pl.get('error', '?')[:30]}"
            elif n_missing == 0:
                status = "✓ aktuell"
            else:
                status = f"⚠ {n_missing} fehlend"
            ov_tree.insert("", "end", iid=sid,
                values=(pl["label"], SERVICES.get(pl["service"], {}).get("label", pl["service"]),
                        in_source, loaded, n_missing, n_removed, status))

        local_only = state.get("local_only", [])
        lo_count.config(text=f"{len(local_only)} Datei(en)")
        for i, item in enumerate(local_only[:200]):
            lo_tree.insert("", "end", iid=f"lo_{i}",
                           values=(item["title"], item["path"]))

    def show_playlist_details(_e=None):
        sel = ov_tree.selection()
        if not sel: return
        sid = sel[0]
        u_name = active_user["name"]
        state = load_user_state(cfg, u_name)
        if not state: return
        pl = state.get("playlists", {}).get(sid)
        if not pl: return
        dlg = tk.Toplevel(root)
        dlg.title(f"Details — {pl['label']}")
        dlg.geometry("700x500")
        dlg.configure(bg=BG_MAIN)
        nb2 = ttk.Notebook(dlg); nb2.pack(fill="both", expand=True, padx=10, pady=10)
        # Fehlend
        t1 = ttk.Frame(nb2, padding=10); nb2.add(t1, text=f"Fehlend ({len(pl['missing'])})")
        tr1 = ttk.Treeview(t1, columns=("title",), show="headings")
        tr1.heading("title", text="Titel"); tr1.column("title", width=600)
        tr1.pack(fill="both", expand=True)
        for m in pl["missing"]:
            tr1.insert("", "end", values=(m.get("title", ""),))
        # Entfernt
        t2 = ttk.Frame(nb2, padding=10); nb2.add(t2, text=f"Entfernt ({len(pl['removed_from_source'])})")
        tr2 = ttk.Treeview(t2, columns=("title", "path"), show="headings")
        tr2.heading("title", text="Titel"); tr2.column("title", width=300)
        tr2.heading("path", text="Pfad"); tr2.column("path", width=400)
        tr2.pack(fill="both", expand=True)
        for m in pl["removed_from_source"]:
            tr2.insert("", "end", values=(m.get("title", ""), m.get("path", "")))
        ttk.Button(dlg, text="Schließen", command=dlg.destroy).pack(pady=10)

    ov_tree.bind("<Double-Button-1>", show_playlist_details)
    ov_tree.bind("<<TreeviewSelect>>", lambda e: None)

    def ov_user_changed(_e=None):
        active_user["name"] = ov_user_var.get()
        refresh_overview()
        refresh_sources()

    ov_user_cb.bind("<<ComboboxSelected>>", ov_user_changed)

    def do_update():
        u_name = ov_user_var.get() or active_user["name"]
        if not u_name:
            messagebox.showerror("Fehler", "Kein Nutzer aktiv."); return
        btn_update.configure(state="disabled", text="⏳ Läuft…")
        ov_log_append(f"▶ Sync gestartet für '{u_name}'")
        def worker():
            try:
                sync_user(cfg, u_name, ov_log_append)
                ov_log_append("✓ Fertig")
                root.after(0, refresh_overview)
            except Exception as e:
                ov_log_append(f"✗ Fehler: {e}")
            finally:
                root.after(0, lambda: btn_update.configure(state="normal",
                                                           text="🔄 Jetzt aktualisieren"))
        threading.Thread(target=worker, daemon=True).start()
    btn_update.configure(command=do_update)

    # ============ QUELLEN TAB ============
    f_src = ttk.Frame(content, padding=24); views["sources"] = f_src
    ttk.Label(f_src, text="Quellen", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_src, text="Playlists, Profile und Mediatheken.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    src_user_lbl = ttk.Label(f_src, text="", style="Bold.TLabel")
    src_user_lbl.pack(anchor="w", pady=(0, 12))

    src_actions = ttk.Frame(f_src); src_actions.pack(fill="x", pady=(0, 12))
    ttk.Button(src_actions, text="➕ Playlist",
               command=lambda: add_source_dialog("playlist")).pack(side="left")
    ttk.Button(src_actions, text="➕ Profil",
               command=lambda: add_source_dialog("profile")).pack(side="left", padx=(6, 0))
    ttk.Button(src_actions, text="➕ Mediathek",
               command=lambda: add_source_dialog("mediathek")).pack(side="left", padx=(6, 0))
    ttk.Button(src_actions, text="⚙ Accounts",
               command=lambda: accounts_dialog()).pack(side="left", padx=(12, 0))

    cols = ("active", "service", "type", "label", "account", "status")
    src_tree = ttk.Treeview(f_src, columns=cols, show="headings", selectmode="browse")
    for c, h, w in [("active", "", 30), ("service", "Service", 110),
                    ("type", "Typ", 100), ("label", "Name", 320),
                    ("account", "Account", 90), ("status", "Status", 100)]:
        src_tree.heading(c, text=h); src_tree.column(c, width=w, anchor="w")
    src_tree.pack(fill="both", expand=True)

    src_footer = ttk.Frame(f_src); src_footer.pack(fill="x", pady=(8, 0))
    ttk.Button(src_footer, text="☑/☐ Aktivieren",
               command=lambda: toggle_source()).pack(side="left")
    ttk.Button(src_footer, text="🗑 Entfernen",
               command=lambda: remove_source()).pack(side="left", padx=(6, 0))

    def refresh_sources(*_):
        u_name = active_user["name"]
        src_user_lbl.config(text=f"Nutzer: {u_name or '—'}")
        src_tree.delete(*src_tree.get_children())
        u = cfg.get_user(u_name)
        if not u: return
        for src in u.get("sources", []):
            svc = SERVICES.get(src["service"], {})
            icon = svc.get("icon", "🎵")
            typ = {"playlist": "Playlist", "profile": "Profil",
                   "mediathek": "Mediathek"}.get(src["type"], src["type"])
            status = "🔒 auto" if src.get("auto") else "🔗 manuell"
            src_tree.insert("", "end", iid=src["id"],
                values=("☑" if src.get("active", True) else "☐",
                        f"{icon} {svc.get('label', src['service'])}",
                        typ, src["label"], src["account"], status))

    def _sel_source():
        sel = src_tree.selection()
        if not sel: return None
        u = cfg.get_user(active_user["name"])
        if not u: return None
        return next((s for s in u["sources"] if s["id"] == sel[0]), None)

    def toggle_source():
        src = _sel_source()
        if not src: return
        src["active"] = not src.get("active", True)
        cfg.save(); refresh_sources()

    def remove_source():
        src = _sel_source()
        if not src: return
        if not messagebox.askyesno("Entfernen", f"'{src['label']}' entfernen?"): return
        u = cfg.get_user(active_user["name"])
        u["sources"] = [s for s in u["sources"] if s["id"] != src["id"]]
        cfg.save(); refresh_sources()

    def add_source_dialog(type_):
        u_name = active_user["name"]
        if not u_name: messagebox.showinfo("Info", "Kein Nutzer aktiv."); return
        u = cfg.get_user(u_name)
        if type_ == "mediathek":
            svc = simpledialog.askstring("Mediathek",
                f"Service ({'/'.join(SERVICES.keys())}):", initialvalue="spotify")
            if not svc or svc not in SERVICES: return
            accs = u["accounts"].get(svc, [])
            if not accs and SERVICES[svc]["cred_kind"]:
                messagebox.showinfo("Account fehlt",
                    f"Bitte zuerst Account für {svc} über '⚙ Accounts' anlegen.")
                return
            account = accs[0]["label"] if accs else "default"
            cfg.add_source(u_name, svc, "mediathek", f"Mediathek-{svc}", "", account)
        elif type_ == "profile":
            url = simpledialog.askstring("Profil-URL",
                "Profil-URL (z.B. https://open.spotify.com/user/NAME):")
            if not url: return
            svc = detect_service(url)
            if not svc: messagebox.showerror("Fehler", "Service nicht erkannt."); return
            accs = u["accounts"].get(svc, [])
            account = accs[0]["label"] if accs else "default"
            label = simpledialog.askstring("Name", "Anzeigename:",
                                           initialvalue=f"{svc.title()} Profil")
            if not label: label = f"{svc.title()} Profil"
            src = cfg.add_source(u_name, svc, "profile", label, url, account)
            def worker():
                root.after(0, lambda: _append_log(ov_log, f"→ Profil '{label}' scannen…"))
                discover_profile(cfg, u_name, src["id"],
                    lambda m: root.after(0, lambda: _append_log(ov_log, m)))
                root.after(0, refresh_sources)
            threading.Thread(target=worker, daemon=True).start()
        elif type_ == "playlist":
            url = simpledialog.askstring("Playlist-URL", "URL:")
            if not url: return
            svc = detect_service(url)
            if not svc: messagebox.showerror("Fehler", "Service nicht erkannt."); return
            accs = u["accounts"].get(svc, [])
            account = accs[0]["label"] if accs else "default"
            label = simpledialog.askstring("Name", "Anzeigename:",
                                           initialvalue=f"{svc.title()}-Playlist")
            if not label: label = f"{svc.title()}-Playlist"
            cfg.add_source(u_name, svc, "playlist", label, url, account)
        refresh_sources()

    def accounts_dialog():
        u_name = active_user["name"]
        if not u_name: messagebox.showinfo("Info", "Kein Nutzer aktiv."); return
        u = cfg.get_user(u_name)
        dlg = tk.Toplevel(root)
        dlg.title(f"Accounts — {u_name}")
        dlg.geometry("700x500")
        dlg.configure(bg=BG_MAIN)
        nb2 = ttk.Notebook(dlg); nb2.pack(fill="both", expand=True, padx=10, pady=10)
        for svc in ("spotify", "apple"):
            tab = ttk.Frame(nb2, padding=10); nb2.add(tab, text=SERVICES[svc]["label"])
            tr = ttk.Treeview(tab, columns=("label", "mask"), show="headings", height=8)
            tr.heading("label", text="Label"); tr.column("label", width=150)
            tr.heading("mask", text=SERVICES[svc]["cred_kind"])
            tr.column("mask", width=350)
            tr.pack(fill="both", expand=True)
            def refresh():
                tr.delete(*tr.get_children())
                for acc in u["accounts"].get(svc, []):
                    v = acc.get("token" if svc == "apple" else "cookies", "")
                    tr.insert("", "end", iid=acc["label"],
                              values=(acc["label"], (v[:16] + "…") if v else ""))
            def add():
                label = simpledialog.askstring("Account", "Label:", parent=dlg)
                if not label: return
                value = simpledialog.askstring("Account",
                    f"{SERVICES[svc]['cred_kind']}:", parent=dlg,
                    show="*" if svc == "apple" else None)
                if not value: return
                cfg.add_account(u_name, svc, label, value); refresh()
            def rm():
                sel = tr.selection()
                if not sel: return
                if not messagebox.askyesno("Löschen",
                    f"Account '{sel[0]}' löschen?", parent=dlg): return
                u["accounts"][svc] = [a for a in u["accounts"].get(svc, [])
                                      if a["label"] != sel[0]]
                cfg.save(); refresh()
            bb = ttk.Frame(tab); bb.pack(fill="x", pady=(8, 0))
            ttk.Button(bb, text="➕", command=add).pack(side="left")
            ttk.Button(bb, text="🗑", command=rm).pack(side="left", padx=(6, 0))
            refresh()
        ttk.Button(dlg, text="Schließen", command=dlg.destroy).pack(pady=10)

    # ============ JELLYFIN TAB ============
    f_jf = ttk.Frame(content, padding=24); views["jellyfin"] = f_jf
    ttk.Label(f_jf, text="Jellyfin", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_jf, text="Server-Konfiguration und Playlist-Sync.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    jf_url_var = tk.StringVar(value=cfg.settings.get("jellyfin_url", ""))
    jf_key_var = tk.StringVar(value=cfg.settings.get("jellyfin_api_key", ""))
    row = ttk.Frame(f_jf); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Server-URL:", width=14).pack(side="left")
    ttk.Entry(row, textvariable=jf_url_var).pack(side="left", fill="x", expand=True)
    row = ttk.Frame(f_jf); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="API-Key:", width=14).pack(side="left")
    ttk.Entry(row, textvariable=jf_key_var, show="*").pack(side="left", fill="x", expand=True)

    jf_status = ttk.Label(f_jf, text="", style="Muted.TLabel")
    jf_status.pack(anchor="w", pady=(6, 0))

    def save_jellyfin():
        cfg.settings["jellyfin_url"] = jf_url_var.get().strip()
        cfg.settings["jellyfin_api_key"] = jf_key_var.get().strip()
        cfg.save(); messagebox.showinfo("Gespeichert", "Jellyfin-Konfiguration gespeichert.")

    def test_conn():
        url = jf_url_var.get().strip(); key = jf_key_var.get().strip()
        if not url or not key: messagebox.showinfo("Info", "Server + Key eingeben."); return
        try:
            c = JellyfinClient(url, key)
            users = c.list_users()
            names = [u["Name"] for u in users]
            jf_status.config(text=f"✓ Verbunden — {len(users)} User: {', '.join(names[:8])}")
        except Exception as e:
            jf_status.config(text=f"✗ {e}")

    jf_btn_row = ttk.Frame(f_jf); jf_btn_row.pack(fill="x", pady=(10, 12))
    ttk.Button(jf_btn_row, text="💾 Speichern", command=save_jellyfin).pack(side="left")
    ttk.Button(jf_btn_row, text="🔄 Verbindung testen", command=test_conn).pack(side="left", padx=(6, 0))

    jf_actions = ttk.LabelFrame(f_jf, text="Aktionen", padding=10); jf_actions.pack(fill="x", pady=(0, 12))
    jf_log = tk.Text(f_jf, height=10, font=("Consolas", 9),
                     bg="#0F172A", fg="#E2E8F0", state="disabled")
    jf_log.pack(fill="both", expand=True)
    def jf_log_append(msg): root.after(0, lambda: _append_log(jf_log, msg))

    def jf_scan():
        url = cfg.settings.get("jellyfin_url", ""); key = cfg.settings.get("jellyfin_api_key", "")
        if not url or not key: messagebox.showinfo("Info", "Zuerst speichern."); return
        def worker():
            try:
                c = JellyfinClient(url, key)
                JellyfinScanService(c, jf_log_append).scan_and_wait(
                    timeout=int(cfg.settings.get("scan_timeout", 300)))
            except Exception as e: jf_log_append(f"✗ {e}")
        threading.Thread(target=worker, daemon=True).start()

    def jf_preview():
        u_name = active_user["name"]
        if not u_name: messagebox.showinfo("Info", "Kein Nutzer aktiv."); return
        threading.Thread(target=lambda: preview_jellyfin(cfg, u_name, jf_log_append),
                         daemon=True).start()

    def jf_sync():
        u_name = active_user["name"]
        if not u_name: messagebox.showinfo("Info", "Kein Nutzer aktiv."); return
        threading.Thread(target=lambda: jellyfin_sync_user(cfg, u_name, jf_log_append, scan_first=True),
                         daemon=True).start()

    ttk.Button(jf_actions, text="🎬 Library-Scan starten", command=jf_scan).pack(side="left")
    ttk.Button(jf_actions, text="🔍 Was würde passieren?", command=jf_preview).pack(side="left", padx=(6, 0))
    ttk.Button(jf_actions, text="▶ Jellyfin-Sync starten",
               style="Accent.TButton", command=jf_sync).pack(side="left", padx=(6, 0))

    # ============ EINSTELLUNGEN TAB ============
    f_set = ttk.Frame(content, padding=24); views["settings"] = f_set
    ttk.Label(f_set, text="Einstellungen", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_set, text="Pfade, Verhalten und Cron.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))

    sub_nb = ttk.Notebook(f_set); sub_nb.pack(fill="both", expand=True)

    # Pfade
    tab_paths = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_paths, text="Ordner & Verhalten")
    ttk.Label(tab_paths, text="Musikordner", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    set_music_var = tk.StringVar(value=cfg.settings.get("music_root", ""))
    row = ttk.Frame(tab_paths); row.pack(fill="x", pady=(0, 6))
    ttk.Entry(row, textvariable=set_music_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3,
               command=lambda: set_music_var.set(filedialog.askdirectory() or set_music_var.get())).pack(side="left", padx=(4, 0))
    ttk.Label(tab_paths, text="Struktur: <user>/songs/<artist>/<album>/, <user>/playlists/",
              style="Muted.TLabel").pack(anchor="w", pady=(0, 12))

    ttk.Label(tab_paths, text="Verhalten", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    ttk.Label(tab_paths, text="Manuelle Dateien (nicht von Vaultune geladen):").pack(anchor="w")
    man_var = tk.StringVar(value=cfg.settings.get("manual_file_action", "keep"))
    ttk.Combobox(tab_paths, textvariable=man_var, state="readonly",
                 values=["keep", "move_removed", "delete", "ignore"]).pack(anchor="w", pady=(2, 8))
    ttk.Label(tab_paths, text="Entfernte Titel — Datei-Aktion:").pack(anchor="w")
    rem_var = tk.StringVar(value=cfg.settings.get("on_track_removed_file", "keep_file"))
    ttk.Combobox(tab_paths, textvariable=rem_var, state="readonly",
                 values=["keep_file", "move_removed", "delete"]).pack(anchor="w", pady=(2, 6))
    rem_local_var = tk.BooleanVar(value=cfg.settings.get("on_track_removed_from_local_playlist", True))
    rem_jf_var = tk.BooleanVar(value=cfg.settings.get("on_track_removed_from_jellyfin_playlist", True))
    ttk.Checkbutton(tab_paths, text="Auch aus lokaler Playlist (.m3u8) entfernen",
                    variable=rem_local_var).pack(anchor="w", pady=1)
    ttk.Checkbutton(tab_paths, text="Auch aus Jellyfin-Playlist entfernen "
                                    "(aus = append-only)", variable=rem_jf_var).pack(anchor="w", pady=(1, 8))
    ttk.Label(tab_paths, text="Scan-Timeout (Sekunden):").pack(anchor="w")
    st_var = tk.StringVar(value=str(cfg.settings.get("scan_timeout", 300)))
    ttk.Entry(tab_paths, textvariable=st_var, width=10).pack(anchor="w", pady=(2, 0))

    def save_settings():
        cfg.settings["music_root"] = set_music_var.get().strip()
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
    ttk.Label(cron_frame, text="Stunde:").pack(side="left")
    cron_h_var = tk.StringVar(value="4")
    ttk.Entry(cron_frame, textvariable=cron_h_var, width=4).pack(side="left", padx=(4, 12))
    ttk.Label(cron_frame, text="Minute:").pack(side="left")
    cron_m_var = tk.StringVar(value="0")
    ttk.Entry(cron_frame, textvariable=cron_m_var, width=4).pack(side="left", padx=(4, 12))
    ttk.Label(cron_frame, text="(täglich)").pack(side="left")
    def set_cron():
        try:
            h = int(cron_h_var.get()); m = int(cron_m_var.get())
            if not (0 <= h <= 23 and 0 <= m <= 59): raise ValueError()
        except ValueError:
            messagebox.showerror("Fehler", "Ungültige Zeit."); return
        line = _build_cron_line(h, m)
        if _install_cron(line):
            messagebox.showinfo("OK", f"Cronjob: {m} {h} * * *")
            cron_status_lbl.config(text=f"Aktuell: {line}")
        else: messagebox.showerror("Fehler", "Konnte nicht gesetzt werden.")
    def del_cron():
        if _remove_cron():
            messagebox.showinfo("OK", "Cronjob entfernt.")
            cron_status_lbl.config(text="Aktuell: nicht aktiv")
        else: messagebox.showerror("Fehler", "Konnte nicht entfernt werden.")
    btn_cron = ttk.Frame(tab_cron); btn_cron.pack(fill="x", pady=(4, 0))
    ttk.Button(btn_cron, text="Cronjob setzen", command=set_cron).pack(side="left")
    ttk.Button(btn_cron, text="Cronjob entfernen", command=del_cron).pack(side="left", padx=(6, 0))

    # Nutzer
    tab_usr = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_usr, text="Nutzer")
    ttk.Label(tab_usr, text="Vaultune-Nutzer", style="Bold.TLabel").pack(anchor="w", pady=(0, 6))
    usr_tree = ttk.Treeview(tab_usr, columns=("name", "jellyfin"), show="headings", height=8)
    usr_tree.heading("name", text="Vaultune"); usr_tree.column("name", width=200)
    usr_tree.heading("jellyfin", text="Jellyfin"); usr_tree.column("jellyfin", width=200)
    usr_tree.pack(fill="both", expand=True)

    def refresh_usr_tab():
        usr_tree.delete(*usr_tree.get_children())
        for name, u in cfg.users.items():
            usr_tree.insert("", "end", iid=name,
                            values=(name, u.get("jellyfin_user", name)))

    add_usr_row = ttk.Frame(tab_usr); add_usr_row.pack(fill="x", pady=(10, 4))
    ttk.Label(add_usr_row, text="Neu:").pack(side="left")
    new_usr_var = tk.StringVar()
    ttk.Entry(add_usr_row, textvariable=new_usr_var, width=20).pack(side="left", padx=(6, 6))
    def add_user_gui():
        n = new_usr_var.get().strip()
        if not n: return
        if n in cfg.users:
            messagebox.showinfo("Info", f"'{n}' existiert bereits."); return
        cfg.add_user(n); new_usr_var.set("")
        refresh_usr_tab(); refresh_overview()
    ttk.Button(add_usr_row, text="➕", command=add_user_gui).pack(side="left")
    def rm_user_gui():
        sel = usr_tree.selection()
        if not sel: return
        if not messagebox.askyesno("Löschen", f"'{sel[0]}' löschen?"): return
        cfg.remove_user(sel[0]); refresh_usr_tab(); refresh_overview()
    ttk.Button(add_usr_row, text="🗑", command=rm_user_gui).pack(side="left", padx=(6, 0))

    # Tools
    tab_tools = ttk.Frame(sub_nb, padding=12); sub_nb.add(tab_tools, text="Tools")
    ttk.Label(tab_tools, text="Abhängigkeiten", style="Bold.TLabel").pack(anchor="w", pady=(0, 8))
    for tool in ("gamdl", "spotdl", "yt-dlp"):
        ttk.Label(tab_tools, text=f"{'✓' if tool_installed(tool) else '✗'} {tool}").pack(anchor="w")
    ttk.Label(tab_tools, text=f"{'✓' if which('ffmpeg') else '✗'} ffmpeg/ffprobe").pack(anchor="w")
    ttk.Label(tab_tools, text=f"{'✓' if picard_ok() else '✗'} MusicBrainz Picard").pack(anchor="w")
    ttk.Separator(tab_tools, orient="horizontal").pack(fill="x", pady=12)
    ttk.Label(tab_tools, text=f"Setup erneut: python3 {Path(__file__).name} --setup",
              style="Muted.TLabel").pack(anchor="w")

    # Initial refresh
    refresh_overview()
    refresh_sources()
    refresh_usr_tab()
    show_view("overview")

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

    pu = sub.add_parser("update", help="Vollständiger Sync (Downloads + Sort + Jellyfin)")
    pu.add_argument("user", nargs="?"); pu.add_argument("--all", action="store_true")
    pu.add_argument("--no-jellyfin", action="store_true")

    ps = sub.add_parser("sync", help="Alias für update")
    ps.add_argument("user", nargs="?"); ps.add_argument("--all", action="store_true")

    pj = sub.add_parser("jellyfin-sync")
    pj.add_argument("user", nargs="?"); pj.add_argument("--all", action="store_true")
    pj.add_argument("--no-scan", action="store_true")

    pprev = sub.add_parser("preview-jellyfin")
    pprev.add_argument("user", nargs="?"); pprev.add_argument("--all", action="store_true")

    pc = sub.add_parser("state", help="Live-Status anzeigen")
    pc.add_argument("user", nargs="?"); pc.add_argument("--all", action="store_true")

    args = p.parse_args(argv)
    cfg = Config()

    if args.cmd == "setup":
        if not sys.stdin.isatty(): print("✗ setup braucht Terminal."); return 1
        first_run_setup(cfg); return 0
    if args.cmd == "gui":
        if needs_setup(cfg):
            if not sys.stdin.isatty():
                print("✗ Ersteinrichtung braucht Terminal."); return 1
            first_run_setup(cfg)
        return run_gui()
    if args.cmd == "list-users":
        for name, u in cfg.users.items():
            print(f"- {name}: jellyfin={u.get('jellyfin_user', name)}, "
                  f"quellen={len(u.get('sources', []))}")
        return 0
    if args.cmd in ("update", "sync"):
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names:
            print(f"\n=== {name} ===")
            sync_user(cfg, name, log=print)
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
            preview_jellyfin(cfg, name, log=print)
        return 0
    if args.cmd == "state":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names: print("Nutzer angeben oder --all."); return 1
        for name in names:
            st = load_user_state(cfg, name)
            print(f"\n=== {name} ===")
            if not st: print("Kein State — noch nicht gesynct."); continue
            for sid, pl in st.get("playlists", {}).items():
                print(f"  {pl['label']} ({pl['service']}): "
                      f"{pl['loaded']}/{pl['in_source']} geladen, "
                      f"{len(pl['missing'])} fehlend, "
                      f"{len(pl['removed_from_source'])} entfernt")
            print(f"  Nur lokal: {len(st.get('local_only', []))}")
        return 0
    p.print_help(); return 0

def main():
    cfg = Config()
    if len(sys.argv) > 1 and sys.argv[1] == "--setup":
        if not sys.stdin.isatty(): print("✗ --setup braucht Terminal."); return 1
        first_run_setup(cfg); return 0
    if len(sys.argv) == 1:
        if needs_setup(cfg):
            if sys.stdin.isatty():
                first_run_setup(cfg)
            elif _open_terminal_for_setup():
                return 0
            else:
                print("✗ Setup braucht Terminal.")
                print(f"  python3 {os.path.abspath(__file__)} --setup")
                return 1
        if sys.platform == "win32" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            try: return run_gui()
            except Exception as e:
                print("GUI-Fehler:", e); return cli_main(["--help"])
        else: return cli_main(["--help"])
    return cli_main(sys.argv[1:])

if __name__ == "__main__":
    sys.exit(main())
