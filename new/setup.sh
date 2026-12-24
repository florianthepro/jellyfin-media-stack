#!/usr/bin/env bash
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
TMP="$TARGET/.vaultune.py.new"
cat > "$TMP" <<'__VAULTUNE_PYTHON_SOURCE_87a2e6__'
#!/usr/bin/env python3
"""Vaultune Bridge: conservative Downtify-to-Jellyfin playlist mover, Python stdlib only."""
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
    for a in cfg['accounts']:
        if not a.get('enabled') or not a.get('jellyfin_user'):
            continue
        user = a['downtify_user']
        target = str(a.get('custom_target') or (Path(cfg['library_dir']) / safe(a['jellyfin_user'])))
        own = [p for p in playlists if p.get('owner') == user and not p.get('liked')]
        if not own:
            rows.append({'user': user, 'name': '', 'target': target, 'count': 0, 'status': 'Keine Playlists von der API gemeldet'})
        for pl in own[:200]:
            files = pl.get('files') or []
            count = pl.get('count')
            state = 'Vorprüfung beim Start erforderlich'
            if not files or count != len(files):
                state = 'Warten: Dateiliste unvollständig'
            rows.append({'user': user, 'name': str(pl.get('name', '')),
                         'target': str(Path(target) / safe(pl.get('name', 'Unbenannt'))),
                         'count': len(files), 'status': state})
    return rows[:500]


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
    c.execute('CREATE TABLE IF NOT EXISTS playlist_state (account TEXT, playlist TEXT, jellyfin_id TEXT, PRIMARY KEY(account, playlist))')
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
        rel = relative(f)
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
    if src.stat().st_dev == dest.parent.stat().st_dev:
        os.rename(src, dest)
        return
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


def process(cfg, conn, account, token, pl, shared):
    dt_user = safe(account['downtify_user'])
    if not account.get('enabled') or not account.get('jellyfin_user'):
        raise RuntimeError('Nutzer nicht vollstaendig zugeordnet, bleibt inaktiv')
    jf_name = safe(account['jellyfin_user'])
    name = safe(pl['name'])
    files = pl.get('files') or []
    if not isinstance(files, list) or not files:
        raise RuntimeError('Noch keine heruntergeladenen Titel in der Playlist vorhanden')
    if pl.get('count') != len(files):
        raise RuntimeError('Downtify-Playlistliste wird noch aufgebaut')
    queue = request(cfg['downtify_url'], '/api/queue', token)
    if not isinstance(queue, list):
        raise RuntimeError('Downtify-Queue ist nicht lesbar')
    queue_active = any(isinstance(job, dict) and str(job.get('status', '')).lower() in ('queued', 'downloading', 'pending', 'running', 'processing') for job in queue)
    source_root = Path(cfg['downloads_dir']).resolve()
    sources = []
    waiting = []
    for f in dict.fromkeys(files):
        try:
            rel = relative(f)
            if rel.suffix.lower() not in AUDIO or shared.get(f, 0) > 1:
                waiting.append(str(f) + ' (gemeinsam genutzt oder kein Audio)')
                continue
            prior = conn.execute('SELECT destination, digest FROM moved WHERE account=? AND playlist=? AND source=?',
                                 (dt_user, name, str(rel))).fetchone()
            if prior:
                dest = Path(prior[0])
                if not dest.is_file() or sha256(dest) != prior[1]:
                    waiting.append(str(rel) + ' (verschobene Datei nicht mehr intakt)')
                    continue
                sources.append((str(rel), source_root / rel, 0, 0, prior[1]))
                continue
            if queue_active:
                waiting.append(str(rel) + ' (Downtify lädt noch; auf Queue warten)')
                continue
            src = source_root / rel
            if src.is_symlink() or not src.is_file() or not src.resolve().is_relative_to(source_root):
                waiting.append(str(rel) + ' (Datei fehlt)')
                continue
            st = src.stat()
            if st.st_size <= 0 or time.time() - max(st.st_mtime, st.st_ctime) < cfg['settle_seconds']:
                waiting.append(str(rel) + ' (Download noch nicht stabil)')
                continue
            sources.append((str(rel), src, st.st_size, st.st_mtime_ns, sha256(src)))
        except (ValueError, OSError) as exc:
            waiting.append(str(f) + ' (' + str(exc) + ')')
    if waiting:
        STATE['warning'] = f'{dt_user}/{name}: {len(waiting)} Titel noch offen'
        LOG.warning('TEILWEISE %s/%s: %d Titel noch offen; %s', dt_user, name, len(waiting), '; '.join(waiting[:5]))
    if not sources:
        raise RuntimeError(f'{len(waiting)} Titel noch offen; kein stabiler Titel zur Übertragung')
    conn.execute('INSERT OR REPLACE INTO manifests VALUES (?, ?, ?)',
                 (dt_user, name, json.dumps([(rel, str(src), size, mtime, digest) for rel, src, size, mtime, digest in sources])))
    conn.commit()
    uid = jellyfin_user(cfg, jf_name)
    existing_playlist = find_playlist(cfg, uid, name)
    known_playlist = conn.execute('SELECT jellyfin_id FROM playlist_state WHERE account=? AND playlist=?', (dt_user, name)).fetchone()
    if existing_playlist and (not known_playlist or known_playlist[0] != existing_playlist):
        raise RuntimeError('Gleichnamige fremde Playlist vorhanden; kein automatisches Aendern')
    root = Path(cfg['library_dir']).resolve()
    user_target = Path(account.get('custom_target') or (root / safe(jf_name))).resolve()
    if not account.get('custom_target') and (not user_target.is_relative_to(root) or user_target == root):
        raise RuntimeError('Nutzerziel ausserhalb der Jellyfin-Musikbibliothek')
    if account.get('custom_target') and not account.get('custom_container_path'):
        raise RuntimeError('Custom-Ziel ohne Jellyfin-Containerpfad')
    destdir = user_target / name
    destdir.mkdir(parents=True, exist_ok=True)
    if not destdir.resolve().is_relative_to(user_target):
        raise RuntimeError('Unsicherer Zielpfad')
    moved = []
    for rel, src, size, mtime, digest in sources:
        row = conn.execute('SELECT destination, digest FROM moved WHERE account=? AND playlist=? AND source=?',
                           (dt_user, name, rel)).fetchone()
        if row:
            dest = Path(row[0])
            if not dest.is_file() or sha256(dest) != row[1]:
                raise RuntimeError(f'Bereits verschobene Datei fehlt oder veraendert: {rel}')
            moved.append(dest)
            continue
        dest = destdir / relative(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if sha256(dest) != digest or dest.stat().st_size != size:
                raise RuntimeError(f'Zieldatei existiert bereits, keine Ueberschreibung: {dest}')
            if src.stat().st_size != size or src.stat().st_mtime_ns != mtime or sha256(src) != digest:
                raise RuntimeError(f'Quelle geaendert, vorhandenes Ziel nicht zugeordnet: {rel}')
            conn.execute('INSERT INTO moved VALUES (?, ?, ?, ?, ?)', (dt_user, name, rel, str(dest), digest))
            conn.commit()
            src.unlink()
            moved.append(dest)
            continue
        if src.stat().st_size != size or src.stat().st_mtime_ns != mtime or sha256(src) != digest:
            raise RuntimeError(f'Quelle hat sich geaendert: {rel}')
        transfer_verified(src, dest, size, mtime, digest)
        conn.execute('INSERT INTO moved VALUES (?, ?, ?, ?, ?)', (dt_user, name, rel, str(dest), digest))
        conn.commit()
        if src.exists():
            if src.stat().st_size != size or src.stat().st_mtime_ns != mtime or sha256(src) != digest:
                raise RuntimeError(f'Quelle nach Uebertragung veraendert; nicht geloescht: {rel}')
            src.unlink()
        moved.append(dest)
        LOG.info('VERSCHOBEN %s -> %s', src, dest)
    progress('Jellyfin Bibliotheksscan', 'Bibliothek aktualisieren und auf Indizierung warten')
    jf(cfg, '/Library/Refresh', method='POST')
    container_base = account.get('custom_container_path') if account.get('custom_target') else None
    if account.get('custom_target') and not container_base:
        raise RuntimeError('Custom-Ziel braucht auch den Containerpfad in Jellyfin')
    expected = {str((Path(container_base) / p.relative_to(user_target)) if container_base else (Path(cfg['jellyfin_container_prefix']) / p.relative_to(root))): p for p in moved}
    deadline = time.monotonic() + cfg['scan_wait_seconds']
    ids = None
    while time.monotonic() < deadline:
        available = all_audio(cfg, uid)
        if all(path in available for path in expected):
            ids = [available[path] for path in expected]
            break
        time.sleep(5)
    if not ids:
        raise RuntimeError('Jellyfin hat noch nicht alle Dateien indexiert; naechster Lauf versucht es erneut')
    progress('Playlist integrieren', f'{jf_name} / {name}')
    pid = find_playlist(cfg, uid, name)
    known_pid = conn.execute('SELECT jellyfin_id FROM playlist_state WHERE account=? AND playlist=?', (dt_user, name)).fetchone()
    if pid and (not known_pid or known_pid[0] != pid):
        raise RuntimeError('Gleichnamige fremde Playlist vorhanden; kein automatisches Aendern')
    if not pid:
        d = jf(cfg, '/Playlists', method='POST', data={
            'Name': name, 'UserId': uid, 'IsPublic': False, 'MediaType': 'Audio', 'Ids': ids})
        pid = d.get('Id') if isinstance(d, dict) else None
        if not pid:
            raise RuntimeError('Jellyfin-Playlist nicht erstellt')
    else:
        existing = playlist_items(cfg, pid, uid)
        missing = [i for i in ids if i not in existing]
        for n in range(0, len(missing), 100):
            jf(cfg, f'/Playlists/{pid}/Items', method='POST', params={
                'Ids': ','.join(missing[n:n + 100]), 'UserId': uid})
    verified = False
    for _ in range(12):
        if set(ids).issubset(playlist_items(cfg, pid, uid)):
            verified = True
            break
        time.sleep(2)
    if not verified:
        raise RuntimeError('Jellyfin-Playlist-Verifikation fehlgeschlagen')
    conn.execute('INSERT OR REPLACE INTO playlist_state VALUES (?, ?, ?)', (dt_user, name, pid))
    conn.commit()
    LOG.info('%s %s/%s: %d Titel in Jellyfin, %d noch offen', 'TEILWEISE' if waiting else 'FERTIG', jf_name, name, len(ids), len(waiting))


def dt_playlists(cfg, token):
    rows = request(cfg['downtify_url'], '/playlists', token)
    if not isinstance(rows, list):
        raise RuntimeError('Downtify-Playlistantwort ungueltig')
    return rows


def cycle(cfg, conn, dry=False):
    progress('Downtify API', 'Playlists abrufen')
    token = login(cfg)
    playlists = dt_playlists(cfg, token)
    for account in cfg['accounts']:
        if not account.get('enabled') or not account.get('jellyfin_user'):
            continue
        username = account['downtify_user']
        own = [p for p in playlists if p.get('owner') == username and not p.get('liked')]
        known_names = {p.get('name') for p in own}
        for (saved_name,) in conn.execute('SELECT playlist FROM manifests WHERE account=?', (username,)):
            if saved_name not in known_names:
                own.append({'name': saved_name, 'files': [], 'count': 0, 'owner': username})
        shared = {}
        for pl in playlists:
            for f in set(pl.get('files') or []):
                shared[f] = shared.get(f, 0) + 1
        for pl in own:
            progress('Playlist prüfen', f"{username} / {pl.get('name', '')}")
            try:
                if dry:
                    paths = pl.get('files') or []
                    ready = 0
                    for f in paths:
                        try:
                            rel = relative(f)
                            src = Path(cfg['downloads_dir']).resolve() / rel
                            prior = conn.execute('SELECT destination FROM moved WHERE account=? AND playlist=? AND source=?', (username, pl['name'], str(rel))).fetchone()
                            if prior and Path(prior[0]).is_file():
                                ready += 1
                            elif src.is_file() and not src.is_symlink() and src.stat().st_size > 0 and time.time() - max(src.stat().st_mtime, src.stat().st_ctime) >= cfg['settle_seconds']:
                                ready += 1
                        except (ValueError, OSError):
                            pass
                    LOG.info('PRUEFUNG %s/%s: %d von %d vorhandenen Playlist-Titeln bereit', username, pl['name'], ready, len(paths))
                else:
                    process(cfg, conn, account, token, pl, shared)
                    progress('Playlist verarbeitet', f"{username} / {pl.get('name', '')}; offene Titel siehe Aktivität")
            except Exception as e:
                STATE['warning'] = f"{username}/{pl.get('name')}: {e}"
                LOG.warning('WARTET %s/%s: %s', username, pl.get('name'), e)
                progress('Wartet / Konflikt', f"{username} / {pl.get('name')}: {e}")


PAGE = r'''<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Vaultune</title><style>
:root{color-scheme:dark;font:15px system-ui;background:#0d1420;color:#edf3f9}*{box-sizing:border-box}body{margin:0}[hidden]{display:none!important}header{border-bottom:1px solid #29394e;background:#152236;padding:22px max(18px,calc((100% - 940px)/2))}h1{font-size:23px;margin:0}header p{color:#a5b5c9;margin:4px 0 0}main{max-width:940px;margin:auto;padding:22px 16px}nav{display:flex;gap:8px;margin-bottom:18px;flex-wrap:wrap}button{font:inherit;cursor:pointer;color:#eaf3f8;background:#273b50;border:1px solid #43596d;border-radius:7px;padding:9px 14px}button.active,button.primary{background:#087c76;border-color:#087c76}button:focus-visible,input:focus-visible{outline:2px solid #56d8ce}section{display:none}section.active{display:block}.advanced{grid-column:1/-1;color:#9fb3c9;font-size:13px}.advanced summary{cursor:pointer;padding:6px 0}.danger button{border-color:#8d4545;color:#ffb0b0}.entry{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:10px 12px!important;margin:6px 0!important}.entry>strong{min-width:140px}.entry>.fields{flex:1;min-width:250px;align-items:center}.entry label{margin:2px 0}.entry input,.entry select{padding:7px 9px}.entry .inline{white-space:nowrap}@media(max-width:640px){.entry>.fields{min-width:100%;grid-template-columns:1fr}}.statusbar{font-size:12px;color:#a7bcd0;border-bottom:1px solid #304257;padding:0 0 12px;margin-bottom:10px}.userlist .entry{display:grid!important;grid-template-columns:minmax(110px,1fr) minmax(220px,2fr) auto;gap:10px 16px!important;align-items:center}.userlist .entry>.fields{min-width:0;grid-template-columns:minmax(180px,1fr)}.userlist .entry>.fields .advanced{grid-column:1/-1}.userlist .entry>strong{min-width:0}.userlist .entry>.advanced{grid-column:1/-1}.userlist .entry .inline{margin:0}.userlist .entry label{font-size:12px}.userlist .entry select{width:100%}#jobstatus{border-color:#087c76}#jobsteps{max-height:260px;overflow:auto}#jobsteps .compactrow{font-size:12px}button:disabled,input:disabled,select:disabled{opacity:.45;cursor:not-allowed}@media(max-width:640px){.userlist .entry{grid-template-columns:1fr!important}}.sectionhead{display:flex;justify-content:space-between;align-items:center;gap:15px}.sectionhead p{margin:5px 0 14px}.stack{display:grid;gap:6px}.compactrow{display:flex;justify-content:space-between;align-items:center;gap:14px;border-bottom:1px solid #304257;padding:11px 3px}.compactrow small{display:block;color:#91a8bf;font-size:12px;margin-top:3px;overflow-wrap:anywhere}.badge{font-size:12px;color:#8ed5d0;max-width:48%;text-align:right}.toolbar{display:flex;justify-content:flex-end;margin-top:18px}.logrow{padding:9px 12px;border-left:3px solid #53677b;background:#101d2e;border-radius:4px;font-size:12px;overflow-wrap:anywhere}.logrow.bad{border-color:#ef8888}.logrow.good{border-color:#55c6a7}@media(max-width:650px){.compactrow{align-items:flex-start;flex-direction:column}.badge{max-width:100%;text-align:left}}.panel{border:1px solid #304257;background:#152236;border-radius:10px;padding:22px;margin-bottom:16px}h2{font-size:19px;margin:0 0 10px}p{line-height:1.5}.muted{color:#a5b5c9}.note{color:#f1c988}.fields{display:grid;grid-template-columns:1fr 1fr;gap:10px 16px}label{display:block;margin:12px 0;font-size:13px;color:#bac9d8}input,select{display:block;width:100%;padding:10px;margin-top:5px;border:1px solid #40536a;border-radius:6px;background:#0d1420;color:#edf3f9;font:inherit}input[type=checkbox]{width:auto;display:inline;margin-right:7px}label.inline{font-size:15px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.entry{padding:14px 0;border-top:1px solid #314257}.entry:first-child{border-top:0}.entry h3{margin:0;font-size:16px}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}#notice{margin:0 0 16px;color:#66dec9;white-space:pre-wrap}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0d1420;padding:12px;border-radius:6px;max-height:380px;overflow:auto}#wizard{border-color:#087c76}@media(max-width:640px){.fields,.grid{grid-template-columns:1fr}.panel{padding:16px}}

/* Vaultune visual system */
:root{font-family:Inter,"Segoe UI",system-ui,sans-serif;color-scheme:dark;background:#0b1220;color:#eaf1f8}
body{background:#0b1220;color:#eaf1f8}header{display:flex;justify-content:space-between;align-items:center;background:#111d2e;border-bottom:1px solid #233247;padding:19px max(18px,calc((100% - 1160px)/2))}
.brand{display:flex;align-items:center;gap:14px}.brandmark{display:grid;place-items:center;width:40px;height:40px;border-radius:12px;background:#087e7c;color:#fff;font-weight:800;font-size:20px}.brand h1{font-size:22px;letter-spacing:-.6px}.brand p{font-size:12px;color:#8ea5bd}.versionlabel{font-size:10px;letter-spacing:2px;color:#6e8ba1;border:1px solid #304157;border-radius:20px;padding:6px 11px}
main{max-width:1160px;padding:24px 18px}.overview{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:20px}.statusitem{display:flex;align-items:center;gap:12px;background:#142136;border:1px solid #27394f;border-radius:11px;padding:14px 16px;min-width:0}.statusitem strong{display:block;font-size:13px;font-weight:650}.statusitem small{display:block;color:#91a8bf;font-size:11px;margin-top:4px;overflow-wrap:anywhere}.dot{display:block;flex:none;width:9px;height:9px;border-radius:50%;background:#7d8b9b}.dot.ok{background:#3bc59d;box-shadow:0 0 0 3px #3bc59d18}.dot.bad{background:#f28c83;box-shadow:0 0 0 3px #f28c8318}.dot.warn{background:#e7b85c}.workspace{display:grid;grid-template-columns:200px minmax(0,1fr);gap:20px;align-items:start}nav#tabs{display:flex;flex-direction:column;gap:4px;margin:0;position:sticky;top:16px;padding:7px;border-radius:12px;background:#111c2d;border:1px solid #26364a}nav#tabs button{width:100%;text-align:left;border:0;background:transparent;color:#9eb3c8;font-size:13px;font-weight:550;padding:12px 14px;border-radius:8px}nav#tabs button.active{background:#123e43;color:#6fe1d3}nav#tabs button:hover:not(:disabled){background:#22354a;color:#fff}.workspace section{grid-column:2;grid-row:1}.panel{border-radius:12px;background:#142136;border:1px solid #2a3a4e;padding:24px}.panel h2{font-size:19px;letter-spacing:-.4px}.panel h3{font-size:14px;margin-top:24px}.muted{font-size:13px;color:#9bb0c5}button{font-size:12px;padding:9px 13px;border-radius:8px}button.primary{background:#0c817c}input,select{border-radius:7px;background:#0e1929;border:1px solid #35495f}#notice:not(:empty){font-size:12px;background:#102a31;border-left:3px solid #16b6ac;padding:10px 14px;margin-bottom:16px;color:#b2e8e3;border-radius:5px}.userlist .entry{background:#101c2d;border:1px solid #2c3c50;border-radius:9px;padding:12px 14px!important}.userlist .entry>strong{font-size:13px}.userlist .entry .advanced{color:#94acc3}.actionbar{justify-content:flex-end;position:sticky;bottom:0;background:#142136;padding:14px 0 0;margin-top:16px;border-top:1px solid #304157}.logrow{background:#101b2c;border-left-width:2px;font-size:12px}.sectionhead{margin-bottom:12px}#jobstatus{margin-bottom:18px}
@media(max-width:850px){.overview{grid-template-columns:repeat(2,minmax(0,1fr))}.workspace{grid-template-columns:1fr;gap:12px}nav#tabs{position:static;display:flex;flex-direction:row;overflow-x:auto;white-space:nowrap}nav#tabs button{width:auto;flex:none}.workspace section{grid-column:1;grid-row:auto}}
@media(max-width:460px){.overview{grid-template-columns:1fr 1fr}.statusitem{padding:10px;gap:8px}.panel{padding:15px}header{padding:16px}.versionlabel{display:none}}

.overview{display:none}.mainstate{display:flex;align-items:center;gap:13px;padding:17px 19px;margin-bottom:18px;background:#142136;border:1px solid #293d51;border-radius:11px}.mainstate .statecopy{flex:1;min-width:0}.mainstate strong{display:block;font-size:14px}.mainstate small{display:block;color:#91a8bf;font-size:12px;margin-top:4px;overflow-wrap:anywhere}.mainstate button{background:transparent;border:1px solid #344b60;color:#c4d6e5}.workspace{grid-template-columns:174px minmax(0,1fr);gap:16px}.panel{padding:22px}nav#tabs{padding:5px}nav#tabs button{padding:10px 12px}#notice:empty{display:none!important}.userlist .entry{grid-template-columns:minmax(90px,1fr) minmax(170px,2fr) auto;gap:8px 12px!important}.statusbar{margin-top:8px}@media(max-width:850px){.workspace{grid-template-columns:1fr}.mainstate{padding:13px}}
</style></head><body><header><div class="brand"><div class="brandmark">V</div><div><h1>Vaultune</h1><p>Musikverwaltung · Downtify und Jellyfin</p></div></div><span class="versionlabel">BRIDGE</span></header><main><div id="notice" role="status" aria-live="polite"></div><div id="mainstate" class="mainstate"><span id="mainlight" class="dot neutral"></span><div class="statecopy"><strong id="maintitle">Status wird geladen</strong><small id="mainsub">Verbindungen und letzte Synchronisierung werden geprüft.</small></div><button id="stateaction" type="button">Details</button></div><div id="jobstatus" class="panel" hidden><div class="sectionhead"><div><h2 id="jobtitle">Synchronisierung läuft</h2><p id="jobdetail" class="muted"></p></div><span class="badge">Bitte warten</span></div><div id="jobsteps" class="stack"></div></div>
<div id="wizard" class="panel" hidden><h2>Einmalige Einrichtung</h2><p class="muted">Verbinde Jellyfin und Downtify. Die Downtify-Nutzer werden aus den Unterordnern des Downloadverzeichnisses gelesen.</p><div class="fields"><label>Jellyfin-Adresse<input id="first-url" value="http://127.0.0.1:8096"></label><label>Jellyfin API-Key<input id="first-key" type="password" autocomplete="off"></label><label>Downtify-Adresse<input id="first-dt-url" value="http://127.0.0.1:8000"></label><label>Downtify Admin-Benutzer<input id="first-dt-admin" autocomplete="username"></label><label>Downtify Admin-Passwort<input id="first-dt-pass" type="password" autocomplete="new-password"></label><label>Jellyfin-Musik-Stammverzeichnis (Debian)<input id="first-root" placeholder="/mnt/media/vaultune/music"></label></div><button id="first-save" class="primary">Verbindungen prüfen</button></div>
<div class="workspace"><nav id="tabs" aria-label="Bereiche"><button data-tab="users" class="active">Nutzerverwaltung</button><button data-tab="playlists">Playlists</button><button data-tab="queue">Übertragungen</button><button data-tab="settings">Einstellungen</button><button data-tab="activity">Aktivität</button></nav>
<section id="users" class="active"><div class="panel"><div class="sectionhead"><div><h2>Nutzer</h2><p class="muted">Downtify-Ordner einem Jellyfin-Konto zuordnen. Nur aktivierte Zuordnungen werden verarbeitet.</p></div><span id="usercount" class="badge"></span></div><div id="userrows" class="userlist"></div><div class="row actionbar"><button id="reloadusers">Ordner aktualisieren</button><button id="saveusers" class="primary">Änderungen speichern</button></div></div></section>
<section id="playlists"><div class="panel"><h2>Playlists</h2><div class="row"><button id="refreshpls">Aktualisieren</button></div><h3>Downtify</h3><div id="playlistrows" class="muted" style="margin-top:14px"></div><h3>Jellyfin</h3><div id="jfplaylistrows"></div></div></section>
<section id="queue"><div class="panel"><div class="sectionhead"><div><h2>Geplante Übertragungen</h2><p class="muted">Vorschau der aktiven Nutzer und Playlists. Die Vollständigkeit wird erst beim Lauf verbindlich geprüft.</p></div><button id="refreshpreview">Aktualisieren</button></div><div id="preview" class="stack"><p class="muted">Lade Vorschau …</p></div><div class="toolbar"><button id="runall" class="primary">Synchronisierung starten</button></div></div></section><section id="settings"><div class="panel"><h2>Einstellungen</h2><div class="fields"><label>Jellyfin URL<input id="jellyfin_url"></label><label>Jellyfin API-Key<input id="jellyfin_api_key" type="password" autocomplete="off"></label><label>Downtify URL<input id="downtify_url"></label><label>Downtify Admin-Benutzer<input id="downtify_admin"></label><label>Downtify Admin-Passwort<input id="downtify_password" type="password"></label><label>Downtify Downloads auf Debian<input id="downloads_dir"></label><label>Musikbibliothek auf Debian<input id="library_dir"></label><label>Musikbibliothek im Jellyfin-Container<input id="jellyfin_container_prefix"></label></div><label>Synchronisierungsintervall in Minuten (0 = nur manuell)<input id="interval_minutes" type="number" min="0" max="1440"></label><div class="row"><button id="savesettings" class="primary">Speichern</button><button id="testconnection">Jellyfin prüfen</button></div><p class="note">Downtify bleibt für Downloads und Metadaten zuständig. Ein Verschieben entfernt die Originaldatei aus Downtifys Ordner.</p></div></section>
<section id="activity"><div class="panel"><div class="sectionhead"><div><h2>Aktivität</h2><p class="muted">Zusammenfassung der letzten Durchgänge. Details im technischen Protokoll.</p></div><button id="refreshlog">Aktualisieren</button></div><div id="activitysummary" class="statusbar"></div><div id="activityrows" class="stack"></div><details class="advanced"><summary>Technisches Protokoll</summary><pre id="log"></pre></details><h3>Offene Downloads und Konflikte</h3><div id="issues" class="stack muted">Noch nicht geladen.</div></div></section></div></main><script>
const csrf='__CSRF__', $=id=>document.getElementById(id);let mappings=[],dtUsers=[],jfUsers=[],jfPlaylists=[];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function notice(s){$('notice').textContent=s}
async function api(path,body){const r=await fetch('/api/'+path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Vaultune-CSRF':csrf},body:body===undefined?undefined:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(d.error||'HTTP '+r.status);return d}
async function act(path,body){try{const d=await api(path,body);notice(d.message||'Gespeichert');return true}catch(e){notice('Fehler: '+e.message);return false}}
function tab(name){document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));document.querySelectorAll('section').forEach(s=>s.classList.toggle('active',s.id===name));if(name==='users')loadUsers();if(name==='playlists')loadPlaylists();if(name==='activity'){loadLog();loadIssues()};if(name==='settings')loadSettings();if(name==='queue')loadPreview()}
document.querySelectorAll('nav button').forEach(b=>b.addEventListener('click',()=>tab(b.dataset.tab)));
async function loadSettings(){try{const c=await api('config');$('first-root').value=c.library_dir||'/mnt/media/vaultune/music';for(const key of ['jellyfin_url','jellyfin_api_key','downtify_url','downtify_admin','downtify_password','downloads_dir','library_dir','jellyfin_container_prefix'])$(key).value=c[key]||'';$('interval_minutes').value=Math.round((c.interval_seconds||0)/60);$('wizard').hidden=!!(c.jellyfin_api_key&&c.downtify_admin&&c.downtify_password);$('tabs').hidden=!$('wizard').hidden?true:false;document.querySelectorAll('main section').forEach(x=>x.hidden=!$('wizard').hidden)}catch(e){notice(e.message)}}
async function saveSettings(){const d={};for(const key of ['jellyfin_url','jellyfin_api_key','downtify_url','downtify_admin','downtify_password','downloads_dir','library_dir','jellyfin_container_prefix'])d[key]=$(key).value.trim();d.interval_seconds=Math.max(0,Math.min(86400,Number($('interval_minutes').value)*60||0));d.auto_sync=d.interval_seconds>0;if(await act('config',d))await loadSettings()}
async function firstSave(){const d={jellyfin_url:$('first-url').value.trim(),jellyfin_api_key:$('first-key').value.trim(),downtify_url:$('first-dt-url').value.trim(),downtify_admin:$('first-dt-admin').value.trim(),downtify_password:$('first-dt-pass').value,library_dir:$('first-root').value.trim()};try{await api('setup-test',d);await api('config',d);$('wizard').hidden=true;$('tabs').hidden=false;document.querySelectorAll('main section').forEach(x=>x.hidden=false);notice('Beide APIs verbunden. Jetzt Nutzer zuordnen.');tab('users')}catch(e){notice('Einrichtung: '+e.message)}}
async function testConnection(){try{const [j,d]=await Promise.all([api('users'),api('dt-users')]);notice('Verbunden: Jellyfin '+j.users.length+' Nutzer, Downtify '+d.users.length+' Nutzer.')}catch(e){notice('API-Verbindung fehlgeschlagen: '+e.message)}}
function renderUsers(){$('usercount').textContent=dtUsers.length+' Ordner';let rows='';for(const name of dtUsers){let a=mappings.find(x=>x.downtify_user===name)||{downtify_user:name,jellyfin_user:'',enabled:false,custom_target:''};rows+=`<div class="entry"><strong>${esc(name)}</strong><div class="fields"><label>Jellyfin-Nutzer<select data-user="${esc(name)}" data-field="jellyfin_user"><option value="">Nicht zugeordnet</option>${jfUsers.map(j=>`<option value="${esc(j)}" ${a.jellyfin_user===j?'selected':''}>${esc(j)}</option>`).join('')}</select></label><details class="advanced"><summary>Eigener Zielordner</summary><label>Abweichender Zielpfad<input data-user="${esc(name)}" data-field="custom_target" value="${esc(a.custom_target||'')}" placeholder="Standard: Stammverzeichnis / Nutzer"></label></details></div><label class="inline"><input type="checkbox" data-user="${esc(name)}" data-field="enabled" ${a.enabled?'checked':''}>Aktiv</label><details class="advanced danger"><summary>Ordnerverwaltung</summary><button type="button" data-folder="${esc(name)}">Nutzerordner endgültig löschen</button></details></div>`} $('userrows').innerHTML=rows||'<p class="muted">Noch keine Downtify-Nutzer verfügbar.</p>';$('userrows').querySelectorAll('[data-field]').forEach(el=>el.addEventListener('change',()=>{let a=mappings.find(x=>x.downtify_user===el.dataset.user);if(!a){a={downtify_user:el.dataset.user,jellyfin_user:'',enabled:false};mappings.push(a)}a[el.dataset.field]=el.type==='checkbox'?el.checked:el.value}));$('userrows').querySelectorAll('[data-folder]').forEach(b=>b.addEventListener('click',async()=>{const name=b.dataset.folder;if(prompt('Zum Löschen des Nutzerordners ORDNER LOESCHEN eingeben:')!=='ORDNER LOESCHEN')return;await act('folder-delete',{downtify_user:name,confirm:'ORDNER LOESCHEN'})}))}
async function loadUsers(){try{mappings=(await api('config')).accounts||[];const [dt,jf]=await Promise.all([api('dt-users'),api('users')]);dtUsers=dt.users;jfUsers=jf.users;renderUsers()}catch(e){$('userrows').textContent='API-Nutzer konnten nicht geladen werden: '+e.message}}
async function saveUsers(){mappings=mappings.filter(a=>dtUsers.includes(a.downtify_user));await act('config',{accounts:mappings})}
async function loadPlaylists(){try{const [dt,jf]=await Promise.all([api('playlists'),api('jf-playlists')]);jfPlaylists=jf.playlists;$('playlistrows').innerHTML=dt.playlists.length?dt.playlists.map(p=>`<div class="entry"><strong>${esc(p.name)}</strong> <span class="muted">${esc(p.owner)} · ${Number(p.count||0)} Titel</span></div>`).join(''):'Keine Downtify-Playlists';$('jfplaylistrows').innerHTML=jfPlaylists.length?jfPlaylists.map(p=>`<div class="entry row"><div style="flex:1"><strong>${esc(p.name)}</strong><div class="muted">${esc(p.user)}</div></div><button data-id="${esc(p.id)}" data-op="rename">Umbenennen</button><button data-id="${esc(p.id)}" data-op="privacy">Öffentlich/Privat</button><button data-id="${esc(p.id)}" data-op="merge">Zusammenführen</button></div>`).join(''):'Keine Jellyfin-Playlists';$('jfplaylistrows').querySelectorAll('button').forEach(b=>b.addEventListener('click',async()=>{const id=b.dataset.id,op=b.dataset.op;let data={id,operation:op};if(op==='rename'){data.name=prompt('Neuer Playlistname:');if(!data.name)return}if(op==='privacy'){data.public=confirm('OK = Öffentlich, Abbrechen = Privat');if(!confirm('Sichtbarkeit wirklich ändern?'))return}if(op==='merge'){const other=prompt('Quell-Playlist-ID: '+jfPlaylists.filter(x=>x.id!==id).map(x=>x.name+'='+x.id).join(', '));if(!other)return;data.source=other;if(!confirm('Titel in Zielplaylist übernehmen? Quelle bleibt bestehen.'))return}if(await act('playlist-manage',data))loadPlaylists()}))}catch(e){$('playlistrows').textContent='Playlists nicht verfügbar: '+e.message}}
async function loadPreview(){try{const d=await api('queue-preview');$('preview').innerHTML=d.items.length?d.items.map(x=>`<div class="compactrow"><div><strong>${esc(x.user)} · ${esc(x.name||'Keine Playlist')}</strong><small>${esc(x.count)} Dateien · ${esc(x.target)}</small></div><span class="badge">${esc(x.status)}</span></div>`).join(''):'<p class="muted">Keine geplanten Übertragungen. Aktive Nutzer zuordnen oder Downtify-Playlists prüfen.</p>'}catch(e){$('preview').textContent='Vorschau nicht verfügbar: '+e.message}}
async function loadIssues(){try{const d=await api('queue-issues');$('issues').innerHTML=d.issues.length?d.issues.map(x=>`<div class="compactrow"><strong>${esc(x.status)}</strong><span>${esc(x.title)}</span></div>`).join(''):'<p class="muted">Keine offenen oder fehlerhaften Queue-Einträge.</p>'}catch(e){$('issues').textContent='Queue nicht lesbar: '+e.message}}
async function loadLog(){try{const lines=(await api('logs')).lines;$('log').textContent=lines.join('\n')||'Noch keine Vorgänge.';const important=lines.filter(x=>/WARTET|ERROR|fehlgeschlagen|FERTIG|VERSCHOBEN|BEREIT|TEILWEISE|PRUEFUNG/.test(x));$('activitysummary').textContent=important.length+' relevante Ereignisse · '+lines.filter(x=>/WARTET|ERROR|fehlgeschlagen/.test(x)).length+' Hinweise/Fehler';$('activityrows').innerHTML=important.slice(-12).reverse().map(x=>`<div class="logrow ${/WARTET|ERROR|fehlgeschlagen/.test(x)?'bad':'good'}">${esc(x)}</div>`).join('')||'<p class="muted">Noch keine Übertragungen oder Konflikte.</p>'}catch(e){notice(e.message)}}
$('refreshpreview').addEventListener('click',loadPreview);$('reloadusers').addEventListener('click',loadUsers);$('saveusers').addEventListener('click',saveUsers);$('savesettings').addEventListener('click',saveSettings);$('testconnection').addEventListener('click',testConnection);$('first-save').addEventListener('click',firstSave);$('refreshpls').addEventListener('click',loadPlaylists);$('runall').addEventListener('click',()=>{if(confirm('Synchronisierung starten?')){act('run',{}).then(pollJob)}});$('refreshlog').addEventListener('click',loadLog);
let serviceOk=false;
async function checkServices(){try{const d=await api('config');const mapped=(d.accounts||[]).filter(a=>a.enabled&&a.jellyfin_user).length;if(!d.jellyfin_api_key||!d.downtify_admin||!d.downtify_password){serviceOk=false;return}const result=await Promise.allSettled([api('users'),api('playlists')]);serviceOk=result.every(x=>x.status==='fulfilled')&&mapped>0}catch(e){serviceOk=false}}
function stateView(d){const dot=$('mainlight'),title=$('maintitle'),sub=$('mainsub');let status='neutral';if(d.running){status='warn';title.textContent='Synchronisierung läuft';sub.textContent=(d.phase||'Verarbeitung')+(d.detail?' · '+d.detail:'')}else if(d.last_warning){status='bad';title.textContent='Übertragung wartet auf Klärung';sub.textContent=d.last_warning.replace(/^.*?(WARTET|ERROR) /,'').slice(0,240)}else if(!serviceOk){status='warn';title.textContent='Einrichtung prüfen';sub.textContent='Verbindung oder Nutzerzuordnung ist noch nicht vollständig.'}else{status='ok';title.textContent='Bereit';sub.textContent=d.auto_sync?'Automatische Prüfung ist aktiviert.':'Keine Übertragung aktiv. Manuelle Prüfung möglich.'}dot.className='dot '+status}
let jobBusy=false;
async function pollJob(){try{const d=await api('status');const busy=!!d.running;jobBusy=busy;stateView(d);$('jobstatus').hidden=!busy;$('jobtitle').textContent=busy?'Synchronisierung läuft':d.phase||'Bereit';$('jobdetail').textContent=d.phase+' · '+(d.detail||'');$('jobsteps').innerHTML=(d.steps||[]).map(x=>`<div class="compactrow"><span>${esc(x.time)} · ${esc(x.phase)}</span><small>${esc(x.detail)}</small></div>`).join('');document.querySelectorAll('button,input,select').forEach(el=>{if(el.closest('#jobstatus'))return;el.disabled=busy});if(busy){$('notice').textContent=''}else if(lastBusy){$('notice').textContent='';if(document.querySelector('#queue.active'))loadPreview();if(document.querySelector('#activity.active')){loadLog();loadIssues()}}lastBusy=busy}catch(e){$('maintitle').textContent='Status nicht erreichbar';$('mainsub').textContent=e.message}}
let lastBusy=false;loadSettings();loadUsers();pollJob();checkServices();setInterval(pollJob,1500);setInterval(checkServices,30000);$('stateaction').addEventListener('click',()=>tab('activity'));
</script></body></html>
'''

STATE = {'running': False, 'last': '', 'thread': None, 'phase': 'Bereit', 'detail': '', 'steps': [], 'origin': '', 'warning': ''}
STATE_LOCK = threading.Lock()

def progress(phase, detail=''):
    with STATE_LOCK:
        STATE['phase'] = phase
        STATE['detail'] = str(detail)[:300]
        STATE['steps'].append({'phase': phase, 'detail': STATE['detail'], 'time': time.strftime('%H:%M:%S')})
        STATE['steps'] = STATE['steps'][-60:]
    LOG.info('SCHRITT %s: %s', phase, detail)


CSRF = secrets.token_urlsafe(32)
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


def worker(dry):
    try:
        progress('Start', 'Konfiguration prüfen')
        cfg = config()
        conn = initdb()
        try:
            cycle(cfg, conn, dry)
        finally:
            conn.close()
    except Exception as e:
        STATE['warning'] = str(e)
        LOG.exception('Lauf fehlgeschlagen: %s', e)
        progress('Fehler', str(e))
    finally:
        progress('Durchgang beendet', 'Prüfung abgeschlossen; nicht übertragene Playlists unter Aktivität prüfen')
        with STATE_LOCK:
            STATE['running'] = False
            STATE['last'] = time.strftime('%Y-%m-%d %H:%M:%S')


def start_worker(dry):
    with STATE_LOCK:
        if STATE['running']:
            return False
        STATE.update(phase='Startet', detail='', steps=[], origin='Manuell / Automatisch', warning='')
        STATE['running'] = True
        STATE['thread'] = threading.Thread(target=worker, args=(dry,), daemon=True)
        STATE['thread'].start()
    return True


def start_playlist_worker(username, name):
    with STATE_LOCK:
        if STATE['running']:
            return False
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
            selected = [p for p in pls if p.get('owner') == username and p.get('name') == name and not p.get('liked')]
            if len(selected) != 1:
                raise RuntimeError('Playlist nicht eindeutig')
            shared = {}
            for pl in pls:
                for f in set(pl.get('files') or []):
                    shared[f] = shared.get(f, 0) + 1
            conn = initdb()
            try:
                process(cfg, conn, a, token, selected[0], shared)
                progress('Playlist verarbeitet', f'{username} / {name}')
            finally:
                conn.close()
        except Exception as e:
            LOG.exception('Playlist fehlgeschlagen: %s', e)
            progress('Fehler', str(e))
        finally:
            progress('Durchgang beendet', 'Einzelplaylist beendet; Fehler gegebenenfalls unter Aktivität prüfen')
            with STATE_LOCK:
                STATE['running'] = False
    threading.Thread(target=task, daemon=True).start()
    return True


def scheduler():
    while True:
        cfg = read_config()
        if cfg.get('auto_sync') and cfg.get('interval_seconds', 0) > 0:
            start_worker(False)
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
        if not AUTH.exists():
            return False
        try:
            header = self.headers.get('Authorization', '')
            if not header.startswith('Basic '):
                return False
            raw = base64.b64decode(header[6:], validate=True).decode('utf-8')
            username, password = raw.split(':', 1)
            if username != 'admin':
                return False
            record = json.loads(AUTH.read_text())
            expected = bytes.fromhex(record['hash'])
            candidate = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(record['salt']), 300000)
            return hmac.compare_digest(candidate, expected)
        except Exception:
            return False

    def require_auth(self):
        if self.authorized():
            return True
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="Vaultune Bridge"')
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        return False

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
                self.send(200, {'running': STATE['running'], 'auto_sync': cfg.get('auto_sync'), 'configured': bool(cfg.get('accounts') and cfg.get('jellyfin_api_key')), 'history': history, 'phase': STATE['phase'], 'detail': STATE['detail'], 'steps': STATE['steps'], 'origin': STATE['origin'], 'last_warning': STATE['warning']})
            elif self.path == '/api/logs':
                self.send(200, {'lines': LOG_LINES[-200:]})
            else:
                self.send(404, {'error': 'Nicht gefunden'})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def do_POST(self):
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
            if STATE['running']:
                self.send(409, {'error': 'Synchronisierung aktiv. Bitte warten.'})
                return
            if self.path == '/api/setup-test':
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
            elif self.path in ('/api/check', '/api/run'):
                cfg = config()
                if not any(a.get('enabled') and a.get('jellyfin_user') for a in cfg['accounts']):
                    raise ValueError('Kein aktiver zugeordneter Nutzer. Bitte zuerst Nutzer zuordnen.')
                if not start_worker(self.path == '/api/check'):
                    self.send(409, {'error': 'Lauf bereits aktiv'})
                else:
                    self.send(200, {'message': 'Pruefung gestartet' if self.path == '/api/check' else 'Synchronisierung gestartet'})
            elif self.path == '/api/folder-delete':
                cfg = config()
                username = data.get('downtify_user')
                mapped = [a for a in cfg['accounts'] if a.get('downtify_user') == username]
                if len(mapped) != 1 or data.get('confirm') != 'ORDNER LOESCHEN':
                    raise ValueError('Explizite Bestaetigung fehlt')
                a = mapped[0]
                root = Path(cfg['library_dir']).resolve()
                target = Path(a.get('custom_target') or root / safe(a['jellyfin_user'])).resolve()
                if not target.is_relative_to(root) or target == root or not target.is_dir():
                    raise ValueError('Ordner ausserhalb Stammverzeichnis oder nicht vorhanden')
                import shutil
                shutil.rmtree(target)
                self.send(200, {'message':'Nutzerordner entfernt'})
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
    threading.Thread(target=scheduler, daemon=True).start()
    port = int(read_config().get('web_port', 8099))
    LOG.info('GUI erreichbar unter http://127.0.0.1:%d', port)
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()


if __name__ == '__main__':
    main()
__VAULTUNE_PYTHON_SOURCE_87a2e6__
EXPECTED=73ed35f75e4b4264582329e1170094f230bc08e1708ac4197861047931bf5cf7
ACTUAL=$(sha256sum "$TMP" | cut -d ' ' -f 1)
if [ "$ACTUAL" != "$EXPECTED" ]; then echo "Datei beschaedigt: SHA256 ungleich. Bestehender Dienst bleibt erhalten." >&2; rm -f "$TMP"; exit 1; fi
python3 -m py_compile "$TMP"
chmod 700 "$TMP"
mv -f "$TMP" "$TARGET/vaultune.py"
python3 - <<'PYCODE'
import pathlib,json,secrets,hashlib
base=pathlib.Path('/opt/jfms/vaultune')
auth=base/'admin-auth.json'
if not auth.exists():
    password=secrets.token_urlsafe(24)
    salt=secrets.token_bytes(16)
    digest=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,300000)
    auth.write_text(json.dumps({'salt':salt.hex(),'hash':digest.hex()}))
    auth.chmod(0o600)
    print('NEUER GUI-LOGIN: admin / '+password)
else:
    pass
PYCODE
python3 - <<'PYMOUNTS'
import runpy,pathlib
app=runpy.run_path('/opt/jfms/vaultune/vaultune.py')
found=app['apply_detected_mounts']()
cfg=app['read_config']()
source=cfg.get('downloads_dir','')
if not source or not pathlib.Path(source).is_dir():
    raise SystemExit('Abbruch: Downtify-Downloadordner nicht gefunden. Docker-Bind-Mount /downloads pruefen.')
print('  OK: Downtify-Downloads:',source)
if 'library_dir' not in found:
    print('  Hinweis: Jellyfin-Zielmount nicht erkannt; Zielpfad in GUI kontrollieren.')
else:
    print('  OK: Jellyfin-Ziel:',cfg['library_dir'])
PYMOUNTS
python3 "$TARGET/vaultune.py" --install-service > /dev/null
systemctl restart vaultune-bridge.service
systemctl is-active --quiet vaultune-bridge.service
systemctl show -p ExecStart vaultune-bridge.service | grep -Fq '/opt/jfms/vaultune/vaultune.py'
printf '\nFertig. Web-GUI: http://127.0.0.1:8099\n'
