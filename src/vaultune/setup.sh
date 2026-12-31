#!/usr/bin/env bash
#clear && rm setup.sh && nano setup.sh && chmod +x setup.sh && sleep 5 && clear && sudo bash ./setup.sh
# Vaultune Bridge - Debian mit Docker und systemd
# Datei als setup.sh speichern (z.B. nano setup.sh), dann:
# chmod +x setup.sh
# sudo ./setup.sh
# Voraussetzungen: Python 3, systemd, Docker CLI, laufende Container jellyfin und downtify.
# Bei fehlenden Debian-Paketen: sudo apt update && sudo apt install -y python3 docker.io
# Docker Compose, Jellyfin, Downtify, MusicBrainz und yt-dlp werden NICHT installiert oder geaendert.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then echo "Bitte sudo bash setup.sh verwenden" >&2; exit 1; fi
echo 'Vaultune: Systemvoraussetzungen'
missing=0
for tool in python3 systemctl docker sha256sum; do
  if command -v "$tool" >/dev/null 2>&1; then echo "  OK: $tool"; else echo "  FEHLT: $tool"; missing=1; fi
done
if [ "$missing" -ne 0 ]; then echo 'Abbruch: Systemwerkzeuge fehlen.' >&2; exit 1; fi
if ! systemctl --version >/dev/null 2>&1; then echo 'FEHLT: systemd' >&2; exit 1; fi
for name in jellyfin downtify; do
  if [ "$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null || true)" = true ]; then
    echo "  OK: Container $name laeuft"
  else
    echo "  FEHLT: laufender Container $name" >&2
    missing=1
  fi
done
if [ "$missing" -ne 0 ]; then echo 'Abbruch: Container bitte zuerst separat bereitstellen.' >&2; exit 1; fi
TARGET=/opt/jfms/vaultune
UNIT=/etc/systemd/system/vaultune-bridge.service
if [ -f "$UNIT" ] && ! grep -q '^Description=Vaultune Bridge' "$UNIT"; then echo "Fremder Dienst, Abbruch" >&2; exit 1; fi
install -d -m 700 "$TARGET"
TMP=$(mktemp "$TARGET/.vaultune-v2.XXXXXXXX.py")
trap 'rm -f "$TMP"' EXIT
cat > "$TMP" <<'__VAULTUNE_V2_SOURCE__'
#!/usr/bin/env python3
"""Vaultune Bridge: conservative Downtify-to-Jellyfin playlist mover, Python stdlib only."""
import uuid
import argparse
import base64
import hmac
import fcntl
import hashlib
import html
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path('/opt/jfms/vaultune')
CONFIG = BASE / 'config.json'
DB = BASE / 'state.sqlite'
AUTH = BASE / 'admin-auth.json'
AUDIO = {'.mp3', '.flac', '.m4a', '.ogg', '.opus', '.wav', '.aac'}
DEFAULTS = {
    'downtify_url': 'http://127.0.0.1:8000',
    'jellyfin_url': 'http://127.0.0.1:8096',
    'jellyfin_api_key': '',
    'downloads_dir': '/opt/jfms/data/downtify/downloads',
    'library_dir': '/mnt/media/vaultune/music',
    'jellyfin_container_prefix': '/media/vaultune/music',
    'accounts': [],
    'downtify_admin': '',
    'downtify_password': '',
    'interval_seconds': 0,
    'scan_wait_seconds': 600,
    'wait_for_scan': False,
    'settle_seconds': 60,
    'web_port': 8099,
    'auto_sync': False,
}
LOG = logging.getLogger('vaultune')

def docker_mounts(name):
    try:
        r = subprocess.run(['docker', 'inspect', name, '--format', '{{json .Mounts}}'], capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            return []
        return json.loads(r.stdout) or []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def detect_mounts():
    dt = docker_mounts('downtify')
    jf_mounts = docker_mounts('jellyfin')
    source = next((m.get('Source') for m in dt if m.get('Destination') == '/downloads' and m.get('Type') == 'bind'), None)
    media = next((m for m in jf_mounts if m.get('Destination') == '/media' and m.get('Type') == 'bind'), None)
    found = {}
    if source and Path(source).is_dir():
        found['downloads_dir'] = str(Path(source).resolve())
    if media and media.get('Source'):
        host = Path(media['Source']).resolve()
        found['library_dir'] = str(host / 'vaultune' / 'music')
        found['jellyfin_container_prefix'] = '/media/vaultune/music'
    return found


def folder_users(cfg):
    root = Path(cfg['downloads_dir'])
    if not root.is_dir():
        raise RuntimeError('Downtify-Downloadordner nicht vorhanden')
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith('.'))


def preview_queue(cfg):
    token = login(cfg)
    playlists = dt_playlists(cfg, token)
    rows = []
    conn = initdb()
    try:
        root = Path(cfg['downloads_dir']).resolve()
        for a in cfg['accounts']:
            if not a.get('enabled') or not a.get('jellyfin_user'):
                continue
            user = str(a['downtify_user'])
            own = pending_playlists(conn, user, [p for p in playlists if isinstance(p, dict) and str(p.get('owner','')).strip() == user.strip() and not p.get('liked')], False)
            for pl in own:
                name = str(pl.get('name') or 'Unbenannt')
                files = pl.get('files') or []
                if not isinstance(files, list):
                    files = []
                available = 0
                pending = 0
                already = 0
                key = safe(pl.get('_vaultune_key') or name)
                for f in dict.fromkeys(x for x in files if isinstance(x,str)):
                    try:
                        rel = download_relative(f, cfg['downloads_dir'])
                        if rel.suffix.lower() not in AUDIO:
                            pending += 1
                            continue
                        old = conn.execute('SELECT destination, digest FROM moved WHERE account=? AND playlist=? AND source=?',(user,key,f)).fetchone()
                        if old and Path(old[0]).is_file() and sha256(Path(old[0])) == old[1]:
                            already += 1
                            continue
                        source = root / rel
                        if source.is_file() and not source.is_symlink() and source.stat().st_size > 0 and time.time()-max(source.stat().st_mtime,source.stat().st_ctime) >= cfg['settle_seconds']:
                            available += 1
                        else:
                            pending += 1
                    except (ValueError, OSError):
                        pending += 1
                archived = archived_state(conn,user,name)
                queued = bool(conn.execute('SELECT 1 FROM retry_queue WHERE account=? AND playlist=?',(user,key)).fetchone())
                rows.append({'user':user,'name':name,'key':key,'queued':queued,'archived':bool(archived),'count':len(files),'available':available,'already':already,'pending':pending,'status':('Bereit' if available else 'Wartet auf Download' if pending or not files else 'Bereits übertragen')})
        return rows[:500]
    finally:
        conn.close()


def queue_issues(cfg):
    token = login(cfg)
    rows = request(cfg['downtify_url'], '/api/queue', token)
    if not isinstance(rows, list):
        raise RuntimeError('Downtify-Queue nicht lesbar')
    return [{'status': str(x.get('status', 'unbekannt')),
             'title': str(x.get('title') or x.get('name') or x.get('song_id') or 'Unbekannt')[:200]}
            for x in rows if isinstance(x, dict) and str(x.get('status', '')).lower() not in ('done', 'complete', 'completed')][:200]


def apply_detected_mounts():
    cfg = read_config()
    found = detect_mounts()
    updates = {}
    for key in ('downloads_dir', 'library_dir', 'jellyfin_container_prefix'):
        if key in found and (not CONFIG.exists() or cfg.get(key) == DEFAULTS.get(key)):
            updates[key] = found[key]
    if updates:
        write_config(updates)
    return found



def request(url, path, token=None, method='GET', data=None, params=None, jellyfin=False):
    if params:
        path += '?' + urllib.parse.urlencode(params)
    headers = {'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'MediaBrowser Token="{token}"' if jellyfin else f'Bearer {token}'
    if data is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(data).encode('utf-8')
    req = urllib.request.Request(url.rstrip('/') + path, headers=headers, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'{path}: HTTP {e.code}' + (' (Zugriff auf diesen API-Endpunkt verweigert; Geräte-Token möglicherweise eingeschränkt)' if e.code == 403 else '')) from e


def config():
    if not CONFIG.exists():
        BASE.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(DEFAULTS, indent=2, ensure_ascii=False) + '\n')
        CONFIG.chmod(0o600)
        raise RuntimeError(f'Konfiguration angelegt: {CONFIG}. Bitte zuerst ausfuellen.')
    cfg = dict(DEFAULTS)
    cfg.update(json.loads(CONFIG.read_text()))
    if not cfg['jellyfin_api_key'] or not cfg['downtify_admin'] or not cfg['downtify_password']:
        raise RuntimeError('Jellyfin API-Key und Downtify Admin-Zugang fehlen')
    if not Path(cfg['downloads_dir']).is_dir():
        raise RuntimeError('Downtify-Downloadordner fehlt')
    library = Path(cfg['library_dir'])
    if not library.is_dir():
        if not library.parent.is_dir():
            raise RuntimeError('Stammverzeichnis-Elternordner fehlt')
        library.mkdir(mode=0o755)
    if Path(cfg['downloads_dir']).resolve() == Path(cfg['library_dir']).resolve():
        raise RuntimeError('Quelle und Ziel muessen verschieden sein')
    return cfg


def safe(s):
    if s is None:
        raise ValueError('Name fehlt')
    s = str(s).strip()
    if not s or s in ('.', '..') or '/' in s or '\\' in s or '\x00' in s or s.startswith('.'):
        raise ValueError('Ungueltiger Name')
    return s


def relative(s):
    p = Path(s)
    if p.is_absolute() or not p.parts or any(x in ('.', '..') for x in p.parts):
        raise ValueError('Unsicherer Dateipfad')
    return p



def download_relative(value, download_root):
    raw = str(value)
    if "\\" in raw or "\x00" in raw:
        raise ValueError('Unsicherer Dateipfad')
    p = Path(raw)
    root = Path(download_root).resolve()
    if p.is_absolute():
        if '..' in p.parts:
            raise ValueError('Unsicherer Dateipfad')
        if p.is_relative_to(root):
            p = p.relative_to(root)
        elif p.is_relative_to(Path('/downloads')):
            p = p.relative_to('/downloads')
        else:
            raise ValueError('Dateipfad ausserhalb des Downtify-Downloads')
    return relative(str(p))


def sha256(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def initdb():
    c = sqlite3.connect(DB)
    c.execute('CREATE TABLE IF NOT EXISTS moved (account TEXT, playlist TEXT, source TEXT, destination TEXT, digest TEXT, PRIMARY KEY(account, playlist, source))')
    c.execute('CREATE TABLE IF NOT EXISTS manifests (account TEXT, playlist TEXT, payload TEXT, PRIMARY KEY(account, playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS retry_queue (account TEXT, playlist TEXT, PRIMARY KEY(account, playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS archived_playlists (account TEXT, playlist TEXT, archive_id TEXT, jellyfin_id TEXT, restore_requested INTEGER DEFAULT 0, PRIMARY KEY(account, playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS cleanup_review (account TEXT, playlist TEXT, archive_sha256 TEXT, status TEXT, reason TEXT, PRIMARY KEY(account,playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS playlist_state (account TEXT, playlist TEXT, jellyfin_id TEXT, PRIMARY KEY(account, playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS sync_results (account TEXT, playlist TEXT, status TEXT, detail TEXT, updated_at TEXT, PRIMARY KEY(account, playlist))')
    c.execute('CREATE TABLE IF NOT EXISTS playlist_identity (account TEXT, source_id TEXT, storage_key TEXT, display_name TEXT, vaultune_uuid TEXT, PRIMARY KEY(account, source_id), UNIQUE(account, storage_key))')
    c.commit()
    return c


def login(cfg, account=None):
    d = request(cfg['downtify_url'], '/api/auth/token', method='POST', data={
        'username': cfg['downtify_admin'], 'password': cfg['downtify_password'],
        'device_name': 'Vaultune Bridge', 'platform': 'server'})
    token = d.get('token')
    if not token:
        raise RuntimeError('Downtify gab kein Token zurueck')
    return token


def jf(cfg, path, method='GET', data=None, params=None):
    return request(cfg['jellyfin_url'], path, cfg['jellyfin_api_key'], method, data, params, True)


def jellyfin_user(cfg, name):
    users = jf(cfg, '/Users')
    found = [u for u in users if u.get('Name', '').casefold() == name.casefold()]
    if len(found) != 1:
        raise RuntimeError(f'Jellyfin-Nutzer nicht eindeutig: {name}')
    return found[0]['Id']


def all_audio(cfg, user_id):
    result = []
    start = 0
    while True:
        d = jf(cfg, f'/Users/{user_id}/Items', params={
            'Recursive': 'true', 'IncludeItemTypes': 'Audio', 'Fields': 'Path',
            'StartIndex': start, 'Limit': 500})
        batch = d.get('Items', [])
        result.extend(batch)
        start += len(batch)
        if not batch or start >= d.get('TotalRecordCount', start):
            break
    return {x.get('Path'): x['Id'] for x in result if x.get('Path') and x.get('Id')}


def find_playlist(cfg, user_id, name):
    d = jf(cfg, f'/Users/{user_id}/Items', params={
        'Recursive': 'true', 'IncludeItemTypes': 'Playlist', 'Limit': 10000})
    matches = [x for x in d.get('Items', []) if x.get('Name', '').casefold() == name.casefold()]
    if len(matches) > 1:
        raise RuntimeError('Mehrere Jellyfin-Playlists mit gleichem Namen')
    return matches[0]['Id'] if matches else None


def playlist_items(cfg, pid, user_id):
    out = set()
    start = 0
    while True:
        d = jf(cfg, f'/Playlists/{pid}/Items', params={'UserId': user_id, 'StartIndex': start, 'Limit': 500})
        batch = d.get('Items', [])
        out.update(x['Id'] for x in batch if x.get('Id'))
        start += len(batch)
        if not batch or start >= d.get('TotalRecordCount', start):
            return out


def verify_report(cfg, token, name, files):
    d = request(cfg['downtify_url'], '/api/library/playlists/diagnostics', token,
                params={'name': name})
    if not isinstance(d, dict) or d.get('available') is not True:
        raise RuntimeError('Keine belastbare Downtify-Vollstaendigkeitsdiagnose')
    metrics = {x['key']: x for x in d.get('items', []) if isinstance(x, dict) and 'key' in x}
    needed = ('spotify_tracks', 'downloaded', 'physical_files', 'missing_files')
    if any(k not in metrics or not isinstance(metrics[k].get('count'), int) for k in needed):
        raise RuntimeError('Downtify-Diagnose unvollstaendig')
    counts = [metrics[k]['count'] for k in needed]
    if not (counts[0] > 0 and counts[0] == counts[1] == counts[2] == len(files) and counts[3] == 0):
        raise RuntimeError(f'Downtify meldet unvollstaendige Playlist: {dict(zip(needed, counts))}')
    if any(metrics[k].get('issues') for k in needed):
        raise RuntimeError('Downtify meldet Diagnoseprobleme')


def check_ready(cfg, token, pl, source_dir=None):
    name = safe(pl['name'])
    files = pl.get('files')
    if not isinstance(files, list) or not files or pl.get('count') != len(files):
        raise RuntimeError('Playlist-Dateiliste fehlt oder ist unvollstaendig')
    if len(set(files)) != len(files):
        raise RuntimeError('Wiederholte Titel: Verschieben nicht eindeutig')
    queue = request(cfg['downtify_url'], '/api/queue', token)
    if not isinstance(queue, list) or any(x.get('status') not in ('done', 'complete', 'completed') for x in queue):
        raise RuntimeError('Downtify-Queue noch aktiv, fehlerhaft oder unbekannt')
    verify_report(cfg, token, name, files)
    root = Path(source_dir or cfg['downloads_dir']).resolve()
    global_root = Path(cfg['downloads_dir']).resolve()
    if not root.is_relative_to(global_root):
        raise RuntimeError('Nutzerquelle ausserhalb des Downtify-Downloadpfads')
    sources = []
    for f in files:
        rel = download_relative(f, cfg['downloads_dir'])
        if rel.suffix.lower() not in AUDIO:
            raise RuntimeError('Playlist enthaelt Nicht-Audio-Datei')
        p = root / rel
        if not p.exists() and (global_root / rel).resolve().is_relative_to(root):
            p = global_root / rel
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root):
            raise RuntimeError(f'Datei fehlt oder unsicher: {rel}')
        st = p.stat()
        if st.st_size == 0 or time.time() - max(st.st_mtime, st.st_ctime) < cfg['settle_seconds']:
            raise RuntimeError(f'Datei noch nicht stabil: {rel}')
        sources.append((str(rel), p, st.st_size, st.st_mtime_ns, sha256(p)))
    return sources



def transfer_verified(src, dest, size, mtime_ns, digest):
    if dest.exists():
        raise RuntimeError(f'Zieldatei existiert bereits: {dest}')
    temp = dest.with_name('.vaultune-' + secrets.token_hex(12) + '.part')
    try:
        with src.open('rb') as reader, temp.open('xb') as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        if (src.stat().st_size != size or src.stat().st_mtime_ns != mtime_ns
                or sha256(src) != digest or temp.stat().st_size != size or sha256(temp) != digest):
            raise RuntimeError('Datei hat sich waehrend der Uebertragung geaendert oder Pruefsumme ungleich')
        if dest.exists():
            raise RuntimeError(f'Zieldatei inzwischen vorhanden: {dest}')
        os.rename(temp, dest)
        try:
            fd = os.open(dest.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass
    finally:
        if temp.exists():
            temp.unlink()


SCAN_LOCK = threading.Lock()
SCAN_MONITOR = {'thread': None, 'event': None, 'status': 'idle'}

def scan_task(cfg):
    tasks = jf(cfg, '/ScheduledTasks')
    if not isinstance(tasks, list):
        raise RuntimeError('Jellyfin ScheduledTasks: ungueltige Antwort')
    matches = [t for t in tasks if isinstance(t, dict) and str(t.get('Key', '')).casefold() == 'refreshlibrary']
    if len(matches) != 1:
        raise RuntimeError('Jellyfin Scan-Aufgabe RefreshLibrary nicht eindeutig gefunden')
    state = matches[0].get('State')
    if state not in ('Idle', 'Running', 'Cancelling'):
        raise RuntimeError('Jellyfin Scan-Status unbekannt: ' + str(state))
    return matches[0]

def monitor_scan(cfg, event):
    try:
        started = False
        for _ in range(30):
            task = scan_task(cfg)
            if task['State'] in ('Running', 'Cancelling'):
                started = True
                break
            time.sleep(0.5)
        if not started:
            LOG.warning('SCAN: Start nach 15 Sekunden nicht bestaetigt; keine Fertigmeldung angenommen')
            with SCAN_LOCK:
                SCAN_MONITOR['status'] = 'unconfirmed'
            return
        LOG.info('SCAN: Jellyfin meldet laufenden Bibliotheksscan')
        with SCAN_LOCK:
            SCAN_MONITOR['status'] = 'running'
        while True:
            if event.wait(60):
                return
            task = scan_task(cfg)
            if task['State'] == 'Idle':
                result = task.get('LastExecutionResult') or {}
                status = str(result.get('Status', ''))
                LOG.info('SCAN: Jellyfin meldet Idle; letzter Status: %s', status or 'unbekannt')
                with SCAN_LOCK:
                    SCAN_MONITOR['status'] = 'idle' if status.lower() == 'completed' else 'finished_unverified'
                return
    except Exception as exc:
        LOG.warning('SCAN: Status nicht verifizierbar: %s', exc)
        with SCAN_LOCK:
            SCAN_MONITOR['status'] = 'unknown'
    finally:
        event.set()

def trigger_scan(cfg):
    with SCAN_LOCK:
        thread = SCAN_MONITOR['thread']
        if thread is not None and thread.is_alive():
            return SCAN_MONITOR['event']
    try:
        current = scan_task(cfg)
        if current['State'] in ('Running', 'Cancelling'):
            LOG.info('SCAN: Jellyfin-Scan laeuft bereits, kein zweiter Start')
        else:
            jf(cfg, '/Library/Refresh', method='POST')
            LOG.info('SCAN: Jellyfin-Bibliotheksscan angefordert')
    except Exception as exc:
        LOG.warning('SCAN: Start/Status nicht bestaetigt: %s', exc)
        return None
    event = threading.Event()
    thread = threading.Thread(target=monitor_scan, args=(cfg, event), daemon=True)
    with SCAN_LOCK:
        SCAN_MONITOR.update(thread=thread, event=event, status='starting')
    thread.start()
    return event

def record_result(conn, user, playlist, status, detail):
    detail = str(detail)[:450]
    conn.execute('INSERT OR REPLACE INTO sync_results VALUES (?, ?, ?, ?, ?)',
                 (user, playlist, status, detail, time.strftime('%Y-%m-%d %H:%M:%S')))
    conn.commit()
    LOG.info('ERGEBNIS %s/%s: %s - %s', user, playlist, status, detail)

def archived_state(conn, user, name):
    return conn.execute('SELECT archive_id, jellyfin_id, restore_requested FROM archived_playlists WHERE account=? AND playlist=?',(safe(user),safe(name))).fetchone()


def m3u_candidates(cfg, name):
    root = Path(cfg['downloads_dir']).resolve()
    n = safe(name)
    return [root / n / (n + '.m3u'), root / 'Playlists' / (n + '.m3u')]


def archive_playlist(cfg, conn, account, name, pid, ready):
    user = safe(account['downtify_user'])
    root = Path(cfg['library_dir']).resolve()
    archive_root = root / '.vaultune-playlists'
    if archive_root.is_symlink() or not archive_root.resolve().is_relative_to(root):
        raise RuntimeError('Unsicherer Archivordner')
    known = archived_state(conn, user, name)
    identity = conn.execute('SELECT vaultune_uuid FROM playlist_identity WHERE account=? AND storage_key=?', (user,safe(name))).fetchone()
    aid = known[0] if known else (identity[0] if identity else str(uuid.uuid4()))
    folder = archive_root / aid
    if folder.is_symlink() or not folder.resolve().is_relative_to(archive_root):
        raise RuntimeError('Unsicherer Archivpfad')
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / 'playlist.m3u'
    # Build the archive from the actual verified Jellyfin target paths, never from unverified source entries.
    base = Path(account.get('custom_target') or root / safe(account['jellyfin_user'])).resolve()
    prefix = Path(account.get('custom_container_path') or cfg['jellyfin_container_prefix'])
    lines = ['#EXTM3U']
    for file in ready:
        f = Path(file).resolve()
        if not f.is_file() or not f.is_relative_to(base):
            raise RuntimeError('Archiv enthaelt unbekannte oder fehlende Zieldatei')
        jfpath = prefix / f.relative_to(base) if account.get('custom_target') else prefix / f.relative_to(root)
        lines.append(str(jfpath))
    if not ready:
        raise RuntimeError('Keine verifizierten Titel fuer Archiv vorhanden')
    temp = folder / ('.playlist-' + uuid.uuid4().hex + '.tmp')
    with temp.open('x',encoding='utf-8',newline='\n') as stream:
        stream.write('\n'.join(lines)+'\n')
        stream.flush()
        os.fsync(stream.fileno())
    expected_hash = sha256(temp)
    if dest.is_symlink():
        temp.unlink(missing_ok=True)
        raise RuntimeError('Archivziel ist ein Symlink')
    if dest.exists() and sha256(dest) != expected_hash:
        temp.unlink(missing_ok=True)
        raise RuntimeError('Bestehendes M3U-Archiv weicht ab; kein automatisches Ueberschreiben')
    os.replace(temp,dest)
    if sha256(dest) != expected_hash:
        raise RuntimeError('M3U-Archiv nach Schreiben nicht verifizierbar')
    directory_fd = os.open(str(folder), os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    conn.execute('INSERT OR REPLACE INTO archived_playlists VALUES (?,?,?,?,0)',(user,safe(name),aid,pid))
    conn.commit()
    conn.execute('INSERT OR REPLACE INTO cleanup_review (account,playlist,archive_sha256,status,reason) VALUES (?,?,?,?,?)',
                 (user,safe(name),expected_hash,'blocked','Downtify-API-Loeschung nicht sicher; Quelldateien bleiben erhalten'))
    conn.commit()
    LOG.info('ARCHIV %s/%s: %s',user,name,dest)
    # A source M3U is archived only if its display name identifies exactly one playlist.
    try:
        row=conn.execute('SELECT display_name FROM playlist_identity WHERE account=? AND storage_key=?',(user,safe(name))).fetchone()
        display=safe(row[0] if row else name)
        duplicates=conn.execute('SELECT COUNT(*) FROM playlist_identity WHERE display_name=?',(display,)).fetchone()[0]
        if row and duplicates==1:
            candidates=[p for p in m3u_candidates(cfg,display) if p.is_file() and not p.is_symlink()]
            if len(candidates)==1:
                source=candidates[0]
                source_root=Path(cfg['downloads_dir']).resolve()
                if source.resolve().is_relative_to(source_root):
                    original=folder/'downtify-original.m3u'
                    digest=sha256(source)
                    if original.is_symlink():
                        raise RuntimeError('Unsicheres Originalarchiv')
                    if original.exists():
                        if sha256(original)!=digest:
                            raise RuntimeError('Original-M3U weicht vom Archiv ab')
                    else:
                        import shutil
                        temporary=folder/('.source-'+uuid.uuid4().hex+'.tmp')
                        try:
                            with source.open('rb') as inp,temporary.open('xb') as out:
                                shutil.copyfileobj(inp,out)
                                out.flush();os.fsync(out.fileno())
                            if sha256(temporary)!=digest:
                                raise RuntimeError('Original-M3U konnte nicht verifiziert werden')
                            os.replace(temporary,original)
                        finally:
                            temporary.unlink(missing_ok=True)
                    if sha256(original)==digest and sha256(source)==digest:
                        source.unlink()
                        LOG.info('M3U QUELLE ARCHIVIERT: %s',source)
    except (OSError,ValueError,RuntimeError) as exc:
        LOG.warning('M3U-Quellarchivierung zurueckgestellt: %s',exc)
    return str(dest)

def process(cfg, conn, account, token, pl, shared, manual=False):
    dt_user = safe(account['downtify_user'])
    jf_name = safe(account['jellyfin_user'])
    name = safe(pl['name'])
    storage_key = safe(str(pl.get('_vaultune_key') or name))
    pl = saved_playlist(conn, dt_user, pl)
    files = pl.get('files') or []
    if not isinstance(files, list):
        raise RuntimeError('Ungueltige Dateiliste von Downtify')
    previous = conn.execute('SELECT source FROM moved WHERE account=? AND playlist=?', (dt_user, storage_key)).fetchall()
    paths = list(dict.fromkeys(str(x) for x in files if isinstance(x, str)))
    paths.extend(x[0] for x in previous if x[0] not in paths)
    if not paths:
        return ('Wartet auf Download', 'Downtify meldet noch keine Dateien')
    root = Path(cfg['library_dir']).resolve()
    source_root = Path(cfg['downloads_dir']).resolve()
    user_target = Path(account.get('custom_target') or (root / jf_name)).resolve()
    if not account.get('custom_target') and (user_target == root or not user_target.is_relative_to(root)):
        raise RuntimeError('Unsicherer Nutzerzielpfad')
    if account.get('custom_target') and not account.get('custom_container_path'):
        raise RuntimeError('Custom-Ziel ohne Jellyfin-Containerpfad')
    destdir = user_target
    if not destdir.resolve().is_relative_to(user_target):
        raise RuntimeError('Unsicherer Playlist-Zielpfad')
    uid = jellyfin_user(cfg, jf_name)
    archive = archived_state(conn, dt_user, storage_key)
    if archive and not archive[2] and not manual:
        # User deletion is intentional. Do not recreate or refill an archived playlist.
        return ('Archiviert', 'Bereits uebertragen; keine automatische Wiederherstellung')
    ready = []
    pending = []
    for f in paths:
        checkpoint()
        try:
            rel = download_relative(f, cfg['downloads_dir'])
            if rel.suffix.lower() not in AUDIO:
                pending.append(f + ': kein Audioformat')
                continue
            old = conn.execute('SELECT destination, digest FROM moved WHERE account=? AND playlist=? AND source=?', (dt_user, storage_key, f)).fetchone()
            dest = Path(old[0]) if old else destdir / rel.name
            if not old and dest.exists():
                # Two different source paths can have the same basename in one user folder.
                # Never overwrite the first title; choose a deterministic alternate name.
                recorded = conn.execute('SELECT source FROM moved WHERE destination=? LIMIT 1', (str(dest),)).fetchone()
                if recorded and recorded[0] != f:
                    suffix = hashlib.sha256(str(rel).encode('utf-8')).hexdigest()[:12]
                    dest = destdir / (rel.stem + '__' + suffix + rel.suffix)
            if not dest.resolve().is_relative_to(user_target):
                raise RuntimeError('Ziel ausserhalb Nutzerordner')
            if old and dest.is_file() and sha256(dest) == old[1]:
                ready.append(dest)
                continue
            source = source_root / rel
            if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(source_root):
                pending.append(f + ': Download fehlt noch')
                continue
            st = source.stat()
            if st.st_size <= 0 or time.time() - max(st.st_mtime, st.st_ctime) < cfg['settle_seconds']:
                pending.append(f + ': Download noch nicht stabil')
                continue
            digest = sha256(source)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                if not old:
                    claimed = conn.execute('SELECT source FROM moved WHERE destination=? LIMIT 1', (str(dest),)).fetchone()
                    if claimed and claimed[0] != f:
                        pending.append(f + ': Ziel ist bereits einem anderen Titel zugeordnet')
                        continue
                if not dest.is_file() or dest.stat().st_size != st.st_size or sha256(dest) != digest:
                    pending.append(f + ': Zielkonflikt, nicht ueberschrieben')
                    continue
            else:
                transfer_verified(source, dest, st.st_size, st.st_mtime_ns, digest)
            conn.execute('INSERT OR REPLACE INTO moved VALUES (?, ?, ?, ?, ?)', (dt_user, storage_key, f, str(dest), digest))
            conn.commit()
            ready.append(dest)
            LOG.info('KOPIERT %s -> %s', source, dest)
        except StopRequested:
            raise
        except Exception as exc:
            pending.append(f + ': ' + str(exc))
            LOG.warning('TITEL OFFEN %s/%s: %s: %s', dt_user, name, f, exc)
    if pending:
        LOG.info('OFFEN %s/%s: %d Titel werden spaeter erneut versucht', dt_user, name, len(pending))
    if not ready:
        return ('Wartet auf Download', f'{len(pending)} Titel offen; noch keine nutzbare Datei')
    progress('Jellyfin Bibliotheksscan', f'{jf_name} / {name}')
    scan_event = trigger_scan(cfg)
    container_base = account.get('custom_container_path') if account.get('custom_target') else None
    expected = [str(Path(container_base) / p.relative_to(user_target) if container_base else Path(cfg['jellyfin_container_prefix']) / p.relative_to(root)) for p in ready]
    if cfg.get('wait_for_scan', False) and scan_event is not None:
        progress('Jellyfin Scan', 'Auf Scan-Ende warten (optional)')
        if not scan_event.wait(max(1, int(cfg.get('scan_wait_seconds', 600)))):
            LOG.info('SCAN: Wartezeit abgelaufen; fehlende Titel folgen im naechsten Durchgang')
    available = all_audio(cfg, uid)
    ids = list(dict.fromkeys(available[p] for p in expected if p in available))
    if not ids:
        return ('Wartet auf Jellyfin', f'{len(ready)} Dateien kopiert; noch nicht indexiert')
    if len(ids) < len(expected):
        LOG.info('OFFEN %s/%s: %d Titel noch nicht indexiert', dt_user, name, len(expected)-len(ids))
    progress('Playlist aktualisieren', f'{jf_name} / {name}')
    pid = None if storage_key.startswith('@id-') else find_playlist(cfg, uid, name)
    known = conn.execute('SELECT jellyfin_id FROM playlist_state WHERE account=? AND playlist=?', (dt_user, storage_key)).fetchone()
    if known and known[0]:
        pid = known[0]
    if manual and pid:
        try:
            jf(cfg, f'/Playlists/{pid}/Items', params={'UserId':uid,'Limit':1})
        except RuntimeError as exc:
            if 'HTTP 404' not in str(exc):
                raise
            pid = None
    if archive and archive[2] and not pid:
        LOG.info('MANUELL: Wiederherstellung von %s/%s angefordert',dt_user,name)
    if known and pid and known[0] != pid:
        raise RuntimeError('Playlist-ID wurde extern geaendert; keine neue Playlist erstellt')
    if not pid and known and not manual:
        raise RuntimeError('Gespeicherte Jellyfin-Playlist fehlt; keine automatische Wiederherstellung')
    if not pid:
        d = jf(cfg, '/Playlists', method='POST', data={'Name': name, 'UserId': uid, 'IsPublic': False, 'MediaType': 'Audio', 'Ids': ids})
        pid = d.get('Id') if isinstance(d, dict) else None
        if not pid:
            raise RuntimeError('Jellyfin hat keine Playlist-ID zurueckgegeben')
    else:
        existing = playlist_items(cfg, pid, uid)
        missing = [x for x in ids if x not in existing]
        for n in range(0, len(missing), 100):
            jf(cfg, f'/Playlists/{pid}/Items', method='POST', params={'Ids': ','.join(missing[n:n+100]), 'UserId': uid})
    # A successful POST is not proof that Jellyfin has persisted every item.
    confirmed = playlist_items(cfg, pid, uid)
    missing_after_post = [x for x in ids if x not in confirmed]
    if missing_after_post:
        for n in range(0, len(missing_after_post), 100):
            jf(cfg, f'/Playlists/{pid}/Items', method='POST', params={'Ids': ','.join(missing_after_post[n:n+100]), 'UserId':uid})
        confirmed = playlist_items(cfg, pid, uid)
    unconfirmed = [item for item in ids if item not in confirmed]
    conn.execute('INSERT OR REPLACE INTO playlist_state VALUES (?, ?, ?)', (dt_user, storage_key, pid))
    conn.commit()
    if unconfirmed:
        LOG.warning('OFFEN %s/%s: %d Playlist-Eintraege noch nicht von Jellyfin bestaetigt', dt_user, name, len(unconfirmed))
        return ('Wartet auf Jellyfin', f'{len(unconfirmed)} Playlist-Eintraege noch nicht bestaetigt; naechster Lauf versucht erneut')
    LOG.info('FERTIG %s/%s: %d verfuegbare Titel integriert; %d offen', jf_name, name, len(ids), len(pending))
    outstanding = len(pending) + max(0, len(expected)-len(ids))
    if not outstanding:
        if manual and archive:
            conn.execute('UPDATE archived_playlists SET jellyfin_id=?,restore_requested=0 WHERE account=? AND playlist=?', (pid,dt_user,storage_key))
            conn.commit()
        else:
            archive_playlist(cfg, conn, account, storage_key, pid, ready)
    return ('Teilweise' if outstanding else 'Fertig', f'{len(ids)} Titel in Jellyfin, {outstanding} offen')


def dt_playlists(cfg, token):
    rows = request(cfg['downtify_url'], '/playlists', token)
    if not isinstance(rows, list):
        raise RuntimeError('Downtify-Playlistantwort ungueltig')
    return rows


def playlist_file_paths(value):
    result = []
    visited = 0
    def walk(item, depth=0):
        nonlocal visited
        visited += 1
        if visited > 100000 or depth > 24:
            raise ValueError('Downtify-Dateiliste zu tief oder zu gross')
        if isinstance(item, str):
            if item.strip():
                result.append(item)
        elif isinstance(item, (list, tuple)):
            for entry in item:
                walk(entry, depth + 1)
        elif isinstance(item, dict):
            for key in ('path', 'file_path', 'relative_path', 'filename'):
                if isinstance(item.get(key), str):
                    walk(item[key], depth + 1)
                    return
    walk(value)
    return list(dict.fromkeys(result))


def source_playlist_id(playlist):
    for field in ('id', 'uuid', 'playlist_id'):
        value = playlist.get(field)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return field + ':' + str(value).strip()
    return None


def identity_playlist(conn, user, playlist, duplicates=False):
    name = safe(str(playlist['name']))
    sid = source_playlist_id(playlist)
    if not sid:
        if duplicates or conn.execute('SELECT 1 FROM playlist_identity WHERE account=? AND display_name=? LIMIT 1', (user,name)).fetchone():
            raise ValueError('Playlist ohne Quell-ID kann nicht eindeutig zugeordnet werden')
        return {**playlist, '_vaultune_key': name}
    row = conn.execute('SELECT storage_key, display_name FROM playlist_identity WHERE account=? AND source_id=?', (user, sid)).fetchone()
    if row:
        if row[1] != name:
            conn.execute('UPDATE playlist_identity SET display_name=? WHERE account=? AND source_id=?', (name,user,sid))
            conn.commit()
        return {**playlist, '_vaultune_key': row[0]}
    legacy = any(conn.execute('SELECT 1 FROM ' + table + ' WHERE account=? AND playlist=? LIMIT 1', (user,name)).fetchone() for table in ('moved','manifests','archived_playlists','playlist_state','retry_queue'))
    if duplicates and legacy:
        raise ValueError('Gleichnamige Alt-Playlist nicht eindeutig zuordenbar; keine automatische Migration')
    # Preserve existing name-based history for unambiguous legacy playlists.
    key = name if legacy else '@id-' + hashlib.sha256((user + '\0' + sid).encode()).hexdigest()[:24]
    conn.execute('INSERT INTO playlist_identity VALUES (?,?,?,?,?)', (user,sid,key,name,str(uuid.uuid4())))
    conn.commit()
    return {**playlist, '_vaultune_key': key}


def saved_playlist(conn, user, playlist, persist=True):
    name = str(playlist.get('name') or '')
    current = playlist_file_paths(playlist.get('files') or [])
    key = (str(user), safe(str(playlist.get('_vaultune_key') or name)))
    row = conn.execute('SELECT payload FROM manifests WHERE account=? AND playlist=?', key).fetchone()
    previous = []
    if row:
        try:
            previous = playlist_file_paths(json.loads(row[0]))
        except (ValueError, TypeError):
            previous = []
    completed = playlist_file_paths([r[0] for r in conn.execute('SELECT source FROM moved WHERE account=? AND playlist=?', key)])
    merged = list(dict.fromkeys(previous + current + completed))
    if persist and merged and merged != previous:
        conn.execute('INSERT OR REPLACE INTO manifests VALUES (?,?,?)', (*key, json.dumps(merged, ensure_ascii=False)))
        conn.commit()
    return {**playlist, 'files': merged}


def pending_playlists(conn, user, live, persist=True):
    result = []
    names = set()
    for p in live:
        if not isinstance(p, dict) or not p.get('name'):
            continue
        result.append(saved_playlist(conn, user, p, persist))
        names.add(safe(p['name']))
    for (name,) in conn.execute('SELECT playlist FROM retry_queue WHERE account=?', (user,)):
        if name not in names:
            result.append(saved_playlist(conn, user, {'name':name,'owner':user,'files':[]}, persist))
    return result

def cycle(cfg, conn, dry=False):
    progress('Downtify API', 'Playlists abrufen')
    token = login(cfg)
    playlists = dt_playlists(cfg, token)
    for account in cfg['accounts']:
        if not account.get('enabled') or not account.get('jellyfin_user'):
            continue
        username = account['downtify_user']
        live_own = [p for p in playlists if isinstance(p, dict) and str(p.get('owner', '')).strip() == str(username).strip() and not p.get('liked')]
        counts = {}
        for entry in live_own:
            if entry.get('name'):
                key = safe(str(entry['name']))
                counts[key] = counts.get(key, 0) + 1
        ambiguous = {name for name, count in counts.items() if count > 1}
        id_sets = {name: [source_playlist_id(p) for p in live_own if p.get('name') and safe(str(p['name'])) == name] for name in ambiguous}
        blocked = {name for name, ids in id_sets.items() if None in ids or len(set(ids)) != len(ids)}
        # Legacy name-based records cannot be assigned to one of several IDs without evidence.
        for name in sorted(blocked):
            detail = 'Mehrere Downtify-Playlists mit gleichem Namen; eindeutige Quell-ID erforderlich'
            LOG.error('FEHLER %s/%s: %s', username, name, detail)
            record_result(conn, username, name, 'Fehler', detail)
        own = []
        for entry in live_own:
            if not entry.get('name') or safe(str(entry['name'])) in blocked:
                continue
            try:
                identified = identity_playlist(conn, username, entry, safe(str(entry['name'])) in ambiguous)
                own.append(saved_playlist(conn, username, identified))
            except (ValueError, TypeError, sqlite3.Error) as exc:
                LOG.error('FEHLER %s/%s: Playlist-Daten nicht lesbar: %s', username, entry.get('name'), exc)
                record_result(conn, username, entry.get('name'), 'Fehler', 'Playlist-Daten nicht lesbar: ' + str(exc))
        names = {safe(str(p.get('_vaultune_key') or p.get('name', ''))) for p in own}
        for (name,) in conn.execute('SELECT playlist FROM retry_queue WHERE account=?', (username,)):
            if name not in names and name not in ambiguous:
                try:
                    row = conn.execute('SELECT display_name FROM playlist_identity WHERE account=? AND storage_key=?', (username,name)).fetchone()
                    own.append(saved_playlist(conn, username, {'name':row[0] if row else name,'_vaultune_key':name,'owner':username,'files':[]}))
                except (ValueError, TypeError, sqlite3.Error) as exc:
                    LOG.error('FEHLER %s/%s: Gespeicherte Playlist nicht lesbar: %s', username, name, exc)
        LOG.info('API AKTUELL %s: %d Playlists, %d fuer diesen Nutzer', username, len(playlists), len(own))
        for p in own:
            LOG.info('API PLAYLIST %s/%s: %d gemeldete Dateien', username, p.get('name', ''), len(p.get('files') or []))
        shared = {}
        for pl in playlists:
            if not isinstance(pl, dict):
                continue
            for f in playlist_file_paths(pl.get('files') or []):
                shared[f] = shared.get(f, 0) + 1
        for pl in own:
            checkpoint()
            if not dry and archived_state(conn,username,safe(pl.get('_vaultune_key') or pl.get('name'))) and not archived_state(conn,username,safe(pl.get('_vaultune_key') or pl.get('name')))[2]:
                continue
            progress('Playlist prüfen', f"{username} / {pl.get('name', '')}")
            try:
                if dry:
                    paths = pl.get('files') or []
                    ready = 0
                    for f in paths:
                        try:
                            rel = download_relative(f, cfg['downloads_dir'])
                            src = Path(cfg['downloads_dir']).resolve() / rel
                            prior = conn.execute('SELECT destination FROM moved WHERE account=? AND playlist=? AND source=?', (username, pl.get('_vaultune_key') or pl['name'], str(rel))).fetchone()
                            if prior and Path(prior[0]).is_file():
                                ready += 1
                            elif src.is_file() and not src.is_symlink() and src.stat().st_size > 0 and time.time() - max(src.stat().st_mtime, src.stat().st_ctime) >= cfg['settle_seconds']:
                                ready += 1
                        except (ValueError, OSError):
                            pass
                    LOG.info('PRUEFUNG %s/%s: %d von %d vorhandenen Playlist-Titeln bereit', username, pl['name'], ready, len(paths))
                else:
                    result = process(cfg, conn, account, token, pl, shared)
                    record_result(conn, username, pl.get('_vaultune_key') or pl.get('name', ''), *result)
                    if result[0] == 'Fertig':
                        conn.execute('DELETE FROM retry_queue WHERE account=? AND playlist=?',(username,safe(pl.get('_vaultune_key') or pl.get('name',''))))
                        conn.commit()
                    progress('Playlist verarbeitet', f"{username} / {pl.get('name', '')}: {result[0]}")
            except StopRequested:
                raise
            except Exception as e:
                STATE['warning'] = f"{username}/{pl.get('name')}: {e}"
                record_result(conn, username, pl.get('_vaultune_key') or pl.get('name', ''), 'Fehler', str(e))
                LOG.warning('FEHLER %s/%s: %s', username, pl.get('name'), e)
                threading.Thread(target=push_error,args=(f"{username}/{pl.get('name')}: {e}",),daemon=True).start()
                progress('Playlist uebersprungen', f"{username} / {pl.get('name')}: {e}")


PAGE = r'''<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Vaultune Bridge</title><link rel="manifest" href="/manifest.webmanifest"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="theme-color" content="#151b25"><style>
:root{color-scheme:dark;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:#0d1420;color:#edf4fa}
*{box-sizing:border-box}body{margin:0;background:#0d1420;font-size:14px;line-height:1.5}button,input,select{font:inherit}button{cursor:pointer;border:1px solid #40556c;background:#26384e;color:#edf4fa;padding:10px 14px;border-radius:9px}button:hover:not(:disabled){background:#324a61}button:disabled{opacity:.5;cursor:not-allowed}button.primary,button.active{background:#087e77;border-color:#087e77;color:#fff}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid #6bddd2;outline-offset:2px}
[hidden]{display:none!important}header{border-bottom:1px solid #29394b;background:#121e30;padding:17px 22px}.header-inner{max-width:1050px;margin:auto;display:flex;justify-content:space-between;align-items:center}.brand h1{font-size:21px;letter-spacing:-.5px;margin:0}.brand small{color:#94a9bd}.versionlabel{color:#93aabd;font-size:12px}
main{max-width:1050px;margin:0 auto;padding:20px 18px}#notice{white-space:pre-wrap;color:#9ce9d9;margin:0 0 14px}#notice:empty{display:none}#notice:not(:empty){background:#113a3b;padding:12px;border-radius:9px}
.mainstate{display:flex;gap:12px;align-items:center;border:1px solid #2b4054;background:#16263a;padding:14px 16px;border-radius:11px;margin-bottom:16px}.mainstate .statecopy{flex:1;min-width:0}.mainstate strong{display:block;font-size:15px}.mainstate small{display:block;color:#9cb0c4;overflow-wrap:anywhere}.dot{width:10px;height:10px;border-radius:50%;background:#7b8d9f;flex:none}.dot.ok{background:#42c6a0}.dot.warn{background:#edbe6d}.dot.bad{background:#ed8888}
.workspace{display:grid;grid-template-columns:185px minmax(0,1fr);gap:18px;align-items:start}nav#tabs{display:grid;gap:5px;padding:7px;background:#142136;border:1px solid #293b50;border-radius:12px}nav#tabs button{width:100%;text-align:left;background:transparent;border:0;color:#a7b9ca;font-weight:600;padding:11px 13px}nav#tabs button.active{background:#124448;color:#86e5d9}
section{display:none;min-width:0}section.active{display:block}.panel{border:1px solid #2b4054;background:#162439;border-radius:12px;padding:22px;margin-bottom:15px}h2{font-size:20px;margin:0 0 6px;letter-spacing:-.4px}h3{font-size:15px;margin:20px 0 9px}p{margin:0 0 15px}.muted{color:#9cb0c4}.note{color:#e9c88b}.sectionhead{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px}.sectionhead p{margin:4px 0}.badge{font-size:12px;color:#8edbd1}.row{display:flex;gap:9px;align-items:center;flex-wrap:wrap}.fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 14px}label{display:block;color:#b9c8d7;font-size:13px;margin:8px 0}input,select{display:block;width:100%;padding:10px 11px;margin-top:5px;background:#0e1929;color:#f2f6fa;border:1px solid #3a5067;border-radius:8px}input[type=checkbox]{display:inline;width:auto;margin:0 7px 0 0}.inline{white-space:nowrap}.toolbar,.actionbar{display:flex;justify-content:flex-end;gap:9px;margin-top:16px}.stack{display:grid;gap:8px}.entry{padding:12px 0;border-bottom:1px solid #2d4053}.entry:last-child{border-bottom:0}.entry strong{font-weight:650}.entry .fields{flex:1}.userlist .entry{display:grid;grid-template-columns:minmax(100px,1fr) minmax(190px,2fr) auto;gap:10px;align-items:center}.userlist .entry .advanced{grid-column:1/-1}.userlist .entry label{margin:0}.userlist .entry .fields{display:block}.userlist .entry .fields label{display:block}.userlist .entry select{width:100%}.userlist .entry .inline{font-size:13px}.advanced{color:#a9bfd0;font-size:13px}.advanced summary{cursor:pointer;padding:7px 0}.danger button{border-color:#995b5b;color:#ffbaba}.compactrow{display:flex;justify-content:space-between;gap:14px;align-items:center;border-bottom:1px solid #304358;padding:11px 0}.compactrow small{color:#9cb0c4;display:block}.logrow{padding:11px 13px;background:#0f1d2e;border-left:3px solid #49627a;border-radius:6px;overflow-wrap:anywhere;font-size:12px}.logrow.bad{border-color:#e68a8a}.logrow.good{border-color:#58c5a6}.statusbar{font-size:12px;color:#a4bacd;padding:8px 0 12px}.inventory{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.inventory-card{background:#111e30;border:1px solid #2c4054;border-radius:10px;padding:14px;min-width:0}.inventory-card .stack{max-height:380px;overflow:auto}.inventory-card .entry{font-size:13px;overflow-wrap:anywhere}.inventory-card .entry strong{display:block}.inventory-card .entry .muted{font-size:12px}.runbox{display:flex;justify-content:space-between;gap:16px;align-items:center}.runbox p{margin:0}.runbox button{flex:none}#jobsteps{max-height:240px;overflow:auto}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0c1726;border-radius:8px;padding:12px;max-height:350px;overflow:auto}#wizard{border-color:#128c85}
@media(max-width:800px){.workspace{grid-template-columns:1fr;gap:12px}nav#tabs{grid-template-columns:repeat(5,minmax(0,1fr));gap:3px}nav#tabs button{text-align:center;padding:11px 4px;font-size:12px}.inventory{grid-template-columns:1fr}.panel{padding:16px}}
@media(max-width:560px){main{padding:14px 12px}header{padding:13px}.versionlabel{display:none}nav#tabs{grid-template-columns:repeat(2,minmax(0,1fr))}.fields{grid-template-columns:1fr}.userlist .entry{grid-template-columns:1fr;gap:8px}.userlist .entry .advanced{grid-column:1}.sectionhead{flex-wrap:wrap}.mainstate{flex-wrap:wrap}.mainstate button{margin-left:auto}.runbox{align-items:stretch;flex-direction:column}.runbox button{width:100%}.compactrow{align-items:flex-start;flex-direction:column}}

/* v2.1: mobile clarity and live inventory */
@media(max-width:640px){nav#tabs{grid-template-columns:repeat(2,minmax(0,1fr));gap:5px}nav#tabs button{font-size:13px;min-height:43px;padding:10px 8px}.userlist .entry{padding:11px 0;grid-template-columns:minmax(0,1fr) auto;gap:8px 12px}.userlist .entry>strong{grid-column:1;font-size:14px}.userlist .entry>.inline{grid-column:2;grid-row:1}.userlist .entry>.fields{grid-column:1/-1}.userlist .entry>.advanced{grid-column:1/-1}.userlist .entry select{margin-top:3px}.userlist .entry label{font-size:12px}.panel{padding:14px}.mainstate{padding:12px}.inventory-card{padding:12px}.inventory-card .entry{padding:9px 0}.actionbar{flex-wrap:wrap}.actionbar button{flex:1 1 auto}}
@media(max-width:380px){.brand h1{font-size:19px}.mainstate strong{font-size:14px}}
.scan-option{display:flex;align-items:center;gap:8px;margin:16px 0}.scan-option input{margin:0;flex:none}
/* V2.2 compact mobile layout */
@media(max-width:720px){main{padding:10px}.workspace{gap:9px}.panel{padding:13px;margin-bottom:9px}header{padding:11px 13px}nav#tabs{grid-template-columns:repeat(2,minmax(0,1fr));gap:4px;padding:5px}nav#tabs button{font-size:12px;padding:10px 6px;min-height:40px}.userlist .entry{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px 9px;padding:11px 0}.userlist .entry>strong{grid-column:1;grid-row:1;font-size:14px}.userlist .entry>.inline{grid-column:2;grid-row:1;font-size:12px}.userlist .entry>.fields{grid-column:1/-1;grid-row:2}.userlist .entry>.advanced{grid-column:1/-1}.userlist .entry .fields label{font-size:12px}.userlist .entry select{margin-top:4px}.sectionhead{gap:7px}.inventory-card{padding:10px}.inventory-card .entry{padding:8px 0}.actionbar{display:grid;grid-template-columns:1fr 1fr;gap:7px}.actionbar button{padding:10px 7px}.mainstate{padding:11px 12px;margin-bottom:10px}}
@media(max-width:370px){nav#tabs button{font-size:11px}.actionbar{grid-template-columns:1fr}}

.syncsummary{font-size:12px;margin-top:14px;padding:10px 0;border-top:1px solid #304358}.syncrow{display:flex;justify-content:space-between;gap:10px;align-items:flex-start;border-bottom:1px solid #304358;padding:10px 0}.syncrow strong{font-size:13px}.syncrow small{display:block;color:#9fb3c5;font-size:12px;overflow-wrap:anywhere}.syncrow .badge{flex:none;max-width:105px;text-align:right}
@media(max-width:720px){.workspace{gap:8px}nav#tabs{grid-template-columns:repeat(2,minmax(0,1fr));gap:4px}.userlist .entry{border-bottom:1px solid #2b3c50}.userlist .entry>.fields{margin-top:2px}.userlist .entry>.advanced{font-size:12px}.userlist .entry select{font-size:14px}.panel h2{font-size:18px}.sectionhead p{font-size:12px}.syncrow{gap:7px}.syncrow .badge{max-width:90px}}

.manual-actions{display:flex;flex-wrap:wrap;gap:9px;margin:16px 0}.manual-actions button{flex:1 1 170px}#manual .advanced{border-top:1px solid #33475b;padding-top:12px}#manual .advanced button{display:block;margin:9px 0;width:100%;text-align:left}.workspace{grid-template-columns:170px minmax(0,1fr)}
@media(max-width:720px){main{padding:10px 10px 30px}.workspace{display:block}nav#tabs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px;margin-bottom:12px}nav#tabs button{font-size:12px;text-align:center;min-height:43px}.panel{padding:14px;border-radius:10px}.userlist .entry{padding:10px 0}.userlist .entry select{min-height:42px}.manual-actions{display:grid;grid-template-columns:1fr}.manual-actions button{width:100%}.syncrow .badge{font-size:11px}.mainstate{margin-bottom:12px}}

:root{color-scheme:light;background:#f5f5f7;color:#1d1d1f;font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif}
body{background:#f5f5f7;color:#1d1d1f}header{background:#fff;border-color:#e5e5ea}main{max-width:1050px}.panel,.mainstate,nav#tabs,.inventory-card{background:#fff;color:#1d1d1f;border:1px solid #e5e5ea;border-radius:18px;box-shadow:0 2px 14px rgba(0,0,0,.025)}nav#tabs button{color:#636366;border-radius:12px}nav#tabs button.active{background:#e9f4f2;color:#087f73}.muted,.panel p,.statecopy small{color:#6e6e73}input,select{background:#fff;color:#1d1d1f;border:1px solid #d1d1d6;border-radius:10px}button{border-radius:11px}.primary{background:#087f73;color:white}.entry,.syncrow{border-color:#e5e5ea}.badge{background:#f2f2f7;color:#48484a}.library-tools{margin:14px 0;background:#fff;border:1px solid #e5e5ea;border-radius:16px;padding:12px}.library-tools>summary{cursor:pointer;font-weight:650;padding:8px}.embedded-manual{display:block!important}.embedded-manual .panel{box-shadow:none;border:0;padding:10px}.preview-head{font-weight:650;margin-top:20px;padding:10px 0;border-bottom:1px solid #e5e5ea}.preview-head span{float:right;font-weight:400}
@media(max-width:720px){main{padding:10px 12px 35px}.workspace{display:block}nav#tabs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));padding:5px;gap:3px;position:sticky;top:4px;z-index:5}nav#tabs button{font-size:13px;min-height:44px}.panel{border-radius:16px;padding:15px}.userlist .entry{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px}.userlist .entry>.fields{grid-column:1/-1}.syncrow{align-items:center}.syncrow .badge{font-size:11px}}

/* Vaultune V6 - compact dark native-inspired UI */
:root{color-scheme:dark!important;background:#090b10!important;color:#f3f5f9!important;font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",Inter,system-ui,sans-serif!important}
body{background:#090b10!important;color:#f3f5f9!important;letter-spacing:-.01em}
header{background:#090b10!important;border-bottom:1px solid #242a35!important;padding:14px 18px}
.brand h1{font-size:20px;font-weight:700}.brand small,.versionlabel{color:#8e97a8!important}
main{max-width:1050px;padding:18px 16px 36px}.workspace{grid-template-columns:174px minmax(0,1fr);gap:18px}
.panel,.mainstate,nav#tabs,.inventory-card,.library-tools{background:#151922!important;color:#f3f5f9!important;border:1px solid #292f3c!important;box-shadow:none!important;border-radius:17px!important}
.panel{padding:19px}.panel h2{font-size:19px;letter-spacing:-.035em;margin:0 0 9px}.panel h3{font-size:14px}
nav#tabs{padding:7px;gap:3px}nav#tabs button{background:transparent!important;border:0!important;color:#a0a9b9!important;font-weight:600;border-radius:11px!important;padding:12px 13px}
nav#tabs button.active{background:#25332f!important;color:#79dec2!important}
button{background:#252c38!important;color:#f0f3f7!important;border:1px solid #394251!important;border-radius:11px!important;min-height:40px}
button.primary{background:#168d75!important;border-color:#168d75!important;color:white!important;font-weight:650}
button:disabled{opacity:.42}input,select{background:#10141c!important;color:#f3f5f9!important;border:1px solid #384050!important;border-radius:11px!important;min-height:43px}
.muted,.panel p,.statecopy small,.entry small{color:#9aa5b5!important}.badge{background:#252d38!important;color:#d4dae3!important;border:0!important;border-radius:9px!important}
.entry,.syncrow{border-color:#2b3240!important}.syncrow{padding:12px 2px}.syncrow strong{font-weight:600}.syncrow small{color:#9aa5b5!important}
#activityrows{max-height:310px;overflow:auto;overscroll-behavior:contain;scrollbar-width:thin}.logrow{padding:11px 13px;margin:5px 0;border-radius:10px;font-size:12px;line-height:1.4;overflow-wrap:anywhere}
#log{max-height:260px!important;overflow:auto!important;white-space:pre-wrap;overflow-wrap:anywhere;background:#0d1119;border:1px solid #303848;border-radius:10px;padding:12px;font-size:11px}
#jobsteps{max-height:230px;overflow:auto;scrollbar-width:thin}#previewrows{max-height:430px;overflow:auto;scrollbar-width:thin}
#notice:not(:empty){background:#183a34!important;color:#a6f4dc!important}.library-tools{padding:12px!important}.library-tools>summary{color:#e8eef6}.embedded-manual .panel{background:transparent!important;border:0!important}
#userrows .entry{padding:14px 0}#userrows label{color:#b6c1cf}#userrows .advanced{margin-top:3px}
@media(max-width:720px){
 body{padding-bottom:calc(82px + env(safe-area-inset-bottom))}
 header{padding:11px 16px}.brand h1{font-size:19px}.brand small{font-size:11px}
 main{padding:12px 12px 18px}.workspace{display:block}
 nav#tabs{position:fixed!important;bottom:0;top:auto!important;left:0;right:0;z-index:50;display:grid!important;grid-template-columns:repeat(5,minmax(0,1fr))!important;gap:2px!important;border-radius:17px 17px 0 0!important;padding:8px 5px calc(8px + env(safe-area-inset-bottom))!important;background:#151922!important;box-shadow:0 -12px 32px #0008!important;margin:0!important}
 nav#tabs button{font-size:10px!important;min-height:49px!important;padding:8px 2px!important;text-align:center!important;line-height:1.15;overflow-wrap:anywhere}
 .panel,.mainstate{padding:15px!important;border-radius:15px!important}.panel h2{font-size:18px}
 .mainstate{gap:8px}.statecopy small{font-size:12px}.mainstate button{font-size:12px;padding:7px 10px}
 .inventory{display:grid;grid-template-columns:1fr!important}.userlist .entry{grid-template-columns:minmax(0,1fr) auto!important}
 .runbox{display:flex;flex-direction:column;gap:9px}.runbox button{width:100%}
 #activityrows{max-height:245px}.logrow{font-size:11px}.syncrow{gap:7px}.syncrow .badge{max-width:92px;font-size:10px}
}
.preview-actions{display:flex;flex-direction:column;align-items:flex-end;gap:6px;min-width:100px}.preview-actions button{font-size:11px;min-height:31px;padding:5px 8px;white-space:nowrap}.preview-actions .badge{font-size:10px}
@media(max-width:720px){.preview-actions{min-width:88px}.preview-actions button{font-size:10px;padding:5px 6px}}
.job-actions{display:flex;gap:8px;margin:10px 0}.job-actions button{flex:1}#activityrows{max-height:260px;overflow:auto}#issues{max-height:230px;overflow:auto}
@media(max-width:720px){#activityrows{max-height:220px}.job-actions button{min-height:45px}}

@media(max-width:430px){
 header{padding:8px 12px!important}.brand h1{font-size:17px!important}.brand small{display:none}.versionlabel{display:none!important}
 main{padding:9px 10px 18px!important}.panel{padding:12px!important;border-radius:13px!important;margin-bottom:9px!important}
 .panel h2{font-size:17px!important;margin-bottom:7px}.mainstate{padding:10px 12px!important;margin-bottom:9px!important}
 .mainstate .statecopy small{font-size:11px!important;line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
 #stateaction{padding:6px 8px!important;min-height:34px!important;font-size:11px!important}
 nav#tabs{grid-template-columns:repeat(5,minmax(0,1fr))!important;padding:6px 3px calc(6px + env(safe-area-inset-bottom))!important}
 nav#tabs button{font-size:10px!important;letter-spacing:-.025em;min-height:44px!important;padding:6px 1px!important}
 .runbox p{font-size:12px!important;line-height:1.35}.runbox{gap:8px}.runbox button{min-height:43px}
 .preview-head{font-size:13px;margin-top:12px;padding:8px 0}.preview-head span{font-size:11px}
 #previewrows{max-height:310px!important;overflow-y:auto}.syncrow{padding:9px 0!important;gap:6px!important}
 .syncrow>div:first-child{min-width:0;flex:1}.syncrow strong{font-size:12px!important;display:block;overflow-wrap:anywhere}
 .syncrow small{font-size:10px!important;line-height:1.35}.preview-actions{min-width:80px!important;max-width:96px}
 .preview-actions button{font-size:10px!important;white-space:normal!important;min-height:32px!important;padding:5px 6px!important}
 #syncresults{max-height:180px;overflow:auto}.userlist .entry{padding:9px 0!important}.fields{grid-template-columns:1fr!important}
 #jobsteps{max-height:130px!important}#activityrows{max-height:170px!important}.logrow{font-size:11px}
 .sectionhead{gap:6px}.sectionhead button{font-size:11px;padding:6px 8px}
}

/* Small-screen navigation: fixed reachable bottom bar, content remains scrollable. */
@media(max-width:720px){
 body{overflow-x:hidden}
 main{padding-bottom:calc(86px + env(safe-area-inset-bottom))!important}
 nav#tabs{position:fixed!important;left:0;right:0;bottom:0;top:auto!important;z-index:100!important;display:grid!important;grid-template-columns:repeat(5,minmax(0,1fr))!important;gap:2px!important;margin:0!important;padding:7px 5px calc(7px + env(safe-area-inset-bottom))!important;border-radius:14px 14px 0 0;background:#151b25;box-shadow:0 -8px 25px #0007}
 nav#tabs button{min-width:0!important;min-height:44px!important;padding:7px 2px!important;font-size:clamp(9px,2.5vw,12px)!important;line-height:1.2!important;overflow-wrap:anywhere}
 input,select,textarea{max-width:100%;min-width:0;font-size:16px}
 .panel,.inventory-card,.entry,.workspace,section{min-width:0;max-width:100%}
 #activityrows,#issues,#playlistrows,#jfplaylistrows{max-height:35vh;overflow-y:auto;overscroll-behavior:contain}
 .job-actions{position:relative;z-index:1}
}
@media(max-width:350px){nav#tabs button{font-size:9px!important;letter-spacing:-.035em}}

/* Mobile-first presentation, no features removed */
:root{font-size:16px!important}body{font-size:16px!important;line-height:1.48!important;-webkit-text-size-adjust:100%}
header{padding:14px 18px!important}.brand h1{font-size:23px!important}
#open-settings{min-width:44px;min-height:44px;border:0!important;background:transparent!important;font-size:24px!important;color:#c3d0de!important;padding:3px!important}
.panel,.mainstate,.inventory-card,.library-tools{border-radius:18px!important;padding:19px!important;margin-bottom:14px!important}
.panel h2{font-size:22px!important;line-height:1.2!important;margin-bottom:12px!important}
.panel h3{font-size:17px!important}.panel p,.runbox p,.muted,.statecopy small,.entry small{font-size:14px!important;line-height:1.5!important}
button{font-size:15px!important;min-height:44px!important;padding:10px 14px!important}input,select{font-size:16px!important;min-height:48px!important}
.mainstate strong{font-size:18px!important}.mainstate .statecopy small{display:block!important;-webkit-line-clamp:unset!important;max-height:none!important}
.syncrow strong,.entry strong{font-size:15px!important}.syncrow small{font-size:13px!important}.badge{font-size:13px!important}
.logrow{font-size:14px!important;line-height:1.5!important;padding:14px!important;margin:8px 0!important}
#activityrows{max-height:none!important;overflow:visible!important}#log{font-size:12px!important}
.settings-link{width:100%;display:flex;justify-content:space-between;align-items:center;text-align:left;background:#202936!important;border-color:#303d4c!important}
#settings>.panel>details{border-top:1px solid #303848;padding-top:12px}
#settings>.panel>details>summary{min-height:48px;display:flex;align-items:center;cursor:pointer;color:#aebdca;font-weight:600}
#users .sectionhead button,#settings .sectionhead button{min-height:42px!important}
@media(max-width:720px){body{padding-bottom:calc(72px + env(safe-area-inset-bottom))!important}main{padding:14px 12px calc(86px + env(safe-area-inset-bottom))!important}
nav#tabs{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:6px!important;padding:8px 10px calc(8px + env(safe-area-inset-bottom))!important;border-radius:18px 18px 0 0!important}
nav#tabs button{font-size:14px!important;min-height:50px!important;white-space:nowrap!important;letter-spacing:0!important;padding:9px 3px!important}
.panel,.mainstate,.inventory-card,.library-tools{padding:16px!important;margin-bottom:12px!important}.panel h2{font-size:21px!important}
#stateaction{font-size:14px!important;min-height:42px!important}.preview-actions{min-width:104px!important;max-width:116px!important}.preview-actions button{font-size:13px!important;min-height:42px!important;white-space:normal!important}
#jobsteps,#previewrows,#syncresults{max-height:none!important;overflow:visible!important}.syncrow{padding:14px 0!important;align-items:flex-start!important}
#activityrows,#issues,#playlistrows,#jfplaylistrows{max-height:none!important;overflow:visible!important}
.sectionhead button{font-size:14px!important;min-height:42px!important}.userlist .entry select{font-size:16px!important}
}
@media(max-width:350px){nav#tabs button{font-size:13px!important}}

/* Vaultune visual system: quiet iOS-inspired surfaces */
:root{--v-bg:#0b1018;--v-surface:#141c27;--v-line:#283545;--v-text:#f4f7fa;--v-sub:#a4b3c3;--v-accent:#70d6b8}
body{background:var(--v-bg)!important;color:var(--v-text)!important;font-size:16px!important;line-height:1.45!important}
header{background:var(--v-bg)!important;border:0!important;padding:17px 18px!important}.brand h1{font-size:25px!important;font-weight:750!important;letter-spacing:-.8px}.brand small{font-size:13px!important}
main{max-width:900px!important;padding:12px 14px 110px!important}
.panel,.inventory-card,.mainstate,.library-tools{background:var(--v-surface)!important;border:1px solid var(--v-line)!important;border-radius:18px!important;box-shadow:none!important;padding:19px!important;margin-bottom:14px!important}
.panel h2{font-size:23px!important;margin-bottom:12px!important}.panel p,.muted,.statecopy small{font-size:15px!important;line-height:1.45!important;color:var(--v-sub)!important}
.mainstate{padding:16px!important}.mainstate strong{font-size:18px!important}.mainstate small{display:block!important;max-height:none!important;-webkit-line-clamp:unset!important}
button{font-size:15px!important;min-height:44px!important;border-radius:12px!important}button.primary{background:#348b75!important;border-color:#348b75!important}
input,select{font-size:16px!important;min-height:48px!important;border-radius:12px!important}
.entry{padding:16px 0!important}.entry strong,.syncrow strong{font-size:16px!important;line-height:1.35!important}.entry .muted,.syncrow small{font-size:14px!important;line-height:1.4!important}
.badge{font-size:12px!important;white-space:nowrap!important;padding:5px 9px!important;max-width:none!important}.syncrow{padding:15px 0!important;gap:10px!important}
.inventory{grid-template-columns:1fr!important;gap:12px!important}.inventory-card{padding:17px!important}.inventory-card .entry{font-size:15px!important}
.preview-actions{min-width:100px!important;max-width:130px!important}.preview-actions button{font-size:13px!important;white-space:normal!important;min-height:40px!important}
#activityrows,#previewrows,#syncresults,#playlistrows,#jfplaylistrows{max-height:none!important;overflow:visible!important}
#log{font-size:12px!important}.logrow{font-size:14px!important;line-height:1.45!important;padding:13px!important}
.settings-link{min-height:55px!important}#open-settings{font-size:24px!important;min-height:44px!important;background:transparent!important;border:0!important}
#queue .runbox p{display:none}#queue .panel>.syncsummary{margin-top:12px}#queue .panel>h2{margin-bottom:18px}
#previewrows .syncrow{border-bottom:1px solid var(--v-line)!important}
#users .userlist .entry{display:grid!important;grid-template-columns:minmax(0,1fr) auto!important;gap:10px!important}#users .userlist .entry>.fields{grid-column:1/-1!important}#users .userlist .entry>.advanced{grid-column:1/-1!important}
@media(max-width:720px){main{padding:9px 12px calc(92px + env(safe-area-inset-bottom))!important}.panel,.inventory-card,.mainstate,.library-tools{padding:16px!important;border-radius:17px!important;margin-bottom:12px!important}
nav#tabs{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:4px!important;padding:7px 10px calc(7px + env(safe-area-inset-bottom))!important;background:#111923!important;border-radius:17px 17px 0 0!important}
nav#tabs button{font-size:14px!important;min-height:52px!important;padding:8px 2px!important;white-space:nowrap!important}
#queue .panel h2{font-size:23px!important}.runbox button{min-height:52px!important}
#stateaction{font-size:14px!important;min-height:42px!important}.sectionhead button{font-size:14px!important;min-height:42px!important}
#jobsteps,#previewrows{max-height:none!important;overflow:visible!important}.preview-actions button{min-height:43px!important}
}

/* VAULTUNE_GUI_3_5 */
:root{--v-bg:#0b0f16;--v-surface:#151b25;--v-line:#2a3340;--v-sub:#a5b2c2;--v-accent:#83dbc1}
body{background:var(--v-bg)!important;color:#f2f5f9!important;font:16px/1.45 -apple-system,BlinkMacSystemFont,system-ui,sans-serif!important}
header{background:var(--v-bg)!important;border:0!important;padding:16px 18px!important}
.brand h1{font-size:25px!important;letter-spacing:-.7px!important}
main{max-width:920px!important;padding:10px 16px 110px!important}
.panel,.mainstate,.inventory-card,.library-tools{background:var(--v-surface)!important;border:1px solid var(--v-line)!important;box-shadow:none!important;border-radius:18px!important;padding:20px!important;margin-bottom:14px!important}
.panel h2{font-size:23px!important;line-height:1.2!important;margin-bottom:12px!important}
.panel h3{font-size:17px!important}
.muted,.panel p,.statecopy small{color:var(--v-sub)!important;font-size:15px!important;line-height:1.5!important}
.entry{padding:14px 0!important}.entry strong,.syncrow strong{font-size:16px!important;line-height:1.35!important}.entry .muted,.syncrow small{font-size:14px!important}
.syncrow{padding:14px 0!important;gap:12px!important;border-color:var(--v-line)!important}
.badge{font-size:12px!important;line-height:1.3!important;padding:5px 9px!important;max-width:110px!important;white-space:normal!important}
button{font-size:15px!important;min-height:44px!important;border-radius:12px!important}
button.primary{background:#348b75!important;border-color:#348b75!important}
input,select{font-size:16px!important;min-height:46px!important}
.inventory{grid-template-columns:1fr!important;gap:12px!important}
.library-tools>summary{font-size:17px!important;min-height:46px!important}
#activityrows{max-height:360px!important;overflow-y:auto!important}
.logrow{font-size:14px!important;line-height:1.45!important;padding:13px!important;margin:7px 0!important}
#log{font-size:12px!important}
@media(max-width:720px){
body{padding-bottom:calc(76px + env(safe-area-inset-bottom))!important}
main{padding:10px 12px calc(94px + env(safe-area-inset-bottom))!important}
.panel,.mainstate,.inventory-card,.library-tools{padding:16px!important;margin-bottom:12px!important}
nav#tabs{position:fixed!important;left:0!important;right:0!important;bottom:0!important;top:auto!important;z-index:100!important;display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:4px!important;padding:8px 10px calc(8px + env(safe-area-inset-bottom))!important;border-radius:18px 18px 0 0!important;background:#151b25!important}
nav#tabs button{font-size:14px!important;min-height:52px!important;padding:8px 2px!important;white-space:nowrap!important;text-align:center!important}
.panel h2{font-size:22px!important}.syncrow{align-items:flex-start!important}
#activityrows{max-height:45vh!important;overflow-y:auto!important}
#previewrows,#syncresults{max-height:none!important;overflow:visible!important}
.manual-actions{display:grid!important;grid-template-columns:1fr!important}
.manual-actions button{width:100%!important}
}

/* VAULTUNE_RELEASE_CLEAN */
#mainstate{display:none!important}
.embedded-manual .panel>h2,.embedded-manual .panel>p:first-of-type{display:none!important}
.library-tools{padding:16px!important}.library-tools>summary{font-size:17px!important}
#jobsteps .compactrow{gap:8px}#jobsteps .compactrow small{font-size:13px}
@media(max-width:720px){.library-tools{margin:12px 0!important}.embedded-manual button,.embedded-manual select{min-height:46px!important;font-size:16px!important}}
</style></head><body>
<header><div class="header-inner"><div class="brand"><h1>Vaultune</h1><small>Downtify → Jellyfin</small></div><button id="open-settings" type="button" aria-label="Einstellungen öffnen" title="Einstellungen">⚙</button></div></header>
<main><div id="notice" role="status" aria-live="polite"></div>
<div id="mainstate" class="mainstate" hidden><span id="mainlight" class="dot"></span><div class="statecopy"><strong id="maintitle">Status wird geladen</strong><small id="mainsub">Verbindung wird geprüft.</small></div><button id="stateaction" type="button">Details</button></div>
<div id="jobstatus" class="panel" hidden><div class="sectionhead"><div><h2 id="jobtitle">Synchronisierung läuft</h2><p id="jobdetail" class="muted"></p></div></div><div class="job-actions"><button id="pausejob" type="button">Pause</button><button id="stopjob" type="button">Stopp</button></div><div id="jobsteps" class="stack"></div></div>
<div id="wizard" class="panel" hidden><h2>Ersteinrichtung</h2><p class="muted">Verbinde die beiden Dienste.</p><div class="fields"><label>Jellyfin-Adresse<input id="first-url" value="http://127.0.0.1:8096"></label><label>Jellyfin API-Key<input id="first-key" type="password" autocomplete="off"></label><label>Downtify-Adresse<input id="first-dt-url" value="http://127.0.0.1:8000"></label><label>Downtify Admin<input id="first-dt-admin"></label><label>Downtify Passwort<input id="first-dt-pass" type="password"></label><label>Musikverzeichnis<input id="first-root" placeholder="/mnt/media/vaultune/music"></label></div><button id="first-save" class="primary">Verbinden</button></div>
<div class="workspace"><nav id="tabs" aria-label="Hauptnavigation"><button class="active" data-tab="queue">Übersicht</button><button data-tab="playlists">Playlists</button><button data-tab="activity">Aktivität</button></nav>
<section id="users"><div class="panel"><div class="sectionhead"><h2>Nutzer</h2><button id="back-users" type="button">Zurück</button></div><span id="usercount" class="badge"></span><div id="userrows" class="userlist"></div><div class="actionbar"><button id="reloadusers">Nutzer neu einlesen</button><button id="saveusers" class="primary">Speichern</button></div></div></section>
<section id="playlists"><div class="panel"><div class="sectionhead"><div><h2>Mediathek</h2><p class="muted">Downtify und Jellyfin</p></div></div><div class="inventory"><div class="inventory-card"><div class="sectionhead"><strong>Downtify</strong><span id="dtcount" class="badge"></span></div><div id="playlistrows" class="stack"></div></div><div class="inventory-card"><div class="sectionhead"><strong>Jellyfin</strong><span id="jfcount" class="badge"></span></div><div id="jfplaylistrows" class="stack"></div></div></div></div></section>
<details class="library-tools" open hidden><summary>Manuelle Übertragung</summary><section id="manual" class="embedded-manual"><div class="panel"><h2>Manuell</h2><p class="muted">Eine Playlist bewusst erneut nach Jellyfin übertragen. Bereits abgeschlossene Playlists werden sonst nicht verändert.</p>
<label>Downtify-Nutzer<select id="manual-user"><option value="">Nutzer wählen</option></select></label>
<label>Playlist<select id="manual-playlist"><option value="">Alle verwalteten Playlists</option></select></label>
<div id="manual-hint" class="muted" role="status"></div>
<div class="manual-actions"><button id="manual-sync" class="primary">Erneut übertragen</button><button id="manual-preview">Bereinigung prüfen</button></div>
<details class="advanced"><summary>Bereinigung</summary><p class="muted">Downtify-Audiodateien bleiben erhalten; eindeutige M3U-Quellen werden nach geprüfter Archivierung entfernt. Musik wird nicht gelöscht, sondern außerhalb der Jellyfin-Bibliothek gesichert.</p>
<button id="manual-music">Musik in Quarantäne verschieben</button><button id="manual-jf">Jellyfin-Playlist entfernen</button><p class="muted">Zum endgültigen Löschen der Downtify-Playlist bitte Downtify selbst verwenden. Die API-Löschung wird hier bewusst nicht automatisiert.</p></details>
</div></section>
</details>
<section id="queue" class="active"><div class="panel"><h2>Übertragung</h2><div class="runbox"><p class="muted">Bereite neue Titel vor und behalte offene Downloads im Blick.</p><button id="runall" class="primary">Synchronisierung starten</button></div><div id="syncsummary" class="syncsummary muted" aria-live="polite"></div><div id="syncresults" class="syncresults"></div><div class="preview-head">Nächster Durchgang <span id="previewcount" class="muted"></span></div><div id="previewrows" class="stack"></div></div></section>
<section id="activity"><div class="panel"><div class="sectionhead"><h2>Probleme & Aktivität</h2><button id="notify-errors" type="button" hidden>Fehlerhinweise</button></div><p class="muted">Letzte Ergebnisse und offene Vorgänge.</p><div id="activitysummary" class="statusbar"></div><div id="activityrows" class="stack"></div><details class="advanced"><summary>Technisches Protokoll</summary><pre id="log"></pre></details><details class="advanced"><summary>Downtify-Queue</summary><div id="issues" class="stack"></div></details></div></section>
<section id="settings"><div class="panel"><div class="sectionhead"><h2>Einstellungen</h2><button id="back-settings" type="button">Fertig</button></div><button id="logout" type="button" class="settings-link">Abmelden <span aria-hidden="true">↗</span></button><button id="open-users" type="button" class="settings-link">Nutzer verwalten <span aria-hidden="true">›</span></button><details class="advanced"><summary>Verbindungen und erweiterte Optionen</summary><div class="fields"><label>Jellyfin URL<input id="jellyfin_url"></label><label>Jellyfin API-Key<input id="jellyfin_api_key" type="password"></label><label>Downtify URL<input id="downtify_url"></label><label>Downtify Admin<input id="downtify_admin"></label><label>Downtify Passwort<input id="downtify_password" type="password"></label><label>Downloads auf Debian<input id="downloads_dir"></label><label>Musikverzeichnis auf Debian<input id="library_dir"></label><label>Pfad im Jellyfin-Container<input id="jellyfin_container_prefix"></label></div><label>Automatisches Intervall in Minuten (0 = aus)<input id="interval_minutes" type="number" min="0" max="1440"></label><label class="scan-option"><input id="wait_for_scan" type="checkbox"> Auf Jellyfin-Bibliotheksscan warten (standardmäßig aus)</label><div class="row"><button id="savesettings" class="primary">Speichern</button><button id="testconnection">Verbindung prüfen</button></div></details></div></section>
</div></main><script>
const csrf='__CSRF__', $=id=>document.getElementById(id);let mappings=[],dtUsers=[],jfUsers=[],jfPlaylists=[];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function notice(s){$('notice').textContent=s}
async function api(path,body){const r=await fetch('/api/'+path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Vaultune-CSRF':csrf},body:body===undefined?undefined:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(d.error||'HTTP '+r.status);return d}
async function act(path,body){try{const d=await api(path,body);notice(d.message||'Gespeichert');return true}catch(e){notice('Fehler: '+e.message);return false}}
function tab(name){$('mainstate').hidden=true;$('jobstatus').dataset.tab=name;document.querySelector('.library-tools').hidden=name!=='playlists';document.querySelectorAll('nav#tabs button').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));document.querySelectorAll('section').forEach(s=>s.classList.toggle('active',s.id===name));if(name==='users')loadUsers();if(name==='playlists'){loadPlaylists();loadManual()};if(name==='activity'){loadLog();loadIssues()};if(name==='settings')loadSettings();if(name==='queue'){pollJob();loadSyncResults();updateSyncEligibility()}if(name==='manual')loadManual()}
document.querySelectorAll('nav#tabs button').forEach(b=>b.addEventListener('click',()=>tab(b.dataset.tab)));$('open-settings').addEventListener('click',()=>tab('settings'));$('logout').addEventListener('click',async()=>{try{await api('logout',{});location.replace('/')}catch(e){notice(e.message)}});$('back-settings').addEventListener('click',()=>tab('queue'));$('open-users').addEventListener('click',()=>tab('users'));$('back-users').addEventListener('click',()=>tab('settings'));
async function loadSettings(){try{const c=await api('config');$('first-root').value=c.library_dir||'/mnt/media/vaultune/music';for(const key of ['jellyfin_url','jellyfin_api_key','downtify_url','downtify_admin','downtify_password','downloads_dir','library_dir','jellyfin_container_prefix'])$(key).value=c[key]||'';$('interval_minutes').value=Math.round((c.interval_seconds||0)/60);$('wait_for_scan').checked=!!c.wait_for_scan;$('wizard').hidden=!!(c.jellyfin_api_key&&c.downtify_admin&&c.downtify_password);$('tabs').hidden=!$('wizard').hidden?true:false;document.querySelectorAll('main section').forEach(x=>x.hidden=!$('wizard').hidden)}catch(e){notice(e.message)}}
async function saveSettings(){const d={};for(const key of ['jellyfin_url','jellyfin_api_key','downtify_url','downtify_admin','downtify_password','downloads_dir','library_dir','jellyfin_container_prefix'])d[key]=$(key).value.trim();d.interval_seconds=Math.max(0,Math.min(86400,Number($('interval_minutes').value)*60||0));d.wait_for_scan=$('wait_for_scan').checked;d.auto_sync=d.interval_seconds>0;if(await act('config',d))await loadSettings()}
async function firstSave(){const d={jellyfin_url:$('first-url').value.trim(),jellyfin_api_key:$('first-key').value.trim(),downtify_url:$('first-dt-url').value.trim(),downtify_admin:$('first-dt-admin').value.trim(),downtify_password:$('first-dt-pass').value,library_dir:$('first-root').value.trim()};try{await api('setup-test',d);await api('config',d);$('wizard').hidden=true;$('tabs').hidden=false;document.querySelectorAll('main section').forEach(x=>x.hidden=false);notice('Beide APIs verbunden. Jetzt Nutzer zuordnen.');tab('users')}catch(e){notice('Einrichtung: '+e.message)}}
async function testConnection(){try{const [j,d]=await Promise.all([api('users'),api('dt-users')]);notice('Verbunden: Jellyfin '+j.users.length+' Nutzer, Downtify '+d.users.length+' Nutzer.')}catch(e){notice('API-Verbindung fehlgeschlagen: '+e.message)}}
function renderUsers(){$('usercount').textContent=dtUsers.length+' Ordner';let rows='';for(const name of dtUsers){let a=mappings.find(x=>x.downtify_user===name)||{downtify_user:name,jellyfin_user:'',enabled:false,custom_target:''};rows+=`<div class="entry"><strong>${esc(name)}</strong><div class="fields"><label>Jellyfin-Nutzer<select data-user="${esc(name)}" data-field="jellyfin_user"><option value="">Nicht zugeordnet</option>${jfUsers.map(j=>`<option value="${esc(j)}" ${a.jellyfin_user===j?'selected':''}>${esc(j)}</option>`).join('')}</select></label><details class="advanced"><summary>Eigener Zielordner</summary><label>Abweichender Zielpfad<input data-user="${esc(name)}" data-field="custom_target" value="${esc(a.custom_target||'')}" placeholder="Standard: Stammverzeichnis / Nutzer"></label></details></div><label class="inline"><input type="checkbox" data-user="${esc(name)}" data-field="enabled" ${a.enabled?'checked':''}>Aktiv</label><details class="advanced danger"><summary>Ordnerverwaltung</summary><button type="button" data-folder="${esc(name)}">Nutzerordner endgültig löschen</button></details></div>`} $('userrows').innerHTML=rows||'<p class="muted">Noch keine Downtify-Nutzer verfügbar.</p>';$('userrows').querySelectorAll('[data-field]').forEach(el=>el.addEventListener('change',()=>{let a=mappings.find(x=>x.downtify_user===el.dataset.user);if(!a){a={downtify_user:el.dataset.user,jellyfin_user:'',enabled:false};mappings.push(a)}a[el.dataset.field]=el.type==='checkbox'?el.checked:el.value}));$('userrows').querySelectorAll('[data-folder]').forEach(b=>b.addEventListener('click',async()=>{const name=b.dataset.folder;if(prompt('Zum Löschen des Nutzerordners ORDNER LOESCHEN eingeben:')!=='ORDNER LOESCHEN')return;await act('folder-delete',{downtify_user:name,confirm:'ORDNER LOESCHEN'})}))}
async function loadUsers(){try{mappings=(await api('config')).accounts||[];const [dt,jf]=await Promise.all([api('dt-users'),api('users')]);dtUsers=dt.users;jfUsers=jf.users;renderUsers()}catch(e){$('userrows').textContent='API-Nutzer konnten nicht geladen werden: '+e.message}}
async function saveUsers(){mappings=mappings.filter(a=>dtUsers.includes(a.downtify_user));await act('config',{accounts:mappings})}
let playlistsLoading=false,lastPlaylistSnapshot='';async function loadPlaylists(){if(playlistsLoading)return;playlistsLoading=true;try{const [dt,jf]=await Promise.all([api('playlists'),api('jf-playlists')]);const snapshot=JSON.stringify([dt.playlists,jf.playlists]);if(snapshot===lastPlaylistSnapshot)return;lastPlaylistSnapshot=snapshot;jfPlaylists=jf.playlists;$('dtcount').textContent=dt.playlists.length+' Playlists';$('jfcount').textContent=jfPlaylists.length+' Playlists';$('playlistrows').innerHTML=dt.playlists.length?dt.playlists.map(p=>`<div class="entry"><strong>${esc(p.name)}</strong> <span class="muted">${esc(p.owner)} · ${Number(p.count||0)} Titel</span></div>`).join(''):'Keine Downtify-Playlists';$('jfplaylistrows').innerHTML=jfPlaylists.length?jfPlaylists.map(p=>`<div class="entry row"><div style="flex:1"><strong>${esc(p.name)}</strong><div class="muted">${esc(p.user)}</div></div><details class="advanced"><summary>Verwalten</summary><div class="row"><button data-id="${esc(p.id)}" data-op="rename">Umbenennen</button><button data-id="${esc(p.id)}" data-op="privacy">Öffentlich/Privat</button><button data-id="${esc(p.id)}" data-op="merge">Zusammenführen</button></div></details></div>`).join(''):'Keine Jellyfin-Playlists';$('jfplaylistrows').querySelectorAll('button').forEach(b=>b.addEventListener('click',async()=>{const id=b.dataset.id,op=b.dataset.op;let data={id,operation:op};if(op==='rename'){data.name=prompt('Neuer Playlistname:');if(!data.name)return}if(op==='privacy'){data.public=confirm('OK = Öffentlich, Abbrechen = Privat');if(!confirm('Sichtbarkeit wirklich ändern?'))return}if(op==='merge'){const other=prompt('Quell-Playlist-ID: '+jfPlaylists.filter(x=>x.id!==id).map(x=>x.name+'='+x.id).join(', '));if(!other)return;data.source=other;if(!confirm('Titel in Zielplaylist übernehmen? Quelle bleibt bestehen.'))return}if(await act('playlist-manage',data))loadPlaylists()}))}catch(e){$('playlistrows').textContent='Playlists nicht verfügbar: '+e.message}finally{playlistsLoading=false}}
async function loadIssues(){try{const d=await api('queue-issues');$('issues').innerHTML=d.issues.length?d.issues.map(x=>`<div class="compactrow"><strong>${esc(x.status)}</strong><span>${esc(x.title)}</span></div>`).join(''):'<p class="muted">Keine offenen oder fehlerhaften Queue-Einträge.</p>'}catch(e){$('issues').textContent='Queue nicht lesbar: '+e.message}}
async function loadLog(){try{const lines=(await api('logs')).lines;$('log').textContent=lines.join('\n')||'Noch keine Vorgänge.';const errors=lines.filter(x=>/\b(ERROR|FEHLER|CRITICAL)\b|fehlgeschlagen/i.test(x));const warnings=lines.filter(x=>/\b(WARNING|WARNUNG)\b/.test(x)&&!/WARTET|Noch keine heruntergeladenen Titel/i.test(x));const entries=[...errors.slice(-12).reverse(),...warnings.slice(-5).reverse()].slice(0,15);$('activitysummary').textContent=errors.length?errors.length+' Fehler im Protokoll':warnings.length?warnings.length+' Hinweise':'Keine neuen Protokollfehler. Playlist-Ergebnisse unter Übersicht prüfen.';$('activityrows').innerHTML=entries.length?entries.map(x=>`<div class="logrow bad">${esc(x.replace(/^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d[,\.]?\d*\s*/,''))}</div>`).join(''):'<p class="muted">Alles ruhig. Technische Details findest du unten.</p>'}catch(e){$('activitysummary').textContent='Protokoll nicht erreichbar';$('log').textContent=e.message}}
  $('reloadusers').addEventListener('click',loadUsers);$('saveusers').addEventListener('click',saveUsers);$('savesettings').addEventListener('click',saveSettings);$('testconnection').addEventListener('click',testConnection);$('first-save').addEventListener('click',firstSave);$('runall').addEventListener('click',()=>{if(jobBusy){notice('Eine Synchronisierung läuft bereits.');return}act('run',{}).then(pollJob)});
let serviceOk=false;
async function checkServices(){try{const d=await api('config');const mapped=(d.accounts||[]).filter(a=>a.enabled&&a.jellyfin_user).length;if(!d.jellyfin_api_key||!d.downtify_admin||!d.downtify_password){serviceOk=false;return}const result=await Promise.allSettled([api('users'),api('playlists')]);serviceOk=result.every(x=>x.status==='fulfilled')&&mapped>0}catch(e){serviceOk=false}}
function stateView(d){const dot=$('mainlight'),title=$('maintitle'),sub=$('mainsub');let status='neutral';if(d.running){status='warn';title.textContent='Synchronisierung läuft';sub.textContent=(d.phase||'Verarbeitung')+(d.detail?' · '+d.detail:'')}else if(d.last_warning){status='bad';title.textContent='Letzter Lauf mit Hinweisen';sub.textContent=d.last_warning.replace(/^.*?(WARTET|ERROR) /,'').slice(0,240)}else if(!serviceOk){status='warn';title.textContent='Einrichtung prüfen';sub.textContent='Verbindung oder Nutzerzuordnung ist noch nicht vollständig.'}else{status='ok';title.textContent='Bereit';sub.textContent=d.auto_sync?'Automatische Prüfung ist aktiviert.':'Keine Übertragung aktiv. Manuelle Prüfung möglich.'}dot.className='dot '+status}
let jobBusy=false;
async function pollJob(){try{const d=await api('status');const busy=!!d.running;jobBusy=busy;stateView(d);if(d.last_warning)notifyError(d.last_warning);$('pausejob').textContent=d.paused?'Fortsetzen':'Pause';$('pausejob').disabled=!!d.stopping;$('stopjob').disabled=!!d.stopping;$('jobstatus').hidden=!busy||$('jobstatus').dataset.tab!=='queue';$('jobtitle').textContent=busy?'Synchronisierung läuft':d.phase||'Bereit';$('jobdetail').textContent=d.phase+' · '+(d.detail||'');$('jobsteps').innerHTML=(d.steps||[]).map(x=>`<div class="compactrow"><span>${esc(x.time)} · ${esc(x.phase)}</span><small>${esc(x.detail)}</small></div>`).join('');document.querySelectorAll('#runall,#saveusers,#savesettings,#first-save').forEach(el=>{el.disabled=busy});if(busy){}else if(lastBusy){if(document.querySelector('#activity.active')){loadLog();loadIssues()}}lastBusy=busy}catch(e){$('maintitle').textContent='Status nicht erreichbar';$('mainsub').textContent=e.message}}
let syncEligibilityBusy=false;
async function updateSyncEligibility(){if(syncEligibilityBusy)return;syncEligibilityBusy=true;try{
 const c=await api('config');const auto=!!c.auto_sync;
 const d=await api('queue-preview');const possible=d.items.some(x=>x.name&&!x.archived&&(x.available>0||x.queued));
 $('previewcount').textContent=d.items.length+' Playlists';
 $('previewrows').innerHTML=d.items.slice(0,60).map(x=>`<div class="syncrow"><div><strong>${esc(x.user)} / ${esc(x.name)}</strong><small>${Number(x.available||0)} bereit · ${Number(x.already||0)} übertragen · ${Number(x.pending||0)} offen</small></div><div class="preview-actions"><span class="badge">${esc(x.status)}</span><button type="button" data-retry-user="${esc(x.user)}" data-retry-name="${esc(x.name)}" data-retry-queued="${x.queued?'1':'0'}" data-archived="${x.archived?'1':'0'}">${x.archived?'Wiederherstellen':x.queued?'Vorgemerkt ✓':'Nächster Lauf'}</button></div></div>`).join('')||'<p class="muted">Keine aktiven Playlists vorhanden.</p>'; 
 $('previewrows').querySelectorAll('[data-retry-user]').forEach(b=>b.addEventListener('click',async()=>{
  if(jobBusy)return;
  if(b.dataset.archived==='1'){
    if(!confirm('Diese archivierte Playlist ausdruecklich in Jellyfin wiederherstellen?'))return;
    if(await act('restore-archive',{user:b.dataset.retryUser,name:b.dataset.retryName}))updateSyncEligibility();
    return;
  }
  const queued=b.dataset.retryQueued!=='1';
  if(await act('retry-queue',{user:b.dataset.retryUser,name:b.dataset.retryName,queued}))updateSyncEligibility();
 }));
 $('runall').hidden=auto||!possible||jobBusy;
 $('syncsummary').dataset.availability=auto?'Automatischer Modus':possible?'':'Keine heruntergeladenen Playlist-Titel verfügbar';
 if(!possible||auto)$('syncsummary').textContent=$('syncsummary').dataset.availability;
 }catch(e){$('runall').hidden=true;$('syncsummary').textContent='Synchronisierung derzeit nicht prüfbar: '+e.message}finally{syncEligibilityBusy=false}}
let resultBusy=false;
async function loadSyncResults(){if(resultBusy)return;resultBusy=true;try{
 const rows=(await api('sync-results')).items;
 const counts={};rows.forEach(x=>counts[x.status]=(counts[x.status]||0)+1);
 $('syncsummary').textContent=rows.length?Object.entries(counts).map(([k,v])=>v+' '+k).join(' · '):'Noch kein Synchronisierungsergebnis';
 $('syncresults').innerHTML=rows.slice(0,35).map(x=>`<div class="syncrow"><div><strong>${esc(x.playlist)}</strong><small>${esc(x.user)} · ${esc(x.detail)}</small></div><span class="badge">${esc(x.status)}</span></div>`).join('');
 }catch(e){$('syncsummary').textContent='Ergebnisse nicht erreichbar: '+e.message}finally{resultBusy=false}}
let manualInventory=[];
async function loadManual(){try{const d=await api('manual-inventory');manualInventory=d.items;
 const current=$('manual-user').value;const users=[...new Set(manualInventory.map(x=>x.user))];
 $('manual-user').innerHTML='<option value="">Nutzer wählen</option>'+users.map(x=>`<option value="${esc(x)}">${esc(x)}</option>`).join('');
 $('manual-user').value=users.includes(current)?current:'';updateManual();}catch(e){$('manual-hint').textContent='Manuelle Verwaltung nicht erreichbar: '+e.message}}
function updateManual(){const user=$('manual-user').value, current=$('manual-playlist').value;
 const list=manualInventory.filter(x=>x.user===user);
 $('manual-playlist').innerHTML='<option value="">Alle verwalteten Playlists</option>'+list.map(x=>`<option value="${esc(x.playlist)}">${esc(x.label||x.playlist)} (${x.tracked})</option>`).join('');
 $('manual-playlist').value=list.some(x=>x.playlist===current)?current:'';
 $('manual-hint').textContent=user?list.length+' verwaltete Playlists':'Nutzer auswählen';
 $('manual-sync').hidden=!user||!$('manual-playlist').value||jobBusy;
 $('manual-preview').disabled=!user||jobBusy;
 $('manual-music').disabled=!user||jobBusy;
 $('manual-jf').disabled=!user||!$('manual-playlist').value||jobBusy;}
$('manual-user').addEventListener('change',updateManual);$('manual-playlist').addEventListener('change',updateManual);
$('manual-sync').addEventListener('click',async()=>{if(jobBusy)return;const user=$('manual-user').value,name=$('manual-playlist').value;if(!user||!name)return;
 if(confirm('Diese Playlist jetzt einmalig nach Jellyfin übertragen?')&&await act('playlist',{account:user,name}))tab('queue')});
$('manual-preview').addEventListener('click',async()=>{try{const d=await api('manual-cleanup',{user:$('manual-user').value,playlist:$('manual-playlist').value,action:'preview'});$('manual-hint').textContent=d.items.length?d.items.map(x=>x.path).join(' | '):'Keine exklusiv verwalteten Musikdateien gefunden'}catch(e){notice(e.message)}});
$('manual-music').addEventListener('click',async()=>{const user=$('manual-user').value,playlist=$('manual-playlist').value;if(!user||jobBusy)return;
 const phrase=prompt('Musikordner werden in Quarantäne verschoben, nicht gelöscht. Zur Bestätigung MUSIK SICHERN eingeben:');if(phrase!=='MUSIK SICHERN')return;
 if(await act('manual-cleanup',{user,playlist,action:'quarantine',confirm:phrase}))loadManual()});
$('manual-jf').addEventListener('click',async()=>{const user=$('manual-user').value,playlist=$('manual-playlist').value;if(!user||!playlist||jobBusy)return;
 const phrase=prompt('Jellyfin-Playlist entfernen, ohne Musik zu löschen? PLAYLIST ENTFERNEN eingeben:');if(phrase!=='PLAYLIST ENTFERNEN')return;
 if(await act('manual-jf-playlist',{user,playlist,confirm:phrase}))loadManual()});

let errorNotifyEnabled=false,lastNotifiedError='';
const notifyButton=$('notify-errors');
notifyButton.hidden=false;
notifyButton.textContent='Fehler-Push aktivieren';
notifyButton.addEventListener('click',async()=>{
 try{
  if(!('serviceWorker' in navigator)||!('PushManager' in window)||!window.isSecureContext)throw Error('Auf dem iPhone zuerst Vaultune zum Home-Bildschirm hinzufuegen und von dort oeffnen.');
  const permissionPromise=Notification.requestPermission();
  const key=(await api('push-key')).key;
  if(!key)throw Error('Push-Dienst auf dem Server nicht eingerichtet.');
  const reg=await navigator.serviceWorker.register('/sw.js',{scope:'/'});
  const perm=await permissionPromise;
  if(perm!=='granted')throw Error('Benachrichtigungen nicht erlaubt');
  const bytes=Uint8Array.from(atob(key.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
  const sub=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:bytes});
  await api('push-subscribe',sub.toJSON());
  notifyButton.textContent='Fehler-Push aktiv';notifyButton.disabled=true;
 }catch(e){notice(e.message)}
});
function notifyError(message){}
$('pausejob').addEventListener('click',async()=>{const d=await api('status');if(await act('control',{action:d.paused?'resume':'pause'}))pollJob()});
$('stopjob').addEventListener('click',async()=>{if(confirm('Synchronisierung nach dem aktuellen Dateischritt stoppen?')){if(await act('control',{action:'stop'}))pollJob()}});

let lastBusy=false;$('jobstatus').dataset.tab='queue';loadSettings();loadUsers();pollJob();checkServices();setInterval(pollJob,1500);setInterval(checkServices,30000);setInterval(()=>{if(document.querySelector('#queue.active'))updateSyncEligibility()},12000);setInterval(()=>{if(document.querySelector('#playlists.active'))updateManual()},1500);setInterval(()=>{if(!document.hidden&&document.querySelector('#queue.active'))loadSyncResults()},6000);setInterval(()=>{if(!document.hidden&&document.querySelector('#playlists.active'))loadPlaylists()},4000);setInterval(()=>{if(!document.hidden&&document.querySelector('#activity.active')){loadLog();loadIssues()}},12000);$('stateaction').addEventListener('click',()=>tab('activity'));
</script></body></html>'''
STATE = {'running': False, 'last': '', 'thread': None, 'phase': 'Bereit', 'detail': '', 'steps': [], 'origin': '', 'warning': ''}
STATE_LOCK = threading.Lock()

class StopRequested(Exception):
    pass

CONTROL = {'pause': False, 'stop': False}
CONTROL_LOCK = threading.Lock()

def checkpoint():
    while True:
        with CONTROL_LOCK:
            stopping = CONTROL['stop']
            paused = CONTROL['pause']
        if stopping:
            raise StopRequested('Lauf auf Wunsch beendet; bereits uebertragene Titel bleiben erhalten')
        if not paused:
            return
        time.sleep(0.25)

def progress(phase, detail=''):
    with STATE_LOCK:
        STATE['phase'] = phase
        STATE['detail'] = str(detail)[:300]
        STATE['steps'].append({'phase': phase, 'detail': STATE['detail'], 'time': time.strftime('%H:%M:%S')})
        STATE['steps'] = STATE['steps'][-60:]
    LOG.info('SCHRITT %s: %s', phase, detail)


LOGIN_PAGE = r'''<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0c1017"><title>Vaultune · Anmelden</title><style>
:root{color-scheme:dark;font-family:-apple-system,BlinkMacSystemFont,system-ui,sans-serif}*{box-sizing:border-box}body{margin:0;min-height:100svh;background:#0c1017;color:#f6f8fb;display:grid;place-items:center;padding:24px}.card{width:min(100%,390px)}.symbol{display:grid;place-items:center;width:60px;height:60px;background:#163b34;color:#83e2c4;border-radius:18px;font-size:27px;font-weight:750;margin-bottom:28px}h1{font-size:34px;letter-spacing:-1.2px;margin:0 0 8px}p{color:#9aa8b7;font-size:16px;line-height:1.5;margin:0 0 36px}label{display:block;font-size:14px;color:#bac6d4;margin:0 0 20px}input{display:block;width:100%;margin-top:8px;border-radius:14px;border:1px solid #334052;background:#171f2b;color:#fff;padding:15px 16px;min-height:54px;font-size:17px;outline:none}input:focus{border-color:#68d8b7;box-shadow:0 0 0 3px #68d8b722}button{width:100%;border:0;border-radius:15px;background:#398e78;color:#fff;font-size:17px;font-weight:650;min-height:54px;margin-top:8px}button:disabled{opacity:.6}.error{color:#ffaaaa;min-height:26px;font-size:14px;margin:12px 0}small{color:#68788a;display:block;text-align:center;margin-top:30px;font-size:13px}
</style></head><body><main class="card"><div class="symbol" aria-hidden="true">V</div><h1>Vaultune</h1><p>Deine Musik. Deine Übersicht.</p><form id="login"><label>Benutzername<input id="username" name="username" autocomplete="username" value="admin" required></label><label>Passwort<input id="password" name="password" type="password" autocomplete="current-password" required></label><button id="submit" type="submit">Anmelden</button><div id="error" class="error" role="alert" aria-live="polite"></div></form><small>Vaultune Bridge · Privater Zugang</small></main><script>
document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const b=document.getElementById('submit'),err=document.getElementById('error');b.disabled=true;err.textContent='';try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:document.getElementById('username').value,password:document.getElementById('password').value})});if(!r.ok)throw Error('Benutzername oder Passwort falsch');location.replace('/')}catch(x){err.textContent=x.message;b.disabled=false}});
</script></body></html>'''

CSRF = secrets.token_urlsafe(32)
SESSION_LOCK = threading.RLock()
SESSIONS = {}
LOG_LINES = []


class MemoryLog(logging.Handler):
    def emit(self, record):
        LOG_LINES.append(self.format(record))
        if len(LOG_LINES) > 500:
            del LOG_LINES[:len(LOG_LINES) - 500]


def read_config():
    cfg = dict(DEFAULTS)
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text()))
    return cfg


def write_config(data):
    old = read_config()
    allowed = set(DEFAULTS)
    for k in allowed:
        if k in data:
            old[k] = data[k]
    for key in ('downtify_url', 'jellyfin_url'):
        if not str(old[key]).startswith('http://127.0.0.1:'):
            raise ValueError(f'{key}: nur lokale 127.0.0.1-Adresse erlaubt')
    old['settle_seconds'] = max(30, min(3600, int(old.get('settle_seconds', 60))))
    if not isinstance(old['accounts'], list):
        raise ValueError('Ungueltige Nutzerzuordnungen')
    names = []
    for a in old['accounts']:
        if not isinstance(a, dict):
            raise ValueError('Ungueltige Zuordnung')
        name = safe(a.get('downtify_user'))
        names.append(name)
        if a.get('enabled'):
            safe(a.get('jellyfin_user'))
        if a.get('custom_target'):
            if not str(a.get('custom_container_path', '')).startswith('/'):
                raise ValueError('Custom-Ziel benoetigt Jellyfin-Containerpfad')
            target = Path(a['custom_target'])
            if target.resolve() == Path(old['library_dir']).resolve():
                raise ValueError('Custom-Ziel darf nicht das Stammverzeichnis sein')
            if not target.is_absolute() or target.is_symlink() or str(target) in ('/', '/opt', '/mnt') or target.resolve().is_relative_to(Path(old['downloads_dir']).resolve()):
                raise ValueError('Unsicherer Custom-Zielpfad')
    if len(names) != len(set(names)):
        raise ValueError('Doppelte Downtify-Zuordnung')
    old['interval_seconds'] = max(0, min(86400, int(old.get('interval_seconds', 0))))
    for key in ('downloads_dir', 'library_dir', 'jellyfin_container_prefix'):
        if not str(old[key]).startswith('/'):
            raise ValueError(f'{key} muss absolut sein')
    old['auto_sync'] = bool(old['auto_sync'])
    tmp = CONFIG.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(old, ensure_ascii=False, indent=2) + '\n')
    tmp.chmod(0o600)
    os.replace(tmp, CONFIG)
    return old


def has_pending_work(cfg):
    token = login(cfg)
    live = dt_playlists(cfg, token)
    conn = initdb()
    try:
        for account in cfg['accounts']:
            if not account.get('enabled') or not account.get('jellyfin_user'):
                continue
            user = safe(account['downtify_user'])
            if conn.execute('SELECT 1 FROM retry_queue WHERE account=? LIMIT 1',(user,)).fetchone():
                return True
            for p in live:
                if not isinstance(p,dict) or p.get('liked') or str(p.get('owner','')).strip()!=user:
                    continue
                name = safe(p.get('name'))
                sid = source_playlist_id(p)
                if sid:
                    row = conn.execute('SELECT storage_key FROM playlist_identity WHERE account=? AND source_id=?',(user,sid)).fetchone()
                    key = row[0] if row else None
                else:
                    key = name
                if not key:
                    return True
                archived = archived_state(conn,user,key)
                if not archived or archived[2]:
                    return True
        return False
    finally:
        conn.close()

def worker(dry):
    try:
        progress('Start', 'Konfiguration prüfen')
        cfg = config()
        conn = initdb()
        try:
            if not dry and not has_pending_work(cfg):
                progress('Keine Änderungen', 'Keine neuen oder offenen Playlists')
            else:
                cycle(cfg, conn, dry)
        finally:
            conn.close()
    except StopRequested as e:
        LOG.info('STOPP: %s',e)
        progress('Gestoppt',str(e))
    except Exception as e:
        STATE['warning'] = str(e)
        LOG.exception('Lauf fehlgeschlagen: %s', e)
        threading.Thread(target=push_error,args=(str(e),),daemon=True).start()
        progress('Fehler', str(e))
    finally:
        if STATE.get('phase') not in ('Fehler', 'Gestoppt', 'Keine Änderungen'):
            progress('Durchgang beendet', 'Prüfung abgeschlossen; offene Playlists unter Aktivität prüfen')
        with STATE_LOCK:
            STATE['running'] = False
            with CONTROL_LOCK:
                CONTROL.update(pause=False,stop=False)
            STATE['last'] = time.strftime('%Y-%m-%d %H:%M:%S')


def start_worker(dry):
    with STATE_LOCK:
        if STATE['running']:
            return False
        with CONTROL_LOCK:
            CONTROL.update(pause=False,stop=False)
        STATE.update(phase='Startet', detail='', steps=[], origin='Manuell / Automatisch', warning='')
        STATE['running'] = True
        STATE['thread'] = threading.Thread(target=worker, args=(dry,), daemon=True)
        STATE['thread'].start()
    return True


def resolve_manual_playlist(conn, user, label, live):
    user = safe(user)
    label = str(label)
    keys = set()
    for p in live:
        if not isinstance(p, dict) or str(p.get('owner', '')).strip() != user or p.get('liked'):
            continue
        if str(p.get('name') or '') == label:
            resolved = identity_playlist(conn, user, p, False)
            keys.add(resolved['_vaultune_key'])
    saved = [r[0] for r in conn.execute('SELECT storage_key FROM playlist_identity WHERE account=? AND display_name=?', (user,label))]
    keys.update(saved)
    if len(keys) > 1:
        raise ValueError('Mehrere gleichnamige Playlists: eindeutige Auswahl erforderlich')
    if keys:
        return next(iter(keys))
    return safe(label)

def manual_inventory(cfg):
    conn = initdb()
    try:
        accounts = {a['downtify_user']: a for a in cfg['accounts'] if a.get('jellyfin_user')}
        rows = []
        tracked = {(user, playlist): count for user, playlist, count in conn.execute('SELECT account, playlist, COUNT(*) FROM moved GROUP BY account, playlist')}
        token = login(cfg)
        live = dt_playlists(cfg, token)
        names = set(tracked)
        names.update((u,p) for u,p in conn.execute('SELECT account, playlist FROM manifests'))
        names.update((u,p) for u,p in conn.execute('SELECT account, playlist FROM retry_queue'))
        labels = {(u,k):k for u,k in names}
        for u,k,label in conn.execute('SELECT account,storage_key,display_name FROM playlist_identity'):
            labels[(u,k)] = label
            names.add((u,k))
        for p in live:
            if not isinstance(p,dict) or p.get('liked') or p.get('owner') not in accounts or not p.get('name'):
                continue
            u = str(p['owner'])
            resolved = identity_playlist(conn,u,p,False)
            k = safe(resolved['_vaultune_key'])
            names.add((u,k))
            labels[(u,k)] = str(p['name'])
        for user, playlist in sorted(names):
            if user in accounts:
                rows.append({'user':user,'playlist':playlist,'label':labels.get((user,playlist),playlist),'tracked':tracked.get((user,playlist),0)})
        return rows
    finally:
        conn.close()

def manual_targets(cfg, user, playlist):
    account = next((a for a in cfg['accounts'] if a.get('downtify_user') == user and a.get('jellyfin_user')), None)
    if not account:
        raise ValueError('Unbekannte Nutzerzuordnung')
    root = Path(cfg['library_dir']).resolve()
    userdir = Path(account.get('custom_target') or root / safe(account['jellyfin_user'])).resolve()
    if userdir == root or not userdir.is_relative_to(root):
        raise ValueError('Nutzerordner ausserhalb der Bibliothek')
    conn = initdb()
    try:
        sql = 'SELECT DISTINCT destination,digest FROM moved WHERE account=?'
        params = [user]
        if playlist:
            sql += ' AND playlist=?'
            params.append(playlist)
        results = []
        for destination,digest in conn.execute(sql,params):
            file = Path(destination)
            if file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(userdir):
                continue
            if sha256(file) != digest:
                raise ValueError('Datei wurde veraendert: ' + str(file))
            other = conn.execute("SELECT 1 FROM moved WHERE destination=? AND (account<>? OR (?<>'' AND playlist<>?)) LIMIT 1",
                                 (str(file),user,playlist or '',playlist or '')).fetchone()
            if other:
                continue
            results.append((str(file),file))
        return results
    finally:
        conn.close()

def quarantine_managed(cfg, user, playlist):
    files = manual_targets(cfg,user,playlist)
    if not files:
        raise ValueError('Keine exklusiv verwalteten Musikdateien vorhanden')
    root = Path(cfg['library_dir']).resolve()
    vault = root.parent / '.vaultune-quarantine'
    if vault.is_symlink() or vault.resolve().is_relative_to(root):
        raise ValueError('Quarantaene-Pfad unsicher')
    vault.mkdir(mode=0o700,exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(4)
    moved = []
    for _,file in files:
        dest = vault / stamp / safe(user) / file.name
        dest.parent.mkdir(parents=True,exist_ok=True)
        if dest.exists():
            dest = dest.with_name(file.stem + '-' + secrets.token_hex(6) + file.suffix)
        file.rename(dest)
        moved.append({'playlist':playlist,'quarantine':str(dest),'source':str(file)})
    LOG.warning('MANUELL: %d Musikdateien in Quarantaene verschoben fuer %s',len(moved),user)
    return moved

def start_playlist_worker(username, name):
    with STATE_LOCK:
        if STATE['running']:
            return False
        with CONTROL_LOCK:
            CONTROL.update(pause=False,stop=False)
        STATE.update(phase='Startet', detail='', steps=[], origin='Einzelplaylist', warning='')
        STATE['running'] = True
    def task():
        try:
            progress('Einzelplaylist prüfen', f'{username} / {name}')
            cfg = config()
            accounts = [a for a in cfg['accounts'] if a.get('enabled') and a.get('downtify_user') == username]
            if len(accounts) != 1:
                raise RuntimeError('Nutzer nicht aktiv oder nicht eindeutig')
            a = accounts[0]
            token = login(cfg)
            pls = dt_playlists(cfg, token)
            conn = initdb()
            try:
                selected = []
                for p in pls:
                    if not isinstance(p,dict) or p.get('owner') != username or p.get('liked'):
                        continue
                    resolved = identity_playlist(conn,username,p,False)
                    if safe(resolved['_vaultune_key']) == safe(name):
                        selected.append(resolved)
                if not selected:
                    label = conn.execute('SELECT display_name FROM playlist_identity WHERE account=? AND storage_key=?',(username,safe(name))).fetchone()
                    selected = [{'owner':username,'name':label[0] if label else name,'_vaultune_key':safe(name),'files':[]}]
                if len(selected) != 1:
                    raise RuntimeError('Playlist nicht eindeutig')
            finally:
                conn.close()
            shared = {}
            for pl in pls:
                for f in playlist_file_paths(pl.get('files') or []):
                    shared[f] = shared.get(f, 0) + 1
            conn = initdb()
            try:
                result = process(cfg, conn, a, token, selected[0], shared, manual=True)
                record_result(conn, username, name, *result)
                if result[0] == 'Fertig':
                    conn.execute('DELETE FROM retry_queue WHERE account=? AND playlist=?',(username,name))
                    conn.commit()
                progress('Playlist verarbeitet', f'{username} / {name}')
            finally:
                conn.close()
        except StopRequested as e:
            progress('Gestoppt', str(e))
        except Exception as e:
            LOG.exception('Playlist fehlgeschlagen: %s', e)
            STATE['warning'] = str(e)
            try:
                failure_db = initdb()
                try:
                    record_result(failure_db, username, name, 'Fehler', str(e))
                finally:
                    failure_db.close()
            except Exception:
                LOG.exception('Fehlerstatus konnte nicht gespeichert werden')
            progress('Fehler', str(e))
        finally:
            if STATE.get('phase') not in ('Fehler', 'Gestoppt', 'Keine Änderungen'):
                progress('Durchgang beendet', 'Einzelplaylist abgeschlossen; Ergebnis unter Übersicht')
            with STATE_LOCK:
                STATE['running'] = False
    threading.Thread(target=task, daemon=True).start()
    return True


def scheduler():
    while True:
        cfg = read_config()
        if cfg.get('auto_sync') and cfg.get('interval_seconds', 0) > 0 and not STATE['running']:
            try:
                if has_pending_work(config()):
                    start_worker(False)
            except Exception as exc:
                LOG.warning('Automatische Vorpruefung fehlgeschlagen: %s',exc)
        time.sleep(30 if not cfg.get('interval_seconds') else max(60, min(86400, int(cfg['interval_seconds']))))


def install_service():
    if os.geteuid() != 0:
        raise RuntimeError('Dienstinstallation braucht sudo/root')
    dest = BASE / 'vaultune.py'
    current = Path(__file__).resolve()
    if current != dest:
        import shutil
        shutil.copy2(current, dest)
        dest.chmod(0o755)
    unit = Path('/etc/systemd/system/vaultune-bridge.service')
    if unit.exists() and 'Vaultune Bridge' not in unit.read_text():
        raise RuntimeError('Bestehende systemd-Unit wird nicht ueberschrieben')
    unit.write_text('[Unit]\nDescription=Vaultune Bridge\nAfter=network-online.target docker.service\nWants=network-online.target\n[Service]\nType=simple\nExecStart=/usr/bin/python3 /opt/jfms/vaultune/vaultune.py\nWorkingDirectory=/opt/jfms/vaultune\nRestart=on-failure\nRestartSec=10\n[Install]\nWantedBy=multi-user.target\n')
    for cmd in (['systemctl', 'daemon-reload'], ['systemctl', 'enable', 'vaultune-bridge.service']):
        subprocess.run(cmd, check=True, timeout=20)
    return 'Dienst installiert'



PUSH_SUBS = BASE / 'push-subscriptions.json'
PUSH_KEY = BASE / 'push-vapid-private.pem'
PUSH_PUBLIC = BASE / 'push-vapid-public.txt'
PUSH_PYTHON = BASE / '.push-venv' / 'bin' / 'python'
PUSH_LOCK = threading.RLock()
PUSH_WORKER = r"""self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch(x){}e.waitUntil(self.registration.showNotification('Vaultune: Fehler',{body:String(d.message||'Synchronisierung fehlgeschlagen').slice(0,160),tag:'vaultune-error',data:{url:'/'}}))});self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil(clients.openWindow('/'))});"""

def push_subscriptions():
    if not PUSH_SUBS.exists():
        return []
    try:
        data=json.loads(PUSH_SUBS.read_text())
        return data if isinstance(data,list) else []
    except (ValueError,OSError):
        LOG.warning('Push-Abonnements nicht lesbar')
        return []

def store_push_subscription(sub):
    from urllib.parse import urlsplit
    if not isinstance(sub,dict):
        raise ValueError('Ungueltiges Push-Abonnement')
    endpoint=sub.get('endpoint','')
    u=urlsplit(endpoint)
    host=(u.hostname or '').lower()
    permitted=('push.apple.com','push.services.mozilla.com','fcm.googleapis.com','googleapis.com','windows.com')
    if u.scheme!='https' or not any(host==h or host.endswith('.'+h) for h in permitted) or len(endpoint)>4096:
        raise ValueError('Unbekannter Push-Anbieter')
    keys=sub.get('keys') or {}
    if not all(isinstance(keys.get(k),str) and 10<len(keys[k])<512 for k in ('auth','p256dh')):
        raise ValueError('Ungueltige Push-Schluessel')
    with PUSH_LOCK:
        rows=[r for r in push_subscriptions() if r.get('endpoint')!=endpoint]
        rows.append({'endpoint':endpoint,'keys':{'auth':keys['auth'],'p256dh':keys['p256dh']}})
        rows=rows[-8:]
        temp=PUSH_SUBS.with_suffix('.tmp')
        temp.write_text(json.dumps(rows))
        os.chmod(temp,0o600)
        temp.replace(PUSH_SUBS)

def push_error(message):
    if not PUSH_PYTHON.is_file() or not PUSH_KEY.is_file():
        return
    payload=json.dumps({'message':str(message)[:160]},ensure_ascii=False)
    with PUSH_LOCK:
        subscriptions=push_subscriptions()
    for sub in subscriptions:
        try:
            code='from pywebpush import webpush;import json,sys;webpush(subscription_info=json.loads(sys.argv[1]),data=sys.argv[2],vapid_private_key=sys.argv[3],vapid_claims={"sub":"mailto:vaultune@localhost"},ttl=3600,timeout=10)'
            subprocess.run([str(PUSH_PYTHON),'-c',code,json.dumps(sub),payload,str(PUSH_KEY)],check=True,timeout=20,capture_output=True)
        except Exception as exc:
            LOG.warning('Push-Zustellung fehlgeschlagen: %s',str(exc)[:160])

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, obj, content_type='application/json'):
        body = obj.encode() if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        from http.cookies import SimpleCookie
        try:
            jar = SimpleCookie()
            jar.load(self.headers.get('Cookie', ''))
            cookie = jar.get('vaultune_session')
            if not cookie:
                return False
            with SESSION_LOCK:
                expiry = SESSIONS.get(cookie.value, 0)
                if expiry <= time.time():
                    SESSIONS.pop(cookie.value, None)
                    return False
                return True
        except Exception:
            return False

    def require_auth(self):
        if self.authorized():
            return True
        if self.path == '/':
            self.send(200, LOGIN_PAGE, 'text/html')
        else:
            self.send(401, {'error': 'Bitte erneut anmelden'})
        return False

    def check_password(self, password):
        if not AUTH.exists() or not isinstance(password, str) or len(password) > 1024:
            return False
        try:
            record = json.loads(AUTH.read_text())
            expected = bytes.fromhex(record['hash'])
            candidate = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(record['salt']), 300000)
            return hmac.compare_digest(candidate, expected)
        except (ValueError, KeyError, OSError):
            return False

    def login_request(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            self.send(415, {'error': 'Ungültiges Format'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2048:
                raise ValueError('Ungültige Anfrage')
            data = json.loads(self.rfile.read(length))
            valid = isinstance(data, dict) and data.get('username') == 'admin' and self.check_password(data.get('password'))
        except (ValueError, TypeError, json.JSONDecodeError):
            valid = False
        if not valid:
            time.sleep(0.6)
            self.send(401, {'error': 'Anmeldung fehlgeschlagen'})
            return
        session = secrets.token_urlsafe(32)
        with SESSION_LOCK:
            for key, expiry in list(SESSIONS.items()):
                if expiry <= time.time():
                    SESSIONS.pop(key, None)
            SESSIONS[session] = time.time() + 12 * 3600
        secure = self.headers.get('X-Forwarded-Proto', '').lower() == 'https'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Set-Cookie', 'vaultune_session=' + session + '; Path=/; HttpOnly; SameSite=Strict' + ('; Secure' if secure else ''))
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def trusted(self):
        return bool(self.headers.get('Host'))

    def do_GET(self):
        if not self.require_auth():
            return
        if not self.trusted():
            self.send(403, {'error': 'Ungueltiger Host'})
            return
        try:
            if self.path == '/':
                self.send(200, PAGE.replace('__CSRF__', CSRF), 'text/html')
            elif self.path == '/sw.js':
                self.send(200,PUSH_WORKER,'application/javascript')
            elif self.path == '/manifest.webmanifest':
                self.send(200,{'name':'Vaultune Bridge','short_name':'Vaultune','start_url':'/','scope':'/','display':'standalone','background_color':'#151b25','theme_color':'#151b25'},'application/manifest+json')
            elif self.path == '/api/push-key':
                self.send(200,{'key':PUSH_PUBLIC.read_text().strip() if PUSH_PUBLIC.exists() else ''})
            elif self.path == '/api/config':
                self.send(200, read_config())
            elif self.path == '/api/dt-users':
                cfg = config()
                token = login(cfg)
                self.send(200, {'users': folder_users(cfg)})
            elif self.path == '/api/users':
                cfg = config()
                self.send(200, {'users': sorted(u['Name'] for u in jf(cfg, '/Users') if u.get('Name'))})
            elif self.path == '/api/playlists':
                cfg = config()
                token = login(cfg)
                rows = dt_playlists(cfg, token)
                self.send(200, {'playlists': [{'owner': p.get('owner'), 'name': p.get('name'), 'count': p.get('count'), 'manual': p.get('manual'), 'visibility': p.get('visibility'), 'files': p.get('files', [])} for p in rows if not p.get('liked')]})
            elif self.path == '/api/jf-playlists':
                cfg = config()
                out = []
                for u in jf(cfg, '/Users'):
                    for pl in jf(cfg, f"/Users/{u['Id']}/Items", params={'Recursive':'true','IncludeItemTypes':'Playlist','Limit':10000}).get('Items',[]):
                        out.append({'id':pl['Id'],'name':pl.get('Name'),'user':u['Name']})
                self.send(200, {'playlists':out})
            elif self.path == '/api/manual-inventory':
                self.send(200, {'items': manual_inventory(config())})
            elif self.path == '/api/sync-results':
                  conn = initdb()
                  try:
                      rows = conn.execute('SELECT account, playlist, status, detail, updated_at FROM sync_results ORDER BY updated_at DESC, account, playlist LIMIT 250').fetchall()
                      self.send(200, {'items': [dict(user=r[0], playlist=r[1], status=r[2], detail=r[3], time=r[4]) for r in rows]})
                  finally:
                      conn.close()
            elif self.path == '/api/queue-preview':
                self.send(200, {'items': preview_queue(config())})
            elif self.path == '/api/queue-issues':
                self.send(200, {'issues': queue_issues(config())})
            elif self.path == '/api/status':
                cfg = read_config()
                history = []
                if DB.exists():
                    conn = initdb()
                    history = [dict(account=r[0], playlist=r[1], jellyfin_id=r[2]) for r in conn.execute('SELECT account, playlist, jellyfin_id FROM playlist_state ORDER BY rowid DESC LIMIT 30')]
                    conn.close()
                self.send(200, {'running': STATE['running'], 'auto_sync': cfg.get('auto_sync'), 'configured': bool(cfg.get('accounts') and cfg.get('jellyfin_api_key')), 'history': history, 'phase': STATE['phase'], 'detail': STATE['detail'], 'steps': STATE['steps'], 'origin': STATE['origin'], 'last_warning': STATE['warning'], 'paused': CONTROL['pause'], 'stopping': CONTROL['stop']})
            elif self.path == '/api/logs':
                self.send(200, {'lines': LOG_LINES[-200:]})
            else:
                self.send(404, {'error': 'Nicht gefunden'})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def do_POST(self):
        if self.path == '/api/login':
            self.login_request()
            return
        if not self.require_auth():
            return
        if not self.trusted():
            self.send(403, {'error': 'Ungueltiger Host'})
            return
        if self.headers.get('X-Vaultune-CSRF') != CSRF:
            self.send(403, {'error': 'CSRF-Pruefung fehlgeschlagen'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length > 200000 or length < 0:
                raise ValueError('Anfrage zu gross')
            data = json.loads(self.rfile.read(length) or b'{}')
            if STATE['running'] and self.path not in ('/api/control','/api/push-subscribe'):
                self.send(409, {'error': 'Synchronisierung aktiv. Bitte warten.'})
                return
            if self.path == '/api/logout':
                from http.cookies import SimpleCookie
                jar=SimpleCookie()
                jar.load(self.headers.get('Cookie',''))
                cookie=jar.get('vaultune_session')
                if cookie:
                    with SESSION_LOCK:
                        SESSIONS.pop(cookie.value,None)
                self.send_response(200)
                self.send_header('Set-Cookie','vaultune_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0')
                self.send_header('Content-Length','11')
                self.send_header('Content-Type','application/json')
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
            elif self.path == '/api/push-subscribe':
                store_push_subscription(data)
                self.send(200,{'message':'Fehler-Push aktiviert'})
            elif self.path == '/api/setup-test':
                trial = read_config()
                for key in ('jellyfin_url', 'jellyfin_api_key', 'downtify_url', 'downtify_admin', 'downtify_password'):
                    trial[key] = str(data.get(key, '')).strip()
                if not all(trial[k] for k in ('jellyfin_url','jellyfin_api_key','downtify_url','downtify_admin','downtify_password')):
                    raise ValueError('Alle API-Zugangsdaten sind erforderlich')
                jf_users = jf(trial, '/Users')
                login(trial)
                dt_users = folder_users(trial)
                if not isinstance(jf_users, list) or not isinstance(dt_users, list):
                    raise ValueError('API-Nutzerlisten sind nicht lesbar')
                root = Path(str(data.get('library_dir', '')))
                if not root.is_absolute() or str(root) in ('/', '/mnt', '/opt'):
                    raise ValueError('Bitte einen sicheren absoluten Jellyfin-Zielpfad angeben')
                self.send(200, {'message': 'Beide APIs erreichbar'})
            elif self.path == '/api/config':
                write_config(data)
                self.send(200, {'message': 'Gespeichert'})
            elif self.path == '/api/control':
                action=str(data.get('action') or '')
                if action not in ('pause','resume','stop'):
                    raise ValueError('Unbekannte Aktion')
                with CONTROL_LOCK:
                    if not STATE['running']:
                        raise ValueError('Kein aktiver Lauf')
                    if action == 'pause':
                        CONTROL['pause'] = True
                    elif action == 'resume':
                        CONTROL['pause'] = False
                    else:
                        CONTROL['stop'] = True
                        CONTROL['pause'] = False
                self.send(200,{'message':{'pause':'Pause angefordert','resume':'Fortgesetzt','stop':'Stopp nach aktuellem Dateischritt angefordert'}[action]})
            elif self.path in ('/api/check', '/api/run'):
                cfg = config()
                if not any(a.get('enabled') and a.get('jellyfin_user') for a in cfg['accounts']):
                    raise ValueError('Kein aktiver zugeordneter Nutzer. Bitte zuerst Nutzer zuordnen.')
                if not start_worker(self.path == '/api/check'):
                    self.send(409, {'error': 'Lauf bereits aktiv'})
                else:
                    self.send(200, {'message': 'Pruefung gestartet' if self.path == '/api/check' else 'Synchronisierung gestartet'})
            elif self.path == '/api/folder-delete':
                raise ValueError('Alte unsichere Loeschfunktion deaktiviert; bitte Manuell verwenden')
            elif self.path == '/api/playlist-manage':
                cfg = config()
                pid = str(data.get('id', ''))
                operation = data.get('operation')
                if not pid or operation not in ('rename','privacy','merge'):
                    raise ValueError('Ungueltige Playlist-Aktion')
                if operation == 'rename':
                    name = safe(data.get('name'))
                    jf(cfg, f'/Playlists/{pid}', method='POST', data={'Name':name})
                elif operation == 'privacy':
                    jf(cfg, f'/Playlists/{pid}', method='POST', data={'IsPublic':bool(data.get('public'))})
                else:
                    other = str(data.get('source',''))
                    if not other or other == pid:
                        raise ValueError('Quellplaylist fehlt')
                    source_ids = playlist_items(cfg, other, data.get('user_id',''))
                    existing = playlist_items(cfg, pid, data.get('user_id',''))
                    add = sorted(source_ids - existing)
                    for i in range(0,len(add),100):
                        jf(cfg, f'/Playlists/{pid}/Items', method='POST', params={'Ids':','.join(add[i:i+100]),'UserId':data.get('user_id','')})
                self.send(200, {'message':'Playlist aktualisiert'})
            elif self.path == '/api/manual-cleanup':
                if STATE['running']:
                    self.send(409, {'error': 'Waehrend Synchronisierung gesperrt'})
                    return
                cfg = config()
                user = str(data.get('user', ''))
                playlist = str(data.get('playlist', ''))
                action = str(data.get('action', ''))
                if action not in ('preview', 'quarantine'):
                    raise ValueError('Unbekannte Aktion')
                folders = manual_targets(cfg, user, playlist)
                if action == 'preview':
                    self.send(200, {'items': [{'playlist': n, 'path': str(p)} for n,p in folders]})
                else:
                    if data.get('confirm') != 'MUSIK SICHERN':
                        raise ValueError('Bestaetigung MUSIK SICHERN erforderlich')
                    self.send(200, {'items': quarantine_managed(cfg, user, playlist), 'message': 'Musikdateien in Quarantaene verschoben, nicht geloescht'})
            elif self.path == '/api/manual-jf-playlist':
                if STATE['running']:
                    self.send(409, {'error': 'Waehrend Synchronisierung gesperrt'})
                    return
                cfg = config()
                user = str(data.get('user',''))
                playlist = str(data.get('playlist',''))
                if data.get('confirm') != 'PLAYLIST ENTFERNEN':
                    raise ValueError('Bestaetigung PLAYLIST ENTFERNEN erforderlich')
                conn = initdb()
                try:
                    known = conn.execute('SELECT jellyfin_id FROM playlist_state WHERE account=? AND playlist=?', (user,playlist)).fetchone()
                    if not known:
                        raise ValueError('Nur von Vaultune verwaltete Playlists koennen entfernt werden')
                    account = next((a for a in cfg['accounts'] if a.get('downtify_user') == user),None)
                    if not account:
                        raise ValueError('Nutzer fehlt')
                    uid = jellyfin_user(cfg, account['jellyfin_user'])
                    if find_playlist(cfg, uid, playlist) != known[0]:
                        raise ValueError('Jellyfin-Playlist-ID stimmt nicht mehr ueberein')
                    jf(cfg, '/Items/' + known[0], method='DELETE')
                    conn.execute('DELETE FROM playlist_state WHERE account=? AND playlist=?', (user,playlist))
                    conn.commit()
                    self.send(200, {'message': 'Jellyfin-Playlist entfernt; Musikdateien bleiben erhalten'})
                finally:
                    conn.close()
            elif self.path == '/api/restore-archive':
                if STATE['running']:
                    self.send(409,{'error':'Synchronisierung laeuft'})
                    return
                cfg=config()
                user=str(data.get('user') or '')
                name=str(data.get('name') or '')
                if not any(a.get('enabled') and a.get('jellyfin_user') and a.get('downtify_user') == user for a in cfg['accounts']):
                    raise ValueError('Nutzer nicht aktiv')
                conn=initdb()
                try:
                    if not archived_state(conn,user,name):
                        raise ValueError('Kein archivierter Eintrag vorhanden')
                    conn.execute('UPDATE archived_playlists SET restore_requested=1 WHERE account=? AND playlist=?',(safe(user),safe(name)))
                    conn.execute('INSERT OR IGNORE INTO retry_queue VALUES (?,?)',(safe(user),safe(name)))
                    conn.commit()
                    self.send(200,{'message':'Wiederherstellung fuer naechsten Lauf vorgemerkt'})
                finally:
                    conn.close()
            elif self.path == '/api/retry-queue':
                if STATE['running']:
                    self.send(409, {'error':'Während einer Synchronisierung gesperrt'})
                    return
                cfg = config()
                user = str(data.get('user') or '')
                name = str(data.get('name') or '')
                enabled = bool(data.get('queued', True))
                if not name or len(name) > 250 or not any(a.get('enabled') and a.get('jellyfin_user') and a.get('downtify_user') == user for a in cfg['accounts']):
                    raise ValueError('Aktive Nutzerzuordnung und Playlist erforderlich')
                token = login(cfg)
                live = dt_playlists(cfg, token)
                conn = initdb()
                try:
                    key = resolve_manual_playlist(conn,user,name,live)
                    exists = any(isinstance(p,dict) and p.get('owner') == user and p.get('name') == name and not p.get('liked') for p in live)
                    known = conn.execute('SELECT 1 FROM manifests WHERE account=? AND playlist=?',(user,key)).fetchone()
                    if not exists and not known:
                        raise ValueError('Playlist weder bei Downtify noch im Zwischenstand bekannt')
                    if enabled:
                        conn.execute('INSERT OR IGNORE INTO retry_queue VALUES (?,?)',(user,key))
                    else:
                        conn.execute('DELETE FROM retry_queue WHERE account=? AND playlist=?',(user,key))
                    conn.commit()
                    self.send(200, {'message':'Für nächsten Durchgang vorgemerkt' if enabled else 'Vormerkung entfernt'})
                finally:
                    conn.close()
            elif self.path == '/api/playlist':
                if not isinstance(data, dict):
                    raise ValueError('Ungueltige Anfrage')
                if not start_playlist_worker(data.get('account'), data.get('name')):
                    self.send(409, {'error': 'Lauf bereits aktiv'})
                else:
                    self.send(200, {'message': 'Playlist-Synchronisierung gestartet'})
            elif self.path == '/api/install':
                self.send(200, {'message': install_service()})
            else:
                self.send(404, {'error': 'Nicht gefunden'})
        except Exception as e:
            self.send(400, {'error': str(e)})


def initial_audit():
    marker = BASE / '.vaultune-v9-audit'
    if marker.exists():
        return
    try:
        conn=initdb()
        try:
            archived=conn.execute('SELECT COUNT(*) FROM archived_playlists').fetchone()[0]
            moved=conn.execute('SELECT COUNT(*) FROM moved').fetchone()[0]
            pending=conn.execute('SELECT COUNT(*) FROM retry_queue').fetchone()[0]
            missing=0
            for (destination,digest) in conn.execute('SELECT destination,digest FROM moved'):
                try:
                    if not Path(destination).is_file() or sha256(Path(destination)) != digest:
                        missing += 1
                except OSError:
                    missing += 1
            LOG.info('INSTALLATIONSPRUEFUNG: %d archivierte Playlists, %d registrierte Titel, %d Vormerkungen, %d fehlende/abweichende Zieldateien; keine Quelldateien geloescht',archived,moved,pending,missing)
            if missing:
                LOG.warning('INSTALLATIONSPRUEFUNG: %d Zieldateien fehlen oder weichen ab; bei naechstem Durchgang erneut pruefen',missing)
            marker.write_text(time.strftime('%Y-%m-%d %H:%M:%S')+'\n')
        finally:
            conn.close()
    except Exception as e:
        LOG.warning('INSTALLATIONSPRUEFUNG nicht abgeschlossen: %s',e)

def main():
    parser = argparse.ArgumentParser(description='Vaultune Bridge')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--install-service', action='store_true')
    parser.add_argument('--gui', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    memory = MemoryLog()
    memory.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(memory)
    BASE.mkdir(parents=True, exist_ok=True)
    if args.install_service:
        install_service()
        subprocess.run(['systemctl', 'start', 'vaultune-bridge.service'], check=True, timeout=20)
        return
    if not (args.once or args.check or args.gui) and os.geteuid() == 0 and not os.environ.get('INVOCATION_ID'):
        install_service()
        subprocess.run(['systemctl', 'start', 'vaultune-bridge.service'], check=True, timeout=20)
        return
    lock = (BASE / 'bridge.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('Andere Vaultune-Bridge-Instanz laeuft bereits')
    if args.once or args.check:
        worker(args.check)
        return
    if not CONFIG.exists():
        write_config({})
    if not AUTH.exists():
        raise SystemExit('Admin-Zugang fehlt. Bitte setup.sh erneut ausfuehren.')
    initial_audit()
    threading.Thread(target=scheduler, daemon=True).start()
    port = int(read_config().get('web_port', 8099))
    LOG.info('GUI erreichbar unter http://127.0.0.1:%d', port)
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()


if __name__ == '__main__':
    main()

__VAULTUNE_V2_SOURCE__
EXPECTED=97a80ff422b708d3fcce9c2c0fbe426a26c96a6de18a0e097983cf010ca67b59
ACTUAL=$(sha256sum "$TMP" | cut -d ' ' -f 1)
if [ "$ACTUAL" != "$EXPECTED" ]; then printf 'Integritaetsfehler: erwartet %s, erhalten %s; Installation unveraendert\n' "$EXPECTED" "$ACTUAL" >&2; exit 1; fi
echo '  OK: Integritaet des eingebetteten Programms'
python3 -m py_compile "$TMP"
python3 - "$TMP" <<'PYTEST'
import runpy,sys
app=runpy.run_path(sys.argv[1])
assert callable(app['process']) and 'Vaultune Bridge' in app['PAGE']
PYTEST
if [ ! -f "$TARGET/vaultune.py" ]; then echo 'V1 fehlt, sichere Migration nicht moeglich' >&2; exit 1; fi
if ! grep -q 'Vaultune Bridge' "$TARGET/vaultune.py"; then echo 'Unbekannte bestehende Anwendung' >&2; exit 1; fi
BACKUP="$TARGET/backup-v1-$(date +%Y%m%d-%H%M%S)"
install -d -m 700 "$BACKUP"
for f in vaultune.py config.json admin-auth.json; do
  if [ -f "$TARGET/$f" ]; then cp -p "$TARGET/$f" "$BACKUP/$f"; fi
done
if [ -f "$TARGET/state.sqlite" ]; then
  python3 - "$TARGET/state.sqlite" "$BACKUP/state.sqlite" <<'PYDB'
import sqlite3,sys
source=sqlite3.connect(sys.argv[1]); dest=sqlite3.connect(sys.argv[2]); source.backup(dest); dest.close(); source.close()
PYDB
fi
if command -v openssl >/dev/null 2>&1 && python3 -m venv --help >/dev/null 2>&1; then
  if [ ! -f "$TARGET/push-vapid-private.pem" ]; then
    openssl ecparam -name prime256v1 -genkey -noout -out "$TARGET/push-vapid-private.pem"
    chmod 600 "$TARGET/push-vapid-private.pem"
  fi
  if [ ! -x "$TARGET/.push-venv/bin/python" ]; then python3 -m venv "$TARGET/.push-venv" || true; fi
  if [ -x "$TARGET/.push-venv/bin/python" ]; then
    "$TARGET/.push-venv/bin/python" -m pip -q install pywebpush || true
    if "$TARGET/.push-venv/bin/python" -c "import pywebpush" >/dev/null 2>&1; then
    openssl pkey -in "$TARGET/push-vapid-private.pem" -pubout -outform DER 2>/dev/null | python3 -c 'import sys,base64;d=sys.stdin.buffer.read();assert len(d)>=65 and d[-65]==4;print(base64.urlsafe_b64encode(d[-65:]).decode().rstrip("="))' > "$TARGET/push-vapid-public.txt" || rm -f "$TARGET/push-vapid-public.txt"
    chmod 600 "$TARGET/push-vapid-public.txt" 2>/dev/null || true
    else rm -f "$TARGET/push-vapid-public.txt"; fi
  fi
fi
systemctl stop vaultune-bridge.service
install -m 700 "$TMP" "$TARGET/vaultune.py"
START_OK=0
if systemctl start vaultune-bridge.service; then
  sleep 3
  if systemctl is-active --quiet vaultune-bridge.service; then START_OK=1; fi
fi
if [ "$START_OK" -ne 1 ]; then
  echo 'Vaultune-Start fehlgeschlagen; vorherige Version wird wiederhergestellt' >&2
  systemctl stop vaultune-bridge.service || true
  cp -p "$BACKUP/vaultune.py" "$TARGET/vaultune.py"
  for f in config.json admin-auth.json; do
    if [ -f "$BACKUP/$f" ]; then cp -p "$BACKUP/$f" "$TARGET/$f"; fi
  done
  if [ -f "$BACKUP/state.sqlite" ]; then
    rm -f "$TARGET/state.sqlite-wal" "$TARGET/state.sqlite-shm"
    cp -p "$BACKUP/state.sqlite" "$TARGET/state.sqlite"
  fi
  if ! systemctl start vaultune-bridge.service; then
    echo 'ROLLBACK: Auch die vorherige Version startet nicht. Backup: '"$BACKUP" >&2
  fi
  exit 1
fi
printf '\nVaultune Bridge gestartet. GUI: http://127.0.0.1:8099\nBackup: %s\n' "$BACKUP"
