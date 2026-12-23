#!/usr/bin/env python3
"""
Vaultune 8.0 — Music Downloader + Library Organizer
Läuft auf Debian (GUI oder SSH/CLI) und Windows (GUI).

CLI-Beispiele:
  ./Vaultune.py --help
  ./Vaultune.py list-users
  ./Vaultune.py add-user alice --apple-token "..." --mediathek "https://music.apple.com/library"
  ./Vaultune.py add-user alice --playlist "Chill=https://open.spotify.com/playlist/..."
  ./Vaultune.py sync alice
  ./Vaultune.py export alice --music-root /mnt/music --playlist-root /mnt/playlists --auto-map
  ./Vaultune.py check alice
  ./Vaultune.py open-picard alice
  ./Vaultune.py sync --all

GUI: einfach ./Vaultune.py (oder Doppelklick).
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

# ---------- Konstanten ----------
APP_NAME = "Vaultune"
VERSION = "8.0"
ACCENT = "#0D9488"
BG_MAIN = "#F8FAFC"
BG_SIDE = "#0F172A"
BG_CARD = "#FFFFFF"
TEXT_DARK = "#0F172A"
TEXT_MUTED = "#64748B"
AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".ogg", ".opus", ".wav", ".aac"}
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

HOME = Path.home()
if sys.platform == "win32":
    CONFIG_DIR = Path(os.environ.get("APPDATA", HOME)) / APP_NAME
else:
    CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
DATA_DIR = HOME / "Music" / APP_NAME
DOWNLOADS_DIR = DATA_DIR / "downloads"
TEMP_DIR = DATA_DIR / "tmp"
EXPORT_DIR = DATA_DIR / "export"  # nur Fallback, nicht Default

for d in (CONFIG_DIR, DATA_DIR, DOWNLOADS_DIR, TEMP_DIR, EXPORT_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------- Helfer ----------
def hidden_popen(cmd, **kwargs):
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", CREATE_NO_WINDOW)
    return subprocess.Popen(cmd, **kwargs)

def run_cmd(cmd, timeout=60, cwd=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)

def sanitize(name, maxlen=80):
    if not name:
        return "Unknown"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if not name:
        return "Unknown"
    return name[:maxlen]

def scan_audio(folder):
    if not folder or not folder.exists():
        return []
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS)

def detect_source(url):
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

def guess_kind(url, source):
    if not url:
        return "mediathek"
    u = url.lower()
    if source == "spotify" and ("collection/tracks" in u or "/collection" in u):
        return "mediathek"
    if source == "apple" and ("/library" in u or u.rstrip("/").endswith("music.apple.com")):
        return "mediathek"
    return "playlist"

def tool_installed(name):
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "show", name],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return r.returncode == 0
    except Exception:
        return False

def which(name):
    return shutil.which(name)

def ffmpeg_available():
    return which("ffmpeg") is not None

def ffprobe_available():
    return which("ffprobe") is not None

def picard_available():
    return which("picard") is not None

def open_in_picard(path):
    p = which("picard") or which("MusicBrainzPicard")
    if not p:
        return False, "MusicBrainz Picard nicht gefunden (bitte installieren)."
    try:
        if sys.platform == "win32":
            subprocess.Popen([p, str(path)])
        else:
            subprocess.Popen([p, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "Picard geöffnet."
    except Exception as e:
        return False, str(e)

def get_tags_ffprobe(path):
    if not ffprobe_available():
        return {}
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path)
    ]
    rc, out, _ = run_cmd(cmd, timeout=20)
    if rc != 0 or not out:
        return {}
    try:
        data = json.loads(out)
    except Exception:
        return {}
    tags = {}
    fmt = data.get("format", {})
    for k, v in (fmt.get("tags") or {}).items():
        tags[k.lower()] = v
    for st in data.get("streams", []):
        for k, v in (st.get("tags") or {}).items():
            tags.setdefault(k.lower(), v)
    return tags

def extract_meta(path):
    tags = get_tags_ffprobe(path)
    artist = tags.get("albumartist") or tags.get("artist") or "Unknown Artist"
    album = tags.get("album") or "Unknown Album"
    title = tags.get("title") or path.stem
    track = tags.get("track") or tags.get("tracknumber") or "00"
    track = re.sub(r"[^0-9]", "", str(track)) or "00"
    try:
        track = f"{int(track):02d}"
    except ValueError:
        track = "00"
    return artist, album, track, title

def picard_naming_path(path, root, user):
    artist, album, track, title = extract_meta(path)
    parts = [
        sanitize(user),
        sanitize(artist),
        sanitize(album),
        f"{track}. {sanitize(title)}{path.suffix.lower()}"
    ]
    return root.joinpath(*parts)

# ---------- Track-Listing (für Update-Check / erwartete Anzahl) ----------
def list_tracks_ytdlp(url):
    cmd = ["yt-dlp", "--flat-playlist", "--print", "%(title)s", url]
    rc, out, err = run_cmd(cmd, timeout=120)
    if rc != 0:
        return None, err or "yt-dlp Fehler"
    titles = [l.strip() for l in out.splitlines() if l.strip()]
    return titles, None

def list_tracks_spotdl(url, cookies=""):
    tmp = TEMP_DIR / f"spotdl_{uuid.uuid4().hex[:8]}.spotdl"
    cmd = ["spotdl", "save", url, "--save-file", str(tmp)]
    if cookies:
        ck = TEMP_DIR / f"ck_{uuid.uuid4().hex[:8]}.txt"
        ck.write_text(cookies, "utf-8")
        cmd += ["--cookie-file", str(ck)]
    rc, out, err = run_cmd(cmd, timeout=180)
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
    for f in TEMP_DIR.glob("ck_*.txt"):
        f.unlink(missing_ok=True)
    if rc != 0:
        return None, err or "spotdl Fehler"
    return titles, None

def list_tracks(source, url, cookies=""):
    if source in ("youtube", "soundcloud"):
        return list_tracks_ytdlp(url)
    if source == "spotify":
        return list_tracks_spotdl(url, cookies)
    # Apple: kein zuverlässiges Listing ohne Login; wir zählen Dateien
    return None, "Apple Music: kein Track-Listing möglich (zähle Dateien)."

def tracks_hash(titles):
    if titles is None:
        return None
    return str(hash(tuple(sorted(titles))))

# ---------- Config ----------
class Config:
    def __init__(self):
        self.data = {
            "users": {},
            "settings": {
                "music_root": "",
                "playlist_root": "",
                "user_mappings": {},
                "open_picard_after_sync": False,
                "default_format": "mp3",
                "auto_map": False,
            },
        }
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text("utf-8"))
                self.data.update(loaded)
                self.data.setdefault("settings", {})
                self.data["settings"].setdefault("user_mappings", {})
            except Exception:
                pass

    def save(self):
        try:
            CONFIG_FILE.write_text(json.dumps(self.data, indent=2), "utf-8")
        except Exception as e:
            print(f"Warnung: Config konnte nicht gespeichert werden: {e}")

    @property
    def users(self):
        return self.data["users"]

    @property
    def settings(self):
        return self.data["settings"]

    def get_user(self, name):
        return self.users.get(name)

    def add_user(self, name):
        if name not in self.users:
            self.users[name] = {
                "name": name,
                "apple_token": "",
                "spotify_cookies": "",
                "mediathek": None,
                "playlists": [],
                "last_hashes": {},
                "picard_after_sync": False,
            }
            self.save()
        return self.users[name]

    def remove_user(self, name):
        if name in self.users:
            del self.users[name]
            self.save()
            return True
        return False

    def set_user(self, name, **kwargs):
        u = self.add_user(name)
        u.update(kwargs)
        self.save()

# ---------- Task / Downloader ----------
class Task:
    def __init__(self, user, source, kind, name, url, token="", cookies="", fmt="mp3"):
        self.id = str(uuid.uuid4())[:8]
        self.user = user
        self.source = source
        self.kind = kind  # 'mediathek' oder 'playlist'
        self.name = name
        self.url = url
        self.token = token
        self.cookies = cookies
        self.format = fmt
        self.status = "queued"
        self.log = []
        self.expected = None
        self.actual = 0
        self.error = None
        self.output_dir = DOWNLOADS_DIR / user / source / kind / sanitize(name)

    def to_dict(self):
        return {
            "id": self.id, "user": self.user, "source": self.source,
            "kind": self.kind, "name": self.name, "url": self.url,
            "status": self.status, "expected": self.expected,
            "actual": self.actual, "error": self.error,
            "output_dir": str(self.output_dir),
        }

class DownloadManager:
    def __init__(self, cfg, on_update=None, on_log=None, on_done=None):
        self.cfg = cfg
        self.tasks = []
        self.current = None
        self.proc = None
        self.lock = threading.Lock()
        self.on_update = on_update or (lambda: None)
        self.on_log = on_log or (lambda t, l: None)
        self.on_done = on_done or (lambda t: None)

    def add_task(self, task):
        with self.lock:
            self.tasks.append(task)
        self.on_update()
        self._schedule()

    def _schedule(self):
        with self.lock:
            if self.current:
                return
            for t in self.tasks:
                if t.status == "queued":
                    self._start(t)
                    return

    def _start(self, t):
        self.current = t
        t.status = "running"
        t.log = []
        t.expected = None
        t.actual = 0
        t.error = None
        t.output_dir.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._worker, args=(t,), daemon=True).start()
        self.on_update()

    def _worker(self, t):
        try:
            if t.source == "apple":
                self._run_apple(t)
            elif t.source == "spotify":
                self._run_spotdl(t)
            elif t.source in ("youtube", "soundcloud"):
                self._run_ytdlp(t)
            else:
                raise ValueError(f"Unbekannte Quelle: {t.source}")

            # Erwartete Anzahl prüfen
            titles, err = list_tracks(t.source, t.url, t.cookies)
            if titles is not None:
                t.expected = len(titles)
            files = scan_audio(t.output_dir)
            t.actual = len(files)

            if t.status != "stopped":
                if t.expected is not None:
                    t.status = "done" if t.actual >= t.expected else "partial"
                else:
                    t.status = "done" if t.actual > 0 else "failed"
                    if t.status == "failed" and not t.error:
                        t.error = "Keine Dateien geladen"
        except Exception as e:
            t.status = "failed"
            t.error = str(e)
            self._log(t, f"✗ {e}")
        finally:
            self.current = None
            self.proc = None
            self.on_update()
            self.on_done(t)
            self._schedule()

    def _log(self, t, line):
        t.log.append(line)
        if len(t.log) > 2000:
            t.log = t.log[-2000:]
        self.on_log(t, line)

    def _run_proc(self, t, cmd):
        self._log(t, f"$ {' '.join(cmd)}")
        try:
            proc = hidden_popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except FileNotFoundError:
            t.error = f"Tool nicht gefunden: {cmd[0]}"
            self._log(t, f"✗ {t.error}")
            return
        self.proc = proc
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line:
                self._log(t, line)
        proc.wait()

    def _run_ytdlp(self, t):
        out = t.output_dir
        cmd = [
            "yt-dlp", "-x", "--audio-format", t.format, "--audio-quality", "0",
            "-o", f"{out}/%(title)s.%(ext)s", t.url,
        ]
        self._run_proc(t, cmd)

    def _run_spotdl(self, t):
        out = t.output_dir
        cmd = ["spotdl", "download", t.url, "--output", str(out), "--format", t.format]
        if t.cookies:
            ck = TEMP_DIR / f"{t.id}_ck.txt"
            ck.write_text(t.cookies, "utf-8")
            cmd += ["--cookie-file", str(ck)]
        try:
            self._run_proc(t, cmd)
        finally:
            for f in TEMP_DIR.glob(f"{t.id}_*"):
                f.unlink(missing_ok=True)

    def _run_apple(self, t):
        out = t.output_dir
        gamdl_conf = Path.home() / ".gamdl" / "config.yml"
        backup = gamdl_conf.read_text("utf-8") if gamdl_conf.exists() else None
        gamdl_conf.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "auth:",
            "  mode: media-user-token",
            f"  media_user_token: '{t.token}'",
        ]
        if t.cookies:
            ck = TEMP_DIR / f"{t.id}_ck.txt"
            ck.write_text(t.cookies, "utf-8")
            lines.append(f"  cookies_path: '{ck.as_posix()}'")
        lines += [
            "download:",
            "  song_codec_priority:",
            f"    - {t.format}",
            "output:",
            f"  directory: '{out.as_posix()}'",
            "  save_playlist: true",
        ]
        gamdl_conf.write_text("\n".join(lines) + "\n", "utf-8")
        try:
            cmd = ["gamdl", t.url] if t.url else ["gamdl", "--use-library"]
            self._run_proc(t, cmd)
        finally:
            if backup is not None:
                gamdl_conf.write_text(backup, "utf-8")
            else:
                gamdl_conf.unlink(missing_ok=True)
            for f in TEMP_DIR.glob(f"{t.id}_*"):
                f.unlink(missing_ok=True)

    def wait_all(self):
        while True:
            with self.lock:
                if not self.current and not any(t.status == "queued" for t in self.tasks):
                    break
            time.sleep(0.2)

# ---------- Export ----------
def detect_user_folder_mapping(root, users, auto_map=False):
    """Erkennt existierende User-Ordner (case-insensitive) und schlägt Mapping vor."""
    if not root or not Path(root).exists():
        return {}, []
    existing = {p.name.lower(): p.name for p in Path(root).iterdir() if p.is_dir()}
    mapping = {}
    suggestions = []
    for u in users:
        if u in existing.values():
            continue
        low = u.lower()
        if low in existing:
            mapping[u] = existing[low]
            suggestions.append((u, existing[low]))
    if auto_map:
        return mapping, suggestions
    return mapping, suggestions

def organize_and_export(cfg, user_names, music_root, playlist_root, force=False,
                        auto_map=False, mapping=None, log=print):
    """Verschiebt Downloads in Zielstruktur und erstellt Playlists."""
    mapping = mapping or {}
    user_map_music, suggestions_music = detect_user_folder_mapping(music_root, user_names, auto_map)
    user_map_play, suggestions_play = detect_user_folder_mapping(playlist_root, user_names, auto_map)
    if suggestions_music or suggestions_play:
        log(f"Schema-Erkennung: {len(suggestions_music)} Musik-, {len(suggestions_play)} Playlist-Ordner case-insensitiv gefunden.")
        for u, v in suggestions_music:
            log(f"  Musik: '{u}' -> '{v}'")
        for u, v in suggestions_play:
            log(f"  Playlist: '{u}' -> '{v}'")
        if not auto_map and not mapping:
            log("Hinweis: Mit --auto-map werden diese Zuordnungen automatisch übernommen.")
    user_map_music.update(mapping.get("music", {}))
    user_map_play.update(mapping.get("playlist", {}))

    exported = 0
    for user in user_names:
        user_cfg = cfg.get_user(user)
        if not user_cfg:
            continue
        music_user_dir = Path(music_root) / user_map_music.get(user, user)
        play_user_dir = Path(playlist_root) / user_map_play.get(user, user)
        music_user_dir.mkdir(parents=True, exist_ok=True)
        play_user_dir.mkdir(parents=True, exist_ok=True)

        user_dl = DOWNLOADS_DIR / user
        if not user_dl.exists():
            continue

        # Alle Job-Ordner scannen
        for source_dir in user_dl.iterdir():
            if not source_dir.is_dir():
                continue
            for kind_dir in source_dir.iterdir():
                if not kind_dir.is_dir():
                    continue
                for job_dir in kind_dir.iterdir():
                    if not job_dir.is_dir():
                        continue
                    files = scan_audio(job_dir)
                    if not files:
                        continue
                    new_paths = []
                    for f in files:
                        dest = picard_naming_path(f, music_user_dir, user)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        if dest.exists() and not force:
                            log(f"⚠ Existiert bereits: {dest}")
                            new_paths.append(dest)
                            continue
                        try:
                            shutil.move(str(f), str(dest))
                            exported += 1
                            new_paths.append(dest)
                        except Exception as e:
                            log(f"✗ Fehler beim Verschieben {f}: {e}")
                    # Playlist für diesen Job
                    pl_name = "Mediathek" if kind_dir.name == "mediathek" else sanitize(job_dir.name)
                    pl_path = play_user_dir / f"{pl_name}.m3u8"
                    if pl_path.exists() and not force:
                        log(f"⚠ Playlist existiert bereits: {pl_path} (übersprungen, --force zum Überschreiben)")
                    else:
                        write_m3u8(new_paths, pl_path, base=play_user_dir)
                        log(f"✓ Playlist: {pl_path}")
                    # leere Ordner entfernen
                    try:
                        for root, dirs, files_ in os.walk(job_dir, topdown=False):
                            if not os.listdir(root):
                                os.rmdir(root)
                    except Exception:
                        pass
    return exported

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
        lines.append(f"#EXTINF:-1,{f.stem}")
        lines.append(rel.replace("\\", "/"))
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path

# ---------- Sync-Logik ----------
def build_tasks_for_user(cfg, user_name, only=None):
    user = cfg.get_user(user_name)
    if not user:
        return []
    tasks = []
    fmt = cfg.settings.get("default_format", "mp3")
    med = user.get("mediathek")
    if med and med.get("url"):
        src = med.get("source") or detect_source(med["url"])
        if src:
            tasks.append(Task(
                user_name, src, "mediathek", "Mediathek", med["url"],
                token=user.get("apple_token", ""),
                cookies=user.get("spotify_cookies", ""),
                fmt="aac" if src == "apple" else fmt,
            ))
    for pl in user.get("playlists", []):
        if not pl.get("url"):
            continue
        src = pl.get("source") or detect_source(pl["url"])
        if not src:
            continue
        tasks.append(Task(
            user_name, src, "playlist", pl.get("name", "Playlist"), pl["url"],
            token=user.get("apple_token", ""),
            cookies=user.get("spotify_cookies", ""),
            fmt="aac" if src == "apple" else fmt,
        ))
    if only:
        tasks = [t for t in tasks if t.kind == only or t.name.lower() == only.lower()]
    return tasks

def check_user_updates(cfg, user_name, log=print):
    user = cfg.get_user(user_name)
    if not user:
        return
    hashes = user.setdefault("last_hashes", {})
    changed = False
    # Mediathek
    med = user.get("mediathek")
    if med and med.get("url"):
        src = med.get("source") or detect_source(med["url"])
        titles, err = list_tracks(src, med["url"], user.get("spotify_cookies", ""))
        if titles is not None:
            h = tracks_hash(titles)
            old = hashes.get("mediathek")
            if old != h:
                log(f"🔄 Mediathek geändert ({len(titles)} Titel)")
                hashes["mediathek"] = h
                changed = True
        else:
            log(f"ℹ Mediathek-Check nicht möglich: {err}")
    # Playlists
    for pl in user.get("playlists", []):
        name = pl.get("name")
        url = pl.get("url")
        if not name or not url:
            continue
        src = pl.get("source") or detect_source(url)
        titles, err = list_tracks(src, url, user.get("spotify_cookies", ""))
        if titles is not None:
            h = tracks_hash(titles)
            old = hashes.get("playlists", {}).get(name)
            if old != h:
                log(f"🔄 Playlist '{name}' geändert ({len(titles)} Titel)")
                hashes.setdefault("playlists", {})[name] = h
                changed = True
        else:
            log(f"ℹ Playlist '{name}' Check nicht möglich: {err}")
    if changed:
        cfg.save()
    return changed

# ---------- GUI (Tkinter) ----------
def run_gui():
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog
    except Exception as e:
        print("Tkinter nicht verfügbar:", e)
        return 1

    cfg = Config()
    mgr = DownloadManager(cfg)

    root = tk.Tk()
    root.title(f"{APP_NAME} {VERSION}")
    root.geometry("1100x720")
    root.configure(bg=BG_MAIN)

    # Styles
    s = ttk.Style()
    try:
        s.theme_use("clam")
    except tk.TclError:
        pass
    s.configure(".", font=("Segoe UI", 9), background=BG_MAIN)
    s.configure("TFrame", background=BG_MAIN)
    s.configure("TLabel", background=BG_MAIN)
    s.configure("TButton", padding=(10, 6))
    s.configure("Accent.TButton", font=("Segoe UI", 10, "bold"),
                background=ACCENT, foreground="white")
    s.map("Accent.TButton", background=[("active", "#0F766E")])
    s.configure("H1.TLabel", font=("Segoe UI", 18, "bold"))
    s.configure("Muted.TLabel", foreground=TEXT_MUTED)
    s.configure("Treeview", rowheight=28)

    # Sidebar
    side = tk.Frame(root, bg=BG_SIDE, width=200)
    side.pack(side="left", fill="y")
    side.pack_propagate(False)
    tk.Label(side, text="🎵", bg=BG_SIDE, fg="#2DD4BF",
             font=("Segoe UI Emoji", 22)).pack(pady=(20, 4))
    tk.Label(side, text=APP_NAME, bg=BG_SIDE, fg="#FFFFFF",
             font=("Segoe UI", 14, "bold")).pack()
    tk.Label(side, text=f"v{VERSION}", bg=BG_SIDE, fg="#64748B",
             font=("Segoe UI", 8)).pack(pady=(2, 20))

    content = tk.Frame(root, bg=BG_MAIN)
    content.pack(side="left", fill="both", expand=True)

    # Views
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
        if hasattr(v, "on_show"):
            v.on_show()

    def nav_btn(key, icon, label):
        f = tk.Frame(side, bg=BG_SIDE, cursor="hand2")
        f.pack(fill="x", padx=10, pady=1)
        il = tk.Label(f, text=icon, bg=BG_SIDE, fg="#94A3B8",
                      font=("Segoe UI Emoji", 11))
        il.pack(side="left", padx=(8, 8), pady=8)
        tl = tk.Label(f, text=label, bg=BG_SIDE, fg="#CBD5E1",
                      font=("Segoe UI", 9), anchor="w")
        tl.pack(side="left", fill="x", expand=True, pady=8)
        for w in (f, il, tl):
            w.bind("<Button-1>", lambda e, k=key: show_view(k))
            w.bind("<Enter>", lambda e, f=f, il=il, tl=tl: [x.configure(bg="#1E293B") for x in (f, il, tl)])
            w.bind("<Leave>", lambda e, f=f, il=il, tl=tl: [x.configure(bg=BG_SIDE) for x in (f, il, tl)])

    for k, i, l in [("download", "⬇️", "Download"), ("jobs", "📋", "Jobs"),
                    ("users", "👤", "Nutzer"), ("export", "📦", "Export"),
                    ("settings", "⚙", "Einstellungen")]:
        nav_btn(k, i, l)

    # ---------- Download View ----------
    f_dl = ttk.Frame(content, padding=24)
    views["download"] = f_dl
    ttk.Label(f_dl, text="Download / Sync", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_dl, text="Wähle einen Nutzer und synchronisiere Mediathek / Playlists.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    dl_user_var = tk.StringVar()
    dl_user_cb = ttk.Combobox(f_dl, textvariable=dl_user_var, state="readonly")
    dl_user_cb.pack(fill="x", pady=(0, 10))
    dl_info = ttk.Label(f_dl, text="", style="Muted.TLabel")
    dl_info.pack(anchor="w", pady=(0, 10))
    dl_btn_sync = ttk.Button(f_dl, text="▶ Nutzer synchronisieren", style="Accent.TButton")
    dl_btn_sync.pack(anchor="w", pady=(0, 6))
    dl_btn_check = ttk.Button(f_dl, text="🔄 Auf Updates prüfen")
    dl_btn_check.pack(anchor="w", pady=(0, 6))
    dl_btn_picard = ttk.Button(f_dl, text="🎵 In Picard öffnen")
    dl_btn_picard.pack(anchor="w")
    dl_log = tk.Text(f_dl, height=10, font=("Consolas", 9), bg="#0F172A", fg="#E2E8F0", state="disabled")
    dl_log.pack(fill="both", expand=True, pady=(10, 0))

    def dl_log_append(msg):
        dl_log.configure(state="normal")
        dl_log.insert("end", msg + "\n")
        dl_log.see("end")
        dl_log.configure(state="disabled")

    def refresh_dl_users():
        names = list(cfg.users.keys())
        dl_user_cb["values"] = names
        if names and not dl_user_var.get():
            dl_user_var.set(names[0])
        update_dl_info()

    def update_dl_info():
        u = cfg.get_user(dl_user_var.get())
        if not u:
            dl_info.config(text="Kein Nutzer ausgewählt.")
            return
        parts = []
        if u.get("mediathek") and u["mediathek"].get("url"):
            parts.append(f"Mediathek ({u['mediathek'].get('source')})")
        if u.get("playlists"):
            parts.append(f"{len(u['playlists'])} Playlist(s)")
        dl_info.config(text=" · ".join(parts) if parts else "Keine URLs konfiguriert.")

    dl_user_cb.bind("<<ComboboxSelected>>", lambda e: update_dl_info())

    def start_sync():
        name = dl_user_var.get()
        if not name:
            return
        tasks = build_tasks_for_user(cfg, name)
        if not tasks:
            messagebox.showinfo("Info", "Keine URLs für diesen Nutzer konfiguriert.")
            return
        for t in tasks:
            mgr.add_task(t)
        show_view("jobs")
        dl_log_append(f"▶ Sync gestartet für {name} ({len(tasks)} Tasks)")

    def start_check():
        name = dl_user_var.get()
        if not name:
            return
        dl_log_append(f"🔄 Prüfe Updates für {name}…")
        threading.Thread(target=lambda: check_user_updates(cfg, name, dl_log_append), daemon=True).start()

    def open_picard_for_user():
        name = dl_user_var.get()
        if not name:
            return
        target = DOWNLOADS_DIR / name
        if not target.exists():
            messagebox.showinfo("Info", "Noch keine Downloads für diesen Nutzer.")
            return
        ok, msg = open_in_picard(target)
        dl_log_append(msg)

    dl_btn_sync.configure(command=start_sync)
    dl_btn_check.configure(command=start_check)
    dl_btn_picard.configure(command=open_picard_for_user)

    # ---------- Jobs View ----------
    f_jobs = ttk.Frame(content, padding=24)
    views["jobs"] = f_jobs
    ttk.Label(f_jobs, text="Jobs", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_jobs, text="Aktive und abgeschlossene Downloads", style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    job_cols = ("user", "source", "kind", "name", "status", "progress")
    job_tree = ttk.Treeview(f_jobs, columns=job_cols, show="headings", selectmode="browse")
    for c, h, w in [
        ("user", "Nutzer", 100), ("source", "Quelle", 90), ("kind", "Art", 90),
        ("name", "Name", 160), ("status", "Status", 90), ("progress", "Fortschritt", 120),
    ]:
        job_tree.heading(c, text=h)
        job_tree.column(c, width=w, anchor="w")
    job_tree.pack(fill="both", expand=True)
    job_log = tk.Text(f_jobs, height=8, font=("Consolas", 9), bg="#0F172A", fg="#E2E8F0", state="disabled")
    job_log.pack(fill="both", expand=False, pady=(10, 0))

    def job_log_append(msg):
        job_log.configure(state="normal")
        job_log.insert("end", msg + "\n")
        job_log.see("end")
        job_log.configure(state="disabled")

    def refresh_jobs():
        job_tree.delete(*job_tree.get_children())
        for t in mgr.tasks:
            prog = f"{t.actual}/{t.expected}" if t.expected is not None else f"{t.actual}/?"
            job_tree.insert("", "end", iid=t.id, values=(t.user, t.source, t.kind, t.name, t.status, prog))

    # ---------- Users View ----------
    f_users = ttk.Frame(content, padding=24)
    views["users"] = f_users
    ttk.Label(f_users, text="Nutzer", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_users, text="Verwalte Profile, Tokens und Playlists.", style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    users_left = ttk.Frame(f_users)
    users_left.pack(side="left", fill="y", padx=(0, 16))
    users_tree = ttk.Treeview(users_left, columns=("name",), show="headings", height=18)
    users_tree.heading("name", text="Nutzer")
    users_tree.column("name", width=200)
    users_tree.pack(fill="y", expand=True)
    btn_add_user = ttk.Button(users_left, text="➕ Nutzer hinzufügen")
    btn_add_user.pack(fill="x", pady=(8, 0))
    btn_rem_user = ttk.Button(users_left, text="🗑 Entfernen")
    btn_rem_user.pack(fill="x", pady=(4, 0))

    users_right = ttk.Frame(f_users)
    users_right.pack(side="left", fill="both", expand=True)

    # Edit fields
    u_name_var = tk.StringVar()
    u_apple_var = tk.StringVar()
    u_spotify_var = tk.StringVar()
    u_med_url_var = tk.StringVar()
    u_med_src_var = tk.StringVar()
    u_picard_var = tk.BooleanVar()

    def build_user_editor():
        for w in users_right.winfo_children():
            w.destroy()
        ttk.Label(users_right, text="Profil bearbeiten", style="H1.TLabel").pack(anchor="w", pady=(0, 10))
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Name:", width=18).pack(side="left")
        ttk.Entry(row, textvariable=u_name_var, state="readonly").pack(side="left", fill="x", expand=True)
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Apple Token:", width=18).pack(side="left")
        ttk.Entry(row, textvariable=u_apple_var).pack(side="left", fill="x", expand=True)
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Spotify Cookies:", width=18).pack(side="left")
        ttk.Entry(row, textvariable=u_spotify_var).pack(side="left", fill="x", expand=True)
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Mediathek URL:", width=18).pack(side="left")
        ttk.Entry(row, textvariable=u_med_url_var).pack(side="left", fill="x", expand=True)
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Mediathek Quelle:", width=18).pack(side="left")
        ttk.Combobox(row, textvariable=u_med_src_var, values=["", "apple", "spotify", "youtube", "soundcloud"], state="readonly").pack(side="left", fill="x", expand=True)
        row = ttk.Frame(users_right); row.pack(fill="x", pady=(0, 6))
        ttk.Checkbutton(row, text="Nach Sync in MusicBrainz Picard öffnen", variable=u_picard_var).pack(side="left")
        ttk.Button(users_right, text="💾 Speichern", style="Accent.TButton", command=save_user).pack(anchor="w", pady=(10, 0))
        # Playlists
        ttk.Label(users_right, text="Playlists", style="Bold.TLabel").pack(anchor="w", pady=(16, 6))
        pl_frame = ttk.Frame(users_right)
        pl_frame.pack(fill="x")
        pl_tree = ttk.Treeview(pl_frame, columns=("name", "url", "source"), show="headings", height=6)
        for c, h, w in [("name", "Name", 140), ("url", "URL", 300), ("source", "Quelle", 80)]:
            pl_tree.heading(c, text=h); pl_tree.column(c, width=w)
        pl_tree.pack(fill="x", expand=True)
        pl_btns = ttk.Frame(users_right); pl_btns.pack(fill="x", pady=(6, 0))
        ttk.Button(pl_btns, text="➕ Playlist", command=add_playlist).pack(side="left")
        ttk.Button(pl_btns, text="🗑 Entfernen", command=remove_playlist).pack(side="left", padx=6)
        users_right._pl_tree = pl_tree

    def save_user():
        name = u_name_var.get().strip()
        if not name:
            return
        u = cfg.add_user(name)
        u["apple_token"] = u_apple_var.get().strip()
        u["spotify_cookies"] = u_spotify_var.get().strip()
        med_url = u_med_url_var.get().strip()
        if med_url:
            src = u_med_src_var.get().strip() or detect_source(med_url) or ""
            u["mediathek"] = {"url": med_url, "source": src}
        else:
            u["mediathek"] = None
        u["picard_after_sync"] = u_picard_var.get()
        cfg.save()
        messagebox.showinfo("Gespeichert", f"Nutzer '{name}' gespeichert.")
        refresh_users()

    def add_playlist():
        name = simpledialog.askstring("Playlist", "Name der Playlist:")
        if not name:
            return
        url = simpledialog.askstring("Playlist", "URL:")
        if not url:
            return
        src = detect_source(url) or ""
        u = cfg.get_user(u_name_var.get())
        if not u:
            return
        u.setdefault("playlists", []).append({"name": name, "url": url, "source": src})
        cfg.save()
        load_user_to_editor(u_name_var.get())

    def remove_playlist():
        u = cfg.get_user(u_name_var.get())
        if not u:
            return
        pl_tree = users_right._pl_tree
        sel = pl_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(u.get("playlists", [])):
            del u["playlists"][idx]
            cfg.save()
            load_user_to_editor(u_name_var.get())

    def load_user_to_editor(name):
        u = cfg.get_user(name)
        if not u:
            return
        u_name_var.set(name)
        u_apple_var.set(u.get("apple_token", ""))
        u_spotify_var.set(u.get("spotify_cookies", ""))
        med = u.get("mediathek") or {}
        u_med_url_var.set(med.get("url", ""))
        u_med_src_var.set(med.get("source", ""))
        u_picard_var.set(u.get("picard_after_sync", False))
        pl_tree = users_right._pl_tree
        pl_tree.delete(*pl_tree.get_children())
        for idx, pl in enumerate(u.get("playlists", [])):
            pl_tree.insert("", "end", iid=str(idx), values=(pl.get("name", ""), pl.get("url", ""), pl.get("source", "")))

    def refresh_users():
        users_tree.delete(*users_tree.get_children())
        for name in cfg.users:
            users_tree.insert("", "end", iid=name, values=(name,))

    def on_user_select(event=None):
        sel = users_tree.selection()
        if sel:
            load_user_to_editor(sel[0])

    def add_user_dialog():
        name = simpledialog.askstring("Neuer Nutzer", "Name:")
        if not name:
            return
        cfg.add_user(name)
        refresh_users()
        load_user_to_editor(name)

    def remove_user():
        sel = users_tree.selection()
        if not sel:
            return
        name = sel[0]
        if not messagebox.askyesno("Löschen", f"Nutzer '{name}' löschen?"):
            return
        cfg.remove_user(name)
        refresh_users()
        if not cfg.users:
            for var in (u_name_var, u_apple_var, u_spotify_var, u_med_url_var, u_med_src_var):
                var.set("")
        else:
            load_user_to_editor(list(cfg.users.keys())[0])

    users_tree.bind("<<TreeviewSelect>>", on_user_select)
    btn_add_user.configure(command=add_user_dialog)
    btn_rem_user.configure(command=remove_user)
    build_user_editor()
    refresh_users()

    # ---------- Export View ----------
    f_exp = ttk.Frame(content, padding=24)
    views["export"] = f_exp
    ttk.Label(f_exp, text="Export / Bibliothek", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_exp, text="Verschiebt Downloads in die Zielstruktur und erstellt Playlists.",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    exp_music_var = tk.StringVar(value=cfg.settings.get("music_root", ""))
    exp_play_var = tk.StringVar(value=cfg.settings.get("playlist_root", ""))
    exp_auto_var = tk.BooleanVar(value=cfg.settings.get("auto_map", False))
    exp_force_var = tk.BooleanVar(value=False)
    row = ttk.Frame(f_exp); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Musik-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=exp_music_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3, command=lambda: exp_music_var.set(filedialog.askdirectory() or exp_music_var.get())).pack(side="left", padx=(4, 0))
    row = ttk.Frame(f_exp); row.pack(fill="x", pady=(0, 6))
    ttk.Label(row, text="Playlist-Zielordner:", width=22).pack(side="left")
    ttk.Entry(row, textvariable=exp_play_var).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="📂", width=3, command=lambda: exp_play_var.set(filedialog.askdirectory() or exp_play_var.get())).pack(side="left", padx=(4, 0))
    ttk.Checkbutton(f_exp, text="Ordner-Schema automatisch erkennen (case-insensitiv)", variable=exp_auto_var).pack(anchor="w", pady=(6, 0))
    ttk.Checkbutton(f_exp, text="Bestehende Dateien/Playlists überschreiben", variable=exp_force_var).pack(anchor="w", pady=(2, 0))
    exp_log = tk.Text(f_exp, height=10, font=("Consolas", 9), bg="#0F172A", fg="#E2E8F0", state="disabled")
    exp_log.pack(fill="both", expand=True, pady=(10, 0))

    def exp_log_append(msg):
        exp_log.configure(state="normal")
        exp_log.insert("end", msg + "\n")
        exp_log.see("end")
        exp_log.configure(state="disabled")

    def do_export():
        music_root = exp_music_var.get().strip()
        play_root = exp_play_var.get().strip()
        if not music_root or not play_root:
            messagebox.showerror("Fehler", "Bitte Musik- und Playlist-Zielordner angeben.")
            return
        cfg.settings["music_root"] = music_root
        cfg.settings["playlist_root"] = play_root
        cfg.settings["auto_map"] = exp_auto_var.get()
        cfg.save()
        users = list(cfg.users.keys())
        if not users:
            messagebox.showinfo("Info", "Keine Nutzer konfiguriert.")
            return
        exp_log_append("Starte Export…")
        def worker():
            try:
                n = organize_and_export(
                    cfg, users, music_root, play_root,
                    force=exp_force_var.get(),
                    auto_map=exp_auto_var.get(),
                    log=lambda m: root.after(0, lambda: exp_log_append(m)),
                )
                root.after(0, lambda: exp_log_append(f"✓ Export abgeschlossen: {n} Dateien"))
            except Exception as e:
                root.after(0, lambda: exp_log_append(f"✗ Fehler: {e}"))
        threading.Thread(target=worker, daemon=True).start()

    ttk.Button(f_exp, text="📦 Export starten", style="Accent.TButton", command=do_export).pack(anchor="w", pady=(10, 0))

    # ---------- Settings View ----------
    f_set = ttk.Frame(content, padding=24)
    views["settings"] = f_set
    ttk.Label(f_set, text="Einstellungen", style="H1.TLabel").pack(anchor="w")
    ttk.Label(f_set, text="Tools und globale Optionen", style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    tools_frame = ttk.Frame(f_set); tools_frame.pack(fill="x", pady=(0, 10))
    for tool in ("gamdl", "spotdl", "yt-dlp"):
        ok = tool_installed(tool)
        ttk.Label(tools_frame, text=f"{'✓' if ok else '✗'} {tool}").pack(side="left", padx=(0, 12))
    ttk.Label(f_set, text=f"{'✓' if ffmpeg_available() else '✗'} ffmpeg").pack(anchor="w")
    ttk.Label(f_set, text=f"{'✓' if picard_available() else '✗'} MusicBrainz Picard").pack(anchor="w")
    ttk.Button(f_set, text="🔧 Fehlende Tools installieren", command=lambda: messagebox.showinfo(
        "Info", "Bitte manuell installieren:\n\npip install gamdl spotdl yt-dlp\nsudo apt install ffmpeg\nsudo apt install musicbrainzpicard"
    )).pack(anchor="w", pady=(10, 0))

    # Manager-Callbacks
    def ui_update():
        root.after(0, refresh_jobs)
    def ui_log(t, line):
        root.after(0, lambda: job_log_append(f"[{t.user}/{t.name}] {line}"))
    def ui_done(t):
        root.after(0, lambda: (refresh_jobs(), job_log_append(f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})")))
    mgr.on_update = ui_update
    mgr.on_log = ui_log
    mgr.on_done = ui_done

    # Initial
    refresh_dl_users()
    refresh_jobs()
    show_view("download")

    def on_close():
        if mgr.current:
            if not messagebox.askyesno("Beenden", "Download läuft. Wirklich beenden?"):
                return
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0

# ---------- CLI ----------
def cli_main(argv=None):
    parser = argparse.ArgumentParser(prog=APP_NAME, description=f"{APP_NAME} {VERSION} — Music Downloader")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list-users", help="Nutzer auflisten")
    p_add = sub.add_parser("add-user", help="Nutzer hinzufügen")
    p_add.add_argument("name")
    p_add.add_argument("--apple-token", default="")
    p_add.add_argument("--spotify-cookies", default="")
    p_add.add_argument("--mediathek", default="")
    p_add.add_argument("--playlist", action="append", default=[], help="Name=URL")
    p_add.add_argument("--picard", action="store_true")

    p_rem = sub.add_parser("remove-user", help="Nutzer entfernen")
    p_rem.add_argument("name")

    p_sync = sub.add_parser("sync", help="Downloads synchronisieren")
    p_sync.add_argument("user", nargs="?")
    p_sync.add_argument("--all", action="store_true")
    p_sync.add_argument("--only", default="", help="Nur mediathek oder Playlist-Name")

    p_exp = sub.add_parser("export", help="In Bibliothek exportieren")
    p_exp.add_argument("user", nargs="?")
    p_exp.add_argument("--all", action="store_true")
    p_exp.add_argument("--music-root", required=True)
    p_exp.add_argument("--playlist-root", required=True)
    p_exp.add_argument("--force", action="store_true")
    p_exp.add_argument("--auto-map", action="store_true")

    p_chk = sub.add_parser("check", help="Auf Updates prüfen")
    p_chk.add_argument("user", nargs="?")
    p_chk.add_argument("--all", action="store_true")

    p_pic = sub.add_parser("open-picard", help="Ordner in Picard öffnen")
    p_pic.add_argument("user")

    sub.add_parser("gui", help="GUI starten")

    args = parser.parse_args(argv)
    cfg = Config()

    if args.cmd in (None, "gui"):
        return run_gui()

    if args.cmd == "list-users":
        for name in cfg.users:
            u = cfg.users[name]
            print(f"- {name}: mediathek={'ja' if u.get('mediathek') else 'nein'}, "
                  f"playlists={len(u.get('playlists', []))}")
        return 0

    if args.cmd == "add-user":
        u = cfg.add_user(args.name)
        if args.apple_token:
            u["apple_token"] = args.apple_token
        if args.spotify_cookies:
            u["spotify_cookies"] = args.spotify_cookies
        if args.mediathek:
            src = detect_source(args.mediathek) or ""
            u["mediathek"] = {"url": args.mediathek, "source": src}
        for pl in args.playlist:
            if "=" not in pl:
                print(f"⚠ Ungültige Playlist (Name=URL erwartet): {pl}")
                continue
            name, url = pl.split("=", 1)
            src = detect_source(url) or ""
            u.setdefault("playlists", []).append({"name": name, "url": url, "source": src})
        u["picard_after_sync"] = bool(args.picard)
        cfg.save()
        print(f"✓ Nutzer '{args.name}' gespeichert.")
        return 0

    if args.cmd == "remove-user":
        if cfg.remove_user(args.name):
            print(f"✓ Nutzer '{args.name}' entfernt.")
        else:
            print(f"✗ Nutzer '{args.name}' nicht gefunden.")
        return 0

    if args.cmd == "sync":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names:
            print("Bitte Nutzer angeben oder --all.")
            return 1
        mgr = DownloadManager(cfg, on_log=lambda t, l: print(f"[{t.user}/{t.name}] {l}"),
                              on_done=lambda t: print(f"✓ {t.name}: {t.status} ({t.actual}/{t.expected})"))
        for name in names:
            tasks = build_tasks_for_user(cfg, name, only=args.only or None)
            if not tasks:
                print(f"ℹ Keine Tasks für {name}.")
                continue
            print(f"▶ Starte {len(tasks)} Task(s) für {name}…")
            for t in tasks:
                mgr.add_task(t)
        mgr.wait_all()
        print("✓ Sync abgeschlossen.")
        return 0

    if args.cmd == "export":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names:
            print("Bitte Nutzer angeben oder --all.")
            return 1
        cfg.settings["music_root"] = args.music_root
        cfg.settings["playlist_root"] = args.playlist_root
        cfg.settings["auto_map"] = args.auto_map
        cfg.save()
        n = organize_and_export(
            cfg, names, args.music_root, args.playlist_root,
            force=args.force, auto_map=args.auto_map, log=print,
        )
        print(f"✓ Export abgeschlossen: {n} Dateien.")
        return 0

    if args.cmd == "check":
        names = [args.user] if args.user else (list(cfg.users.keys()) if args.all else [])
        if not names:
            print("Bitte Nutzer angeben oder --all.")
            return 1
        for name in names:
            print(f"🔄 Prüfe {name}…")
            check_user_updates(cfg, name, log=print)
        return 0

    if args.cmd == "open-picard":
        target = DOWNLOADS_DIR / args.user
        if not target.exists():
            print("✗ Kein Download-Ordner für diesen Nutzer.")
            return 1
        ok, msg = open_in_picard(target)
        print(("✓ " if ok else "✗ ") + msg)
        return 0 if ok else 1

    parser.print_help()
    return 0

# ---------- Main ----------
def main():
    # GUI wenn möglich und kein CLI-Befehl
    if len(sys.argv) == 1:
        if sys.platform == "win32" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            try:
                return run_gui()
            except Exception as e:
                print("GUI konnte nicht gestartet werden:", e)
                print("Fallback: CLI-Modus. Nutze --help.")
                return cli_main(["--help"])
        else:
            return cli_main(["--help"])
    return cli_main(sys.argv[1:])

if __name__ == "__main__":
    sys.exit(main())