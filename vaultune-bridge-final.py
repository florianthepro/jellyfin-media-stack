#!/usr/bin/env python3
"""Vaultune Bridge: conservative Downtify-to-Jellyfin playlist mover, Python stdlib only.
sudo python3 /opt/vaultune-bridge/vaultune-bridge-final.py --install-service
ssh -L 8099:127.0.0.1:8099 tcsoc@matrix"""
import argparse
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
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path('/opt/vaultune-bridge')
CONFIG = BASE / 'config.json'
DB = BASE / 'state.sqlite'
AUDIO = {'.mp3', '.flac', '.m4a', '.ogg', '.opus', '.wav', '.aac'}
DEFAULTS = {
    'downtify_url': 'http://127.0.0.1:8000',
    'jellyfin_url': 'http://127.0.0.1:8096',
    'jellyfin_api_key': '',
    'downloads_dir': '/opt/jfms/data/downtify/downloads',
    'library_dir': '/mnt/media/vaultune/music',
    'jellyfin_container_prefix': '/media/vaultune/music',
    'accounts': [],
    'interval_seconds': 300,
    'scan_wait_seconds': 600,
    'settle_seconds': 60,
    'web_port': 8099,
    'auto_sync': False,
}
LOG = logging.getLogger('vaultune')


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
        raise RuntimeError(f'{path}: HTTP {e.code}') from e


def config():
    if not CONFIG.exists():
        BASE.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(DEFAULTS, indent=2, ensure_ascii=False) + '\n')
        CONFIG.chmod(0o600)
        raise RuntimeError(f'Konfiguration angelegt: {CONFIG}. Bitte zuerst ausfuellen.')
    cfg = dict(DEFAULTS)
    cfg.update(json.loads(CONFIG.read_text()))
    if not cfg['jellyfin_api_key'] or not cfg['accounts']:
        raise RuntimeError('jellyfin_api_key und accounts in config.json konfigurieren')
    for k in ('downloads_dir', 'library_dir'):
        if not Path(cfg[k]).is_dir():
            raise RuntimeError(f'Verzeichnis fehlt: {cfg[k]}')
    if Path(cfg['downloads_dir']).resolve() == Path(cfg['library_dir']).resolve():
        raise RuntimeError('Quelle und Ziel muessen verschieden sein')
    return cfg


def safe(s):
    s = str(s).strip()
    if not s or s in ('.', '..') or '/' in s or '\\' in s or '\x00' in s:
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


def login(cfg, account):
    d = request(cfg['downtify_url'], '/api/auth/token', method='POST', data={
        'username': account['downtify_user'], 'password': account['password'],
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


def check_ready(cfg, token, pl):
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
    root = Path(cfg['downloads_dir']).resolve()
    sources = []
    for f in files:
        rel = relative(f)
        if rel.suffix.lower() not in AUDIO:
            raise RuntimeError('Playlist enthaelt Nicht-Audio-Datei')
        p = root / rel
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root):
            raise RuntimeError(f'Datei fehlt oder unsicher: {rel}')
        st = p.stat()
        if st.st_size == 0 or time.time() - max(st.st_mtime, st.st_ctime) < cfg['settle_seconds']:
            raise RuntimeError(f'Datei noch nicht stabil: {rel}')
        sources.append((str(rel), p, st.st_size, st.st_mtime_ns, sha256(p)))
    return sources


def process(cfg, conn, account, token, pl, shared):
    dt_user = safe(account['downtify_user'])
    jf_name = safe(account.get('jellyfin_user') or dt_user)
    name = safe(pl['name'])
    files = pl.get('files') or []
    if any(shared.get(f, 0) > 1 for f in files):
        raise RuntimeError('Datei wird von mehreren Playlists genutzt: Verschieben unsicher')
    saved = conn.execute('SELECT payload FROM manifests WHERE account=? AND playlist=?', (dt_user, name)).fetchone()
    if saved:
        sources = [(rel, Path(src), size, mtime, digest) for rel, src, size, mtime, digest in json.loads(saved[0])]
    else:
        sources = check_ready(cfg, token, pl)
        conn.execute('INSERT INTO manifests VALUES (?, ?, ?)', (dt_user, name, json.dumps([(rel, str(src), size, mtime, digest) for rel, src, size, mtime, digest in sources])))
        conn.commit()
    uid = jellyfin_user(cfg, jf_name)
    existing_playlist = find_playlist(cfg, uid, name)
    known_playlist = conn.execute('SELECT jellyfin_id FROM playlist_state WHERE account=? AND playlist=?', (dt_user, name)).fetchone()
    if existing_playlist and (not known_playlist or known_playlist[0] != existing_playlist):
        raise RuntimeError('Gleichnamige fremde Playlist vorhanden; kein automatisches Aendern')
    root = Path(cfg['library_dir']).resolve()
    destdir = root / jf_name / name
    destdir.mkdir(parents=True, exist_ok=True)
    if not destdir.resolve().is_relative_to(root):
        raise RuntimeError('Unsicherer Zielpfad')
    for rel, src, size, mtime, digest in sources:
        prior = conn.execute('SELECT destination FROM moved WHERE account=? AND playlist=? AND source=?', (dt_user, name, rel)).fetchone()
        target_parent = (destdir / relative(rel)).parent
        target_parent.mkdir(parents=True, exist_ok=True)
        if not prior and src.is_file() and src.stat().st_dev != target_parent.stat().st_dev:
            raise RuntimeError('Verschieben ueber Dateisystemgrenze nicht moeglich')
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
            raise RuntimeError(f'Zieldatei existiert bereits, keine Ueberschreibung: {dest}')
        if src.stat().st_size != size or src.stat().st_mtime_ns != mtime or sha256(src) != digest:
            raise RuntimeError(f'Quelle hat sich geaendert: {rel}')
        if src.stat().st_dev != dest.parent.stat().st_dev:
            raise RuntimeError('Quelle und Ziel liegen auf verschiedenen Dateisystemen: kein echtes rename moeglich')
        os.rename(src, dest)
        conn.execute('INSERT INTO moved VALUES (?, ?, ?, ?, ?)', (dt_user, name, rel, str(dest), digest))
        conn.commit()
        moved.append(dest)
        LOG.info('VERSCHOBEN %s -> %s', src, dest)
    jf(cfg, '/Library/Refresh', method='POST')
    expected = {str(Path(cfg['jellyfin_container_prefix']) / p.relative_to(root)): p for p in moved}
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
    LOG.info('FERTIG %s/%s: %d Titel, privat in Jellyfin', jf_name, name, len(ids))


def cycle(cfg, conn, dry=False):
    for account in cfg['accounts']:
        try:
            token = login(cfg, account)
            pls = request(cfg['downtify_url'], '/playlists', token)
            if not isinstance(pls, list):
                raise RuntimeError('Ungueltige Playlist-Antwort')
            own = [p for p in pls if p.get('mine') is True and not p.get('liked')]
            shared = {}
            for p in pls:
                for f in set(p.get('files') or []):
                    shared[f] = shared.get(f, 0) + 1
            known = {p.get('name') for p in own}
            for (saved_name,) in conn.execute('SELECT playlist FROM manifests WHERE account=?', (account['downtify_user'],)):
                if saved_name not in known:
                    own.append({'name': saved_name, 'files': [], 'count': 0})
            for pl in own:
                name = pl.get('name', '?')
                try:
                    if dry:
                        sources = check_ready(cfg, token, pl)
                        LOG.info('BEREIT %s/%s (%d Dateien)', account['downtify_user'], name, len(sources))
                    else:
                        process(cfg, conn, account, token, pl, shared)
                except Exception as e:
                    LOG.warning('WARTET %s/%s: %s', account['downtify_user'], name, e)
        except Exception as e:
            LOG.error('Konto %s: %s', account.get('downtify_user', '?'), e)


PAGE = '''<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Vaultune Bridge</title><style>
:root{color-scheme:dark;font:15px system-ui;background:#0b1220;color:#e6edf7}*{box-sizing:border-box}body{margin:0}header{background:#142136;border-bottom:1px solid #33445a;padding:22px max(20px,calc((100% - 980px)/2))}h1{margin:0;font-size:24px}header p{color:#9fb0c5;margin:6px 0 0}main{max-width:980px;margin:auto;padding:24px 18px}nav{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:20px}button{background:#24364d;color:white;border:1px solid #40536a;border-radius:7px;padding:10px 14px;cursor:pointer;font:inherit}button:focus,input:focus,textarea:focus{outline:2px solid #3dd9c3}button.active,.primary{background:#0b807a;border-color:#0b807a}button.danger{background:#903e37;border-color:#903e37}.card{background:#142136;border:1px solid #304157;border-radius:10px;padding:20px;margin:0 0 18px}section{display:none}section.active{display:block}h2{margin:0 0 14px;font-size:18px}label{display:block;margin:12px 0;color:#d4e2f0}input,textarea{display:block;margin-top:5px;background:#0b1220;color:#f2f6fa;border:1px solid #40536a;border-radius:6px;padding:10px;width:100%;font:inherit}textarea{min-height:130px;font-family:monospace}input[type=checkbox]{width:auto;display:inline-block;margin-right:8px}small,.muted{color:#9fb0c5}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.badge{padding:5px 9px;border-radius:5px;background:#344258}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0b1220;padding:12px;border-radius:6px;max-height:440px;overflow:auto}table{border-collapse:collapse;width:100%}td,th{padding:9px;text-align:left;border-bottom:1px solid #33445a}#message{margin-bottom:14px;color:#72dfce;white-space:pre-wrap}.warning{color:#f2ca87}</style></head><body>
<header><h1>Vaultune Bridge</h1><p>Downtify → Jellyfin · kontrolliertes Verschieben · private Playlists</p></header><main><nav><button class="active" data-tab="overview">Übersicht</button><button data-tab="settings">Einstellungen</button><button data-tab="logs">Protokoll</button></nav><div id="message" role="status" aria-live="polite"></div>
<section class="active" id="overview"><div class="card"><h2>Status</h2><div id="status">Lade …</div><p class="warning">Achtung: Verschieben entfernt die Originaldateien aus Downtify. Das kann Downtifys eigene Playlists beeinträchtigen. Es wird nur bei eindeutiger API-Diagnose verschoben.</p><div class="row"><button id="test" class="primary">Nur prüfen (ohne Verschieben)</button><button id="run" class="danger">Synchronisierung jetzt starten</button><button id="install">Autostart-Dienst installieren</button></div></div><div class="card"><h2>Verlauf</h2><div id="history"></div></div></section>
<section id="settings"><div class="card"><h2>Verbindungen und Pfade</h2><label>Downtify URL<input id="downtify_url"></label><label>Jellyfin URL<input id="jellyfin_url"></label><label>Jellyfin API-Key<input type="password" id="jellyfin_api_key" autocomplete="off"></label><label>Downtify-Downloads (Host)<input id="downloads_dir"></label><label>Jellyfin Musikordner (Host)<input id="library_dir"></label><label>Jellyfin-Pfad im Container<input id="jellyfin_container_prefix"></label><label>Konten (JSON-Liste mit downtify_user, jellyfin_user, password)<textarea id="accounts" spellcheck="false"></textarea></label><label><input type="checkbox" id="auto_sync">Automatische Synchronisierung aktivieren</label><label>Intervall (Sekunden)<input type="number" min="60" max="86400" id="interval_seconds"></label><label>Ruhezeit für Dateien (Sekunden)<input type="number" min="30" max="3600" id="settle_seconds"></label><button id="save" class="primary">Einstellungen speichern</button><p class="muted">Keine pip-Installation nötig. Für automatischen Betrieb muss der systemd-Dienst einmal installiert werden. Die GUI ist nur lokal auf 127.0.0.1 erreichbar.</p></div></section>
<section id="logs"><div class="card"><h2>Letzte Meldungen</h2><button id="refresh">Aktualisieren</button><pre id="log"></pre></div></section></main><script>
const csrf='__CSRF__';const fields=['downtify_url','jellyfin_url','jellyfin_api_key','downloads_dir','library_dir','jellyfin_container_prefix','interval_seconds','settle_seconds'];const $=id=>document.getElementById(id);
async function api(path,data){const r=await fetch('/api/'+path,{method:data?'POST':'GET',headers:{'Content-Type':'application/json','X-Vaultune-CSRF':csrf},body:data?JSON.stringify(data):undefined});const d=await r.json();if(!r.ok)throw Error(d.error||'HTTP '+r.status);return d}
function message(s){$('message').textContent=s}async function action(path,data={}){try{message((await api(path,data)).message||'OK');await status()}catch(e){message('Fehler: '+e.message)}}
async function status(){try{const d=await api('status');$('status').textContent='Automatik: '+(d.auto_sync?'aktiv':'aus')+' · Lauf: '+(d.running?'aktiv':'inaktiv')+' · Konfiguration: '+(d.configured?'vollständig':'unvollständig');$('history').textContent=d.history.map(x=>x.account+' / '+x.playlist+' → '+x.jellyfin_id).join('\n')||'Noch keine erfolgreich erstellten Playlists.'}catch(e){message(e.message)}}
async function load(){try{const d=await api('config');for(const f of fields)$(f).value=d[f]??'';$('auto_sync').checked=!!d.auto_sync;$('accounts').value=JSON.stringify(d.accounts||[],null,2)}catch(e){message(e.message)}}
async function save(){try{const d={};for(const f of fields)d[f]=$(f).value;d.interval_seconds=Number(d.interval_seconds);d.settle_seconds=Number(d.settle_seconds);d.auto_sync=$('auto_sync').checked;d.accounts=JSON.parse($('accounts').value);message((await api('config',d)).message)}catch(e){message('Fehler: '+e.message)}}
async function logs(){try{$('log').textContent=(await api('logs')).lines.join('\n')}catch(e){message(e.message)}}
document.querySelectorAll('nav button').forEach(b=>b.addEventListener('click',()=>{document.querySelectorAll('nav button').forEach(x=>x.classList.remove('active'));document.querySelectorAll('section').forEach(x=>x.classList.remove('active'));b.classList.add('active');$(b.dataset.tab).classList.add('active');if(b.dataset.tab==='settings')load();if(b.dataset.tab==='logs')logs()}));
$('save').addEventListener('click',save);$('test').addEventListener('click',()=>action('check'));$('run').addEventListener('click',()=>{if(confirm('Wirklich vollständige Dateien aus Downtify VERSCHIEBEN?'))action('run')});$('install').addEventListener('click',()=>{if(confirm('systemd-Dienst auf diesem Debian-Host installieren und starten?'))action('install')});$('refresh').addEventListener('click',logs);status();setInterval(status,15000);
</script></body></html>'''

STATE = {'running': False, 'last': '', 'thread': None}
STATE_LOCK = threading.Lock()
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
    for key in ('interval_seconds', 'settle_seconds'):
        old[key] = int(old[key])
    if not 60 <= old['interval_seconds'] <= 86400 or not 30 <= old['settle_seconds'] <= 3600:
        raise ValueError('Ungueltiges Intervall')
    if not isinstance(old['accounts'], list) or any(not isinstance(a, dict) or not a.get('downtify_user') or not a.get('password') for a in old['accounts']):
        raise ValueError('Konten unvollstaendig')
    for a in old['accounts']:
        safe(a['downtify_user'])
        safe(a.get('jellyfin_user') or a['downtify_user'])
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
        cfg = config()
        conn = initdb()
        try:
            cycle(cfg, conn, dry)
        finally:
            conn.close()
    except Exception as e:
        LOG.exception('Lauf fehlgeschlagen: %s', e)
    finally:
        with STATE_LOCK:
            STATE['running'] = False
            STATE['last'] = time.strftime('%Y-%m-%d %H:%M:%S')


def start_worker(dry):
    with STATE_LOCK:
        if STATE['running']:
            return False
        STATE['running'] = True
        STATE['thread'] = threading.Thread(target=worker, args=(dry,), daemon=True)
        STATE['thread'].start()
    return True


def scheduler():
    while True:
        cfg = read_config()
        if cfg.get('auto_sync'):
            start_worker(False)
        time.sleep(max(60, min(86400, int(cfg.get('interval_seconds', 300)))))


def install_service():
    if os.geteuid() != 0:
        raise RuntimeError('Dienstinstallation braucht sudo/root')
    dest = BASE / 'vaultune-bridge.py'
    current = Path(__file__).resolve()
    if current != dest:
        import shutil
        shutil.copy2(current, dest)
        dest.chmod(0o755)
    unit = Path('/etc/systemd/system/vaultune-bridge.service')
    if unit.exists() and 'Vaultune Bridge' not in unit.read_text():
        raise RuntimeError('Bestehende systemd-Unit wird nicht ueberschrieben')
    unit.write_text('[Unit]\nDescription=Vaultune Bridge\nAfter=network-online.target docker.service\nWants=network-online.target\n[Service]\nType=simple\nExecStart=/usr/bin/python3 /opt/vaultune-bridge/vaultune-bridge.py\nWorkingDirectory=/opt/vaultune-bridge\nRestart=on-failure\nRestartSec=10\n[Install]\nWantedBy=multi-user.target\n')
    for cmd in (['systemctl', 'daemon-reload'], ['systemctl', 'enable', 'vaultune-bridge.service']):
        subprocess.run(cmd, check=True, timeout=20)
    return 'Dienst installiert. Nach Beenden dieser GUI mit sudo systemctl start vaultune-bridge starten.'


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

    def trusted(self):
        return self.headers.get('Host', '') in ('127.0.0.1:' + str(read_config().get('web_port', 8099)), 'localhost:' + str(read_config().get('web_port', 8099)))

    def do_GET(self):
        if not self.trusted():
            self.send(403, {'error': 'Ungueltiger Host'})
            return
        try:
            if self.path == '/':
                self.send(200, PAGE.replace('__CSRF__', CSRF), 'text/html')
            elif self.path == '/api/config':
                self.send(200, read_config())
            elif self.path == '/api/status':
                cfg = read_config()
                history = []
                if DB.exists():
                    conn = initdb()
                    history = [dict(account=r[0], playlist=r[1], jellyfin_id=r[2]) for r in conn.execute('SELECT account, playlist, jellyfin_id FROM playlist_state ORDER BY rowid DESC LIMIT 30')]
                    conn.close()
                self.send(200, {'running': STATE['running'], 'auto_sync': cfg.get('auto_sync'), 'configured': bool(cfg.get('accounts') and cfg.get('jellyfin_api_key')), 'history': history})
            elif self.path == '/api/logs':
                self.send(200, {'lines': LOG_LINES[-200:]})
            else:
                self.send(404, {'error': 'Nicht gefunden'})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def do_POST(self):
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
            if self.path == '/api/config':
                write_config(data)
                self.send(200, {'message': 'Gespeichert'})
            elif self.path in ('/api/check', '/api/run'):
                if not start_worker(self.path == '/api/check'):
                    self.send(409, {'error': 'Lauf bereits aktiv'})
                else:
                    self.send(200, {'message': 'Pruefung gestartet' if self.path == '/api/check' else 'Synchronisierung gestartet'})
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
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    memory = MemoryLog()
    memory.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    LOG.addHandler(memory)
    BASE.mkdir(parents=True, exist_ok=True)
    if args.install_service:
        print(install_service())
        subprocess.run(['systemctl', 'start', 'vaultune-bridge.service'], check=True, timeout=20)
        print('Dienst gestartet; GUI: http://127.0.0.1:8099')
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
    threading.Thread(target=scheduler, daemon=True).start()
    port = int(read_config().get('web_port', 8099))
    LOG.info('GUI erreichbar unter http://127.0.0.1:%d', port)
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()


if __name__ == '__main__':
    main()
