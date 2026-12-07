#!/usr/bin/env python3

#ToDo:
#okay auch pause stop resume für jobs im submenü und pause all usw oben) und btw wenn man job löscht fragen ob auch profildaten (tools/florian löschen oder nur job und wenn job löschen heißt dann token weg(final ist dann nur datn da) und entsprechend anders in downloads usw darstellen (weiterhin aber im export dabei) und denk dran diese neue version wird final werden also sollte sauber stable sein
#

"""
Vaultune 6.1 — Final Minimal Music Downloader
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import queue
import ctypes
from pathlib import Path

import tkinter as tk
from tkinter import ttk, messagebox

APP_NAME = "Vaultune"
ACCENT   = "#0D9488"
BG_MAIN  = "#F8FAFC"
BG_SIDE  = "#0F172A"
BG_CARD  = "#FFFFFF"
TEXT_DARK= "#0F172A"
TEXT_MUTED="#64748B"

# ============================================================
#  Pfade (Strikt nach Vorgabe)
# ============================================================
HOME       = Path.home()
BASE_DIR   = HOME / 'Music' / APP_NAME
CONF_DIR   = BASE_DIR / 'config'
TOOLS_DIR  = BASE_DIR / 'tools'
EXPORT_DIR = BASE_DIR / 'export'

JOBS_FILE  = CONF_DIR / 'jobs.json'
PROFS_FILE = CONF_DIR / 'profiles.json'
TEMP_DIR   = CONF_DIR / 'tmp'
GAMDL_CONF = HOME / '.gamdl' / 'config.yml'

AUDIO_EXTS = {'.m4a', '.mp3', '.flac', '.ogg', '.opus', '.wav', '.aac'}

for d in (BASE_DIR, CONF_DIR, TOOLS_DIR, EXPORT_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

CREATE_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0

def hidden_popen(cmd, **kwargs):
    if sys.platform == 'win32':
        kwargs.setdefault('creationflags', CREATE_NO_WINDOW)
    return subprocess.Popen(cmd, **kwargs)

def scan_audio(folder):
    if not folder.exists(): return []
    return sorted([p for p in folder.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO_EXTS])

def write_m3u8(files, out_path, base=None):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base = Path(base) if base else out_path.parent
    lines = ['#EXTM3U']
    for f in files:
        try: rel = os.path.relpath(f, base)
        except ValueError: rel = str(f)
        lines.append(f'#EXTINF:-1,{f.stem}')
        lines.append(rel.replace('\\', '/'))
    out_path.write_text('\n'.join(lines), encoding='utf-8')
    return out_path

def suspend_process(pid):
    try:
        if sys.platform == 'win32':
            ntdll = ctypes.WinDLL('ntdll')
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            h = k32.OpenProcess(0x0800, False, pid)
            if h:
                ntdll.NtSuspendProcess(h); k32.CloseHandle(h); return True
        else:
            os.kill(pid, 19); return True
    except Exception: pass
    return False

def resume_process(pid):
    try:
        if sys.platform == 'win32':
            ntdll = ctypes.WinDLL('ntdll')
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            h = k32.OpenProcess(0x0800, False, pid)
            if h:
                ntdll.NtResumeProcess(h); k32.CloseHandle(h); return True
        else:
            os.kill(pid, 18); return True
    except Exception: pass
    return False

def kill_tree(pid):
    try:
        if sys.platform == 'win32':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=10)
        else:
            os.kill(pid, 9)
    except Exception: pass

def tool_installed(name):
    try:
        r = hidden_popen([sys.executable, '-m', 'pip', 'show', name], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        r.wait()
        return r.returncode == 0
    except Exception:
        return False

def copy_self():
    target = BASE_DIR / f'{APP_NAME}.pyw'
    if not target.exists() and Path(sys.argv[0]).resolve() != target.resolve():
        try: shutil.copy2(sys.argv[0], target)
        except Exception: pass

# ============================================================
#  Profil-Verwaltung
# ============================================================
class ProfileStore:
    def __init__(self):
        self.file = PROFS_FILE
        self.data = {}
        if self.file.exists():
            try: self.data = json.loads(self.file.read_text('utf-8'))
            except Exception: pass

    def save_profile(self, name, source, token='', cookies=''):
        if not name: return
        if name not in self.data: self.data[name] = {}
        if token: self.data[name][f'{source}_token'] = token
        if cookies: self.data[name][f'{source}_cookies'] = cookies
        try: self.file.write_text(json.dumps(self.data, indent=2), 'utf-8')
        except Exception: pass

    def get_profiles(self):
        return list(self.data.keys())
        
    def get_token(self, name, source):
        return self.data.get(name, {}).get(f'{source}_token', '')
        
    def get_cookies(self, name, source):
        return self.data.get(name, {}).get(f'{source}_cookies', '')

# ============================================================
#  Datenklassen
# ============================================================
class Track:
    def __init__(self, name):
        self.id = str(uuid.uuid4())[:6]
        self.name = name
        self.status = 'queued'

    def icon(self):
        return {'queued':'⏳','running':'▶','done':'✓','failed':'✗'}.get(self.status,'?')

class Job:
    def __init__(self, source, url, profile, download_source=None, fmt=None, token='', cookies=''):
        self.id = str(uuid.uuid4())[:8]
        self.source = source
        self.url = url
        self.profile = profile
        self.download_source = download_source or source
        self.format = fmt or ('aac' if self.source=='apple' else 'mp3')
        self.token = token
        self.cookies = cookies
        self.status = 'queued'
        self.log = []
        self.created = time.time()
        self.started = None
        self.finished = None
        self.output_dir = None
        self.error = None
        self.tracks = {}
        self.total_expected = 0

    @property
    def icon(self):
        return {'queued':'⏳','running':'▶','paused':'⏸','done':'✓','failed':'✗','stopped':'⏹'}.get(self.status,'?')

    @property
    def stats(self):
        c = {'done':0, 'failed':0}
        for t in self.tracks.values():
            if t.status == 'done': c['done'] += 1
            elif t.status == 'failed': c['failed'] += 1
        return c

    def to_dict(self):
        return {
            'id': self.id, 'source': self.source, 'url': self.url, 'profile': self.profile,
            'download_source': self.download_source, 'format': self.format,
            'status': self.status, 'created': self.created, 'started': self.started,
            'finished': self.finished, 'output_dir': str(self.output_dir) if self.output_dir else None,
            'error': self.error, 'total_expected': self.total_expected,
            'tracks': {k: {'name': v.name, 'status': v.status} for k, v in self.tracks.items()}
        }

# ============================================================
#  Job Queue
# ============================================================
class JobQueue:
    def __init__(self, app):
        self.app = app
        self.jobs = []
        self.current = None
        self.proc = None
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        if not JOBS_FILE.exists(): return
        try:
            for d in json.loads(JOBS_FILE.read_text('utf-8')):
                j = Job(d['source'], d.get('url',''), d['profile'], d.get('download_source'), d.get('format'))
                j.id = d['id']
                j.status = 'stopped' if d['status'] in ('running','paused') else d['status']
                j.created = d.get('created', time.time())
                j.started = d.get('started')
                j.finished = d.get('finished')
                j.error = d.get('error')
                j.total_expected = d.get('total_expected', 0)
                if d.get('output_dir'): j.output_dir = Path(d['output_dir'])
                for tid, td in d.get('tracks', {}).items():
                    t = Track(td['name'])
                    t.id = tid; t.status = td['status']
                    j.tracks[tid] = t
                self.jobs.append(j)
        except Exception: pass

    def _save(self):
        try: JOBS_FILE.write_text(json.dumps([j.to_dict() for j in self.jobs], indent=2), 'utf-8')
        except Exception: pass

    def add(self, job):
        with self.lock: self.jobs.append(job)
        self._save(); self._schedule()

    def pause(self):
        if self.current and self.proc:
            if suspend_process(self.proc.pid):
                self.current.status = 'paused'; self._log(self.current, '⏸ Pausiert'); self._refresh()

    def resume(self):
        if self.current and self.proc:
            if resume_process(self.proc.pid):
                self.current.status = 'running'; self._log(self.current, '▶ Fortgesetzt'); self._refresh()

    def stop(self):
        if self.current:
            job = self.current; job.status = 'stopped'
            if self.proc: kill_tree(self.proc.pid)
            self._log(job, '⏹ Gestoppt')
            self.current = None; self.proc = None
            self._save(); self._refresh(); self._schedule()

    def retry(self, job):
        if job.status not in ('failed','stopped','done'): return
        job.status = 'queued'; job.error = None; job.log = []
        for t in job.tracks.values():
            if t.status == 'failed': t.status = 'queued'
        self._save(); self._refresh(); self._schedule()

    def retry_track(self, job, track):
        track.status = 'queued'
        if job.status in ('failed', 'stopped', 'done'):
            job.status = 'queued'; self._schedule()
        self._save(); self._refresh()

    def remove(self, job):
        if job == self.current: self.stop()
        if job in self.jobs:
            self.jobs.remove(job); self._save(); self._refresh()

    def _schedule(self):
        with self.lock:
            if self.current: return
            for j in self.jobs:
                if j.status == 'queued': self._start(j); return

    def _start(self, job):
        self.current = job; job.status = 'running'
        job.started = time.time(); job.log = []; job.error = None
        threading.Thread(target=self._worker, args=(job,), daemon=True).start()

    def _worker(self, job):
        try:
            if job.download_source == 'apple': self._run_apple(job)
            elif job.download_source in ('youtube', 'soundcloud'): self._run_ytdlp(job)
            else: self._run_spotdl(job)

            if job.status != 'stopped':
                st = job.stats
                job.status = 'done' if st['done'] > 0 else 'failed'
                if job.status == 'failed' and not job.error: job.error = 'Keine Songs geladen'
        except Exception as e:
            job.status = 'failed'; job.error = str(e); self._log(job, f'✗ {e}')
        finally:
            job.finished = time.time()
            try: self._create_m3u8(job)
            except Exception: pass
            self.current = None; self.proc = None
            self._save(); self._refresh(); self._schedule()

    def _run_apple(self, job):
        out = TOOLS_DIR / 'gamdl' / job.profile; out.mkdir(parents=True, exist_ok=True)
        job.output_dir = out
        backup = GAMDL_CONF.read_text() if GAMDL_CONF.exists() else None
        GAMDL_CONF.parent.mkdir(parents=True, exist_ok=True)
        lines = ["auth:", "  mode: media-user-token", f"  media_user_token: '{job.token}'"]
        if job.cookies:
            ck = TEMP_DIR / f'{job.id}_cookies.txt'; ck.write_text(job.cookies, 'utf-8')
            lines.append(f"  cookies_path: '{ck.as_posix()}'")
        lines += ["download:", "  song_codec_priority:", f"    - {job.format}", "output:", f"  directory: '{out.as_posix()}'", "  save_playlist: true"]
        GAMDL_CONF.write_text('\n'.join(lines) + '\n', 'utf-8')
        try:
            cmd = ['gamdl', 'rip', job.url] if job.url else ['gamdl', 'library', '--library-auto-select', 'songs']
            self._run_proc(job, cmd)
        finally:
            if backup is not None: GAMDL_CONF.write_text(backup, 'utf-8')
            else: GAMDL_CONF.unlink(missing_ok=True)
            for f in TEMP_DIR.glob(f'{job.id}_*'): f.unlink(missing_ok=True)

    def _run_spotdl(self, job):
        out = TOOLS_DIR / 'spotdl' / job.profile; out.mkdir(parents=True, exist_ok=True)
        job.output_dir = out
        cmd = ['spotdl', '--output', str(out), '--format', job.format]
        if job.cookies:
            ck = TEMP_DIR / f'{job.id}_cookies.txt'; ck.write_text(job.cookies, 'utf-8')
            cmd += ['--cookie-file', str(ck)]
        url = job.url or 'https://open.spotify.com/collection/tracks'
        cmd += ['download', url]
        try: self._run_proc(job, cmd)
        finally:
            for f in TEMP_DIR.glob(f'{job.id}_*'): f.unlink(missing_ok=True)

    def _run_ytdlp(self, job):
        out = TOOLS_DIR / 'yt-dlp' / job.profile; out.mkdir(parents=True, exist_ok=True)
        job.output_dir = out
        cmd = ['yt-dlp', '-x', '--audio-format', job.format, '--audio-quality', '0', '-o', f'{out}/%(title)s.%(ext)s', job.url]
        self._run_proc(job, cmd)

    def _run_proc(self, job, cmd):
        self._log(job, f'$ {" ".join(cmd)}')
        proc = hidden_popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace', bufsize=1, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        self.proc = proc
        for line in proc.stdout:
            line = line.rstrip('\r\n')
            if not line: continue
            self._log(job, line)
            self._parse(job, line)
        proc.wait()

    def _parse(self, job, line):
        s = line.strip()
        if not s: return
        if 'discovered' in s:
            m = re.search(r'\((\d+)\s+discovered\)', s)
            if m: job.total_expected = int(m.group(1)); self._refresh()
            return

        m = re.search(r'^[✓↷✗]\s+(.+?):\s*(downloaded|skipped|failed|downloading)', s, re.I)
        if m:
            name = m.group(1).strip(); act = m.group(2).lower()
            tid = next((k for k,v in job.tracks.items() if v.name == name), None)
            if not tid: t = Track(name); job.tracks[t.id] = t; tid = t.id
            t = job.tracks[tid]
            if act in ('downloaded', 'skipped'): t.status = 'done'
            elif act == 'failed': t.status = 'failed'
            elif act == 'downloading': t.status = 'running'
            self._refresh(); return

        if 'Downloaded' in s:
            m2 = re.search(r'Downloaded\s+"([^"]+)"', s)
            if m2:
                name = m2.group(1)
                if not any(v.name == name for v in job.tracks.values()):
                    t = Track(name); t.status = 'done'; job.tracks[t.id] = t; self._refresh()

    def _create_m3u8(self, job):
        if not job.output_dir or not job.output_dir.exists(): return
        files = scan_audio(job.output_dir)
        if not files: return
        if job.url:
            m = re.search(r'/(?:playlist|album)/([^/?]+)', job.url)
            name = m.group(1).replace('-', ' ').title() if m else f'{job.profile} {job.source.title()}'
        else: name = f'{job.profile} {job.source.title()}'
        write_m3u8(files, job.output_dir / f'{name}.m3u8')

    def _log(self, job, line):
        job.log.append(line)
        if len(job.log) > 2000: job.log = job.log[-2000:]
        self.app.on_job_line(job, line)
    def _refresh(self): self.app.refresh()

# ============================================================
#  Export
# ============================================================
def export_all():
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    moved = {}
    for tool_dir in TOOLS_DIR.iterdir():
        if not tool_dir.is_dir(): continue
        for prof_dir in tool_dir.iterdir():
            if not prof_dir.is_dir(): continue
            files = scan_audio(prof_dir)
            if not files: continue
            news = []
            for f in files:
                target_dir = EXPORT_DIR / tool_dir.name / prof_dir.name
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / f.name
                if target.exists():
                    i = 1
                    while target.exists(): target = target_dir / f'{f.stem} ({i}){f.suffix}'; i += 1
                shutil.move(str(f), str(target)); news.append(target)
            moved[(tool_dir.name, prof_dir.name)] = news
            for old in prof_dir.glob('*.m3u8'): old.unlink(missing_ok=True)

    for (tool, profile), files in moved.items():
        write_m3u8(files, EXPORT_DIR / tool / profile / f'{profile} {tool}.m3u8')
    all_files = [f for fs in moved.values() for f in fs]
    if all_files: write_m3u8(all_files, EXPORT_DIR / 'Alle Songs.m3u8')
    return sum(len(fs) for fs in moved.values())

# ============================================================
#  Fenster (Toplevel)
# ============================================================
class LogWindow(tk.Toplevel):
    def __init__(self, app, job):
        super().__init__(app)
        self.title(f"{APP_NAME} - {job.profile} - Log ({job.source})")
        self.geometry("700x500")
        self.app = app
        self.job = job
        
        self.text = tk.Text(self, font=('Consolas', 9), bg='#0F172A', fg='#E2E8F0', wrap='word', state='disabled')
        self.text.pack(fill='both', expand=True)
        
        for line in job.log: self.append(line)
        self.protocol("WM_DELETE_WINDOW", self.close)
        app.register_window(job.id, 'log', self)
        
    def append(self, line):
        self.text.configure(state='normal')
        self.text.insert('end', line + '\n')
        self.text.see('end')
        self.text.configure(state='disabled')
        
    def close(self):
        self.app.unregister_window(self.job.id, 'log')
        self.destroy()

class SongsWindow(tk.Toplevel):
    def __init__(self, app, job):
        super().__init__(app)
        self.title(f"{APP_NAME} - {job.profile} - Songs ({job.source})")
        self.geometry("500x600")
        self.app = app
        self.job = job

        self.tree = ttk.Treeview(self, columns=('status',), show='tree headings', selectmode='browse')
        self.tree.heading('#0', text='Songname'); self.tree.column('#0', width=350, anchor='w')
        self.tree.heading('status', text='Status'); self.tree.column('status', width=100, anchor='w')
        self.tree.pack(fill='both', expand=True)
        
        self.btn_retry = ttk.Button(self, text='🔁 Retry ausgewählten Song', command=self._retry)
        self.btn_retry.pack(pady=5)
        
        self.tree.bind('<<TreeviewSelect>>', lambda e: self._update_btn())
        self.refresh()
        self.protocol("WM_DELETE_WINDOW", self.close)
        app.register_window(job.id, 'songs', self)

    def refresh(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for t in self.job.tracks.values():
            self.tree.insert('', 'end', iid=t.id, text=t.name, values=(t.status,), tags=(t.status,))
        if sel and self.tree.exists(sel[0]): self.tree.selection_set(sel[0])
        self._update_btn()

    def _update_btn(self):
        sel = self.tree.selection()
        if not sel:
            self.btn_retry.configure(state='disabled'); return
        t = self.job.tracks.get(sel[0])
        if t and t.status == 'failed': self.btn_retry.configure(state='normal')
        else: self.btn_retry.configure(state='disabled')

    def _retry(self):
        sel = self.tree.selection()
        if not sel: return
        t = self.job.tracks.get(sel[0])
        if not t or t.status != 'failed': return
        
        new_job = Job(self.job.source, t.name, self.job.profile, download_source=self.job.download_source, fmt=self.job.format)
        new_job.url = t.name
        self.app.queue.add(new_job)
        messagebox.showinfo("Retry", f"Retry-Job für '{t.name}' gestartet.", parent=self)

    def close(self):
        self.app.unregister_window(self.job.id, 'songs')
        self.destroy()

# ============================================================
#  Main GUI
# ============================================================
class StartupWindow(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} – Setup")
        self.geometry("480x280"); self.resizable(False, False); self.configure(bg=BG_MAIN)
        self.eval('tk::PlaceWindow . center')
        tk.Label(self, text=f"{APP_NAME} wird eingerichtet…", font=('Segoe UI', 14, 'bold'), bg=BG_MAIN).pack(pady=(40, 8))
        self.status = tk.Label(self, text="Prüfe Abhängigkeiten…", font=('Segoe UI', 10), bg=BG_MAIN, fg=TEXT_MUTED); self.status.pack()
        self.progress = ttk.Progressbar(self, mode='indeterminate', length=360); self.progress.pack(pady=20); self.progress.start(10)
        self.log = tk.Text(self, height=6, font=('Consolas', 8), bg='#0F172A', fg='#E2E8F0', state='disabled'); self.log.pack(fill='x', padx=20, pady=(0, 20))
        self.after(100, self._run)
        
    def _log(self, msg):
        self.log.configure(state='normal'); self.log.insert('end', msg + '\n'); self.log.see('end'); self.log.configure(state='disabled')
        
    def _run(self):
        def work():
            missing = [p for p in ('gamdl', 'spotdl', 'yt-dlp') if not tool_installed(p)]
            if not missing: self.after(0, self._finish); return
            self.after(0, lambda: self.status.config(text="Installiere fehlende Tools…"))
            for spec in missing:
                self.after(0, lambda s=spec: self._log(f'⬇ Installiere {s}…'))
                try:
                    r = hidden_popen([sys.executable, '-m', 'pip', 'install', '--upgrade', spec], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    for line in r.stdout:
                        if line.strip(): self.after(0, lambda l=line.strip(): self._log(l))
                    r.wait()
                except Exception as e:
                    self.after(0, lambda: messagebox.showerror("Fehler", str(e))); self.after(0, self.destroy); return
            self.after(0, self._finish)
        threading.Thread(target=work, daemon=True).start()
        
    def _finish(self):
        self.progress.stop(); self.status.config(text="Fertig. Starte Vaultune…"); self.after(500, self._launch)
        
    def _launch(self):
        self.destroy(); app = App(); app.protocol('WM_DELETE_WINDOW', app._on_close); app.mainloop()

class DownloadView(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=24)
        self.app = app; self.source = None
        self._build()

    def _build(self):
        ttk.Label(self, text='Neuer Download', style='H1.TLabel').pack(anchor='w')
        ttk.Label(self, text='Wähle die Quelle', style='Muted.TLabel').pack(anchor='w', pady=(2, 20))
        cards = ttk.Frame(self); cards.pack(fill='x', pady=(0, 20))
        self.apple_card = self._card(cards, '🍎', 'Apple Music', 'apple')
        self.spotify_card = self._card(cards, '🎧', 'Spotify', 'spotify')
        self.yt_card = self._card(cards, '▶️', 'YouTube', 'youtube')
        self.sc_card = self._card(cards, '☁️', 'SoundCloud', 'soundcloud')
        self.form = ttk.Frame(self); self.form.pack(fill='x')
        self._show_welcome()

    def _card(self, parent, icon, label, source):
        f = tk.Frame(parent, bg=BG_CARD, highlightbackground='#E2E8F0', highlightthickness=1, cursor='hand2')
        f.pack(side='left', padx=(0, 8), fill='x', expand=True)
        tk.Label(f, text=icon, bg=BG_CARD, font=('Segoe UI Emoji', 20)).pack(pady=(16, 6))
        tk.Label(f, text=label, bg=BG_CARD, fg=TEXT_DARK, font=('Segoe UI', 10, 'bold')).pack()
        tk.Label(f, text='Klicken', bg=BG_CARD, fg='#94A3B8', font=('Segoe UI', 8)).pack(pady=(2, 16))
        for w in [f] + f.winfo_children(): w.bind('<Button-1>', lambda e, s=source: self.select_source(s))
        return f

    def _field(self, label, key, multiline=False, parent=None, values=None):
        if parent is None: parent = self.form
        f = ttk.Frame(parent); f.pack(fill='x', pady=(0, 10))
        ttk.Label(f, text=label, style='Bold.TLabel').pack(anchor='w', pady=(0, 4))
        if multiline:
            w = tk.Text(f, height=4, font=('Consolas', 9), relief='solid', bd=1, wrap='word')
            w.pack(fill='x'); setattr(self, f'field_{key}', w)
        else:
            var = tk.StringVar()
            if values:
                e = ttk.Combobox(f, textvariable=var, values=values, font=('Segoe UI', 9))
            else:
                e = ttk.Entry(f, textvariable=var, font=('Segoe UI', 9))
            e.pack(fill='x', ipady=4); setattr(self, f'field_{key}', var)

    def _show_welcome(self):
        for w in self.form.winfo_children(): w.destroy()
        ttk.Label(self.form, text='👆 Wähle oben eine Quelle, um zu starten', style='Muted.TLabel').pack(pady=40)

    def select_source(self, source):
        self.source = source
        for card, src in [(self.apple_card,'apple'),(self.spotify_card,'spotify'),(self.yt_card,'youtube'),(self.sc_card,'soundcloud')]:
            card.configure(highlightbackground=ACCENT if src == source else '#E2E8F0', highlightthickness=2 if src == source else 1)
        self._show_form()

    def _show_form(self):
        for w in self.form.winfo_children(): w.destroy()
        
        if self.source == 'apple':
            self._field('Media User Token (erforderlich)', 'token')
            self._field('URL (leer = Mediathek)', 'url')
        elif self.source == 'spotify':
            self._field('Cookies (Netscape, optional)', 'cookies', multiline=True)
            self._field('URL (leer = Liked Songs)', 'url')
        else:
            self._field('URL (Video/Playlist)', 'url')
            
        f = ttk.Frame(self.form); f.pack(fill='x', pady=(0, 10))
        ttk.Label(f, text='Profil-Name (User)', style='Bold.TLabel').pack(anchor='w', pady=(0, 4))
        self.field_profile = tk.StringVar(value=self.app.profiles.get_profiles()[0] if self.app.profiles.get_profiles() else 'default')
        cb = ttk.Combobox(f, textvariable=self.field_profile, values=self.app.profiles.get_profiles(), font=('Segoe UI', 9))
        cb.pack(fill='x', ipady=4)
        
        def on_profile_select(e):
            p = self.field_profile.get()
            if self.source == 'apple' and hasattr(self, 'field_token'):
                self.field_token.set(self.app.profiles.get_token(p, 'apple'))
            elif self.source == 'spotify' and hasattr(self, 'field_cookies'):
                self.field_cookies.delete('1.0', 'end')
                self.field_cookies.insert('1.0', self.app.profiles.get_cookies(p, 'spotify'))
        cb.bind('<<ComboboxSelected>>', on_profile_select)
        self.after(100, lambda: on_profile_select(None))
        
        self.adv_toggle = tk.BooleanVar(value=False)
        self.adv_toggle_widget = ttk.Checkbutton(self.form, text='▶ Erweiterte Optionen (Cross-Download / Format)', variable=self.adv_toggle, command=self._toggle_adv)
        self.adv_toggle_widget.pack(anchor='w', pady=(10, 5))
        
        self.adv_frame = ttk.Frame(self.form)
        self._field('Format', 'format', parent=self.adv_frame, values=['aac', 'mp3', 'flac', 'm4a', 'opus'])
        self.field_format.set('aac' if self.source=='apple' else 'mp3')
        
        f = ttk.Frame(self.adv_frame); f.pack(fill='x', pady=(0, 10))
        ttk.Label(f, text='Download-Quelle (Audio)', style='Bold.TLabel').pack(anchor='w', pady=(0, 4))
        self.field_dl_source = tk.StringVar(value=self.source)
        cb2 = ttk.Combobox(f, textvariable=self.field_dl_source, values=['apple', 'spotify', 'youtube', 'soundcloud'], state='readonly')
        cb2.pack(fill='x')
        
        ttk.Label(self.adv_frame, text='Hinweis: Spotify lädt standardmäßig Audio von YouTube. Cross-Download zu Apple erfordert einen gültigen Token.', style='Muted.TLabel', wraplength=400, justify='left').pack(anchor='w', pady=(0, 10))

        ttk.Button(self.form, text='▶ Download starten', style='Accent.TButton', command=self._start).pack(pady=(15, 0))

    def _toggle_adv(self):
        if self.adv_toggle.get(): self.adv_frame.pack(fill='x', after=self.adv_toggle_widget)
        else: self.adv_frame.pack_forget()

    def _start(self):
        profile = self.field_profile.get().strip() or 'default'
        url = self.field_url.get().strip()
        if self.source == 'apple' and not self.field_token.get().strip():
            return messagebox.showerror('Fehler', 'Token fehlt.')
        if self.source in ('youtube', 'soundcloud') and not url:
            return messagebox.showerror('Fehler', 'URL fehlt.')
        
        token = self.field_token.get().strip() if self.source=='apple' else ''
        cookies = self.field_cookies.get('1.0','end-1c').strip() if self.source=='spotify' else ''
        
        self.app.profiles.save_profile(profile, self.source, token, cookies)
        
        dl_source = self.field_dl_source.get() if self.adv_toggle.get() else self.source
        fmt = self.field_format.get().strip() if self.adv_toggle.get() else None
        
        job = Job(self.source, url, profile, download_source=dl_source, fmt=fmt, token=token, cookies=cookies)
        self.app.queue.add(job)
        self.app.show('jobs')
        self._reset()

    def _reset(self):
        self.source = None
        for card in (self.apple_card, self.spotify_card, self.yt_card, self.sc_card):
            card.configure(highlightbackground='#E2E8F0', highlightthickness=1)
        self._show_welcome()

class JobsView(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=24)
        self.app = app
        self.filter_var = tk.StringVar(value='Alle')
        self._build()

    def _build(self):
        head = ttk.Frame(self); head.pack(fill='x', pady=(0, 16))
        ttk.Label(head, text='Downloads', style='H1.TLabel').pack(side='left')
        ttk.Button(head, text=f'📦 Export', command=self._export).pack(side='right')
        
        bar = ttk.Frame(self); bar.pack(fill='x', pady=(0, 10))
        ttk.Label(bar, text='Filter:').pack(side='left')
        cb = ttk.Combobox(bar, textvariable=self.filter_var, values=['Alle', 'Nur Fehlgeschlagene', 'Nur Aktive'], width=16, state='readonly')
        cb.pack(side='left', padx=(4, 20)); cb.bind('<<ComboboxSelected>>', lambda e: self.refresh())
        
        # Globale Buttons
        self.b_pause = ttk.Button(bar, text='⏸ Pause', command=self._pause)
        self.b_resume = ttk.Button(bar, text='▶ Resume', command=self._resume)
        self.b_stop = ttk.Button(bar, text='⏹ Stop', command=self._stop)
        for b in (self.b_pause, self.b_resume, self.b_stop):
            b.pack(side='left', padx=(0, 6))

        # Tabelle
        self.tree = ttk.Treeview(self, columns=('source', 'profile', 'progress', 'status'), show='headings', selectmode='browse')
        for c, h, w, stretch in [('source','Quelle',100,False),('profile','Profil',150,True),('progress','Fortschritt',150,True),('status','Status',100,False)]:
            self.tree.heading(c, text=h); self.tree.column(c, width=w, anchor='w', stretch=stretch)
        vsb = ttk.Scrollbar(self, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        vsb.pack(side='right', fill='y')
        
        self.tree.bind('<<TreeviewSelect>>', lambda e: self._update_buttons())
        self.tree.bind('<Button-3>', self._show_context_menu) # Rechtsklick

    def _show_context_menu(self, event):
        row = self.tree.identify_row(event.y)
        if not row: return
        self.tree.selection_set(row)
        j = self._selected()
        if not j: return

        m = tk.Menu(self, tearoff=0)
        m.add_command(label="📝 Log öffnen", command=self._open_log)
        m.add_command(label="🎵 Songs anzeigen", command=self._open_songs)
        m.add_separator()
        m.add_command(label="🔁 Job wiederholen", command=self._retry, state='normal' if j.status in ('failed','stopped','done') else 'disabled')
        m.add_command(label="🗑 Entfernen", command=self._remove, state='disabled' if j == self.app.queue.current else 'normal')
        m.tk_popup(event.x_root, event.y_root)

    def on_show(self):
        self.refresh()

    def refresh(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        f = self.filter_var.get()
        for j in sorted(self.app.queue.jobs, key=lambda x: x.created, reverse=True):
            if f == 'Nur Fehlgeschlagene' and j.status != 'failed' and not any(t.status=='failed' for t in j.tracks.values()): continue
            if f == 'Nur Aktive' and j.status not in ('running','queued','paused'): continue
            
            st = j.stats
            prog = f"{st['done']}/{j.total_expected or '?'} (+{st['failed']} ✗)"
            self.tree.insert('', 'end', iid=j.id, values=(j.source, j.profile, prog, j.status), tags=(j.status,))
        
        if sel and self.tree.exists(sel[0]): self.tree.selection_set(sel[0])
        self._update_buttons()

    def update_row(self, job):
        if not self.tree.exists(job.id): return
        st = job.stats
        prog = f"{st['done']}/{job.total_expected or '?'} (+{st['failed']} ✗)"
        self.tree.item(job.id, values=(job.source, job.profile, prog, job.status), tags=(job.status,))

    def _selected(self):
        sel = self.tree.selection()
        return next((j for j in self.app.queue.jobs if j.id == sel[0]), None) if sel else None

    def _update_buttons(self):
        q = self.app.queue
        running = q.current
        self.b_pause.configure(state='normal' if running and running.status == 'running' else 'disabled')
        self.b_resume.configure(state='normal' if running and running.status == 'paused' else 'disabled')
        self.b_stop.configure(state='normal' if running else 'disabled')

    def _pause(self): self.app.queue.pause(); self._update_buttons()
    def _resume(self): self.app.queue.resume(); self._update_buttons()
    def _stop(self): self.app.queue.stop(); self._update_buttons()
    
    def _retry(self):
        j = self._selected()
        if j: self.app.queue.retry(j)
        
    def _remove(self):
        j = self._selected()
        if j and messagebox.askyesno('Entfernen', f'Job "{j.profile}" ({j.source}) entfernen?'):
            self.app.queue.remove(j)
            
    def _open_log(self):
        j = self._selected()
        if j: self.app.open_window(j, 'log')
        
    def _open_songs(self):
        j = self._selected()
        if j: self.app.open_window(j, 'songs')

    def _export(self):
        if self.app.queue.current and not messagebox.askyesno('Download läuft', 'Stoppen?'): return
        if self.app.queue.current: self.app.queue.stop()
        if not messagebox.askyesno('Export', f'Alle Songs nach {EXPORT_DIR} verschieben?'): return
        try:
            n = export_all()
            messagebox.showinfo('Export fertig', f'{n} Songs exportiert.')
            self.refresh()
        except Exception as e: messagebox.showerror('Fehler', str(e))

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME); self.geometry('1050x700'); self.minsize(850, 500); self.configure(bg=BG_MAIN)
        self.f_h1, self.f_h2, self.f_ui = ('Segoe UI', 18, 'bold'), ('Segoe UI', 11, 'bold'), ('Segoe UI', 9)
        self.ui_queue = queue.Queue(); self._styles(); 
        
        self.profiles = ProfileStore()
        self.queue = JobQueue(self)
        self.windows = {}
        
        self._build(); self.after(80, self._drain); self.after(50, lambda: self.show('download'))

    def _styles(self):
        s = ttk.Style()
        try: s.theme_use('clam')
        except tk.TclError: pass
        s.configure('.', font=self.f_ui, background=BG_MAIN)
        s.configure('TFrame', background=BG_MAIN)
        s.configure('TLabel', background=BG_MAIN)
        s.configure('TButton', font=self.f_ui, padding=(10, 6))
        s.configure('Accent.TButton', font=self.f_h2, padding=(14, 8), background=ACCENT, foreground='white')
        s.map('Accent.TButton', background=[('active', '#0F766E')])
        s.configure('H1.TLabel', font=self.f_h1, background=BG_MAIN)
        s.configure('Bold.TLabel', font=('Segoe UI', 9, 'bold'), background=BG_MAIN)
        s.configure('Muted.TLabel', font=self.f_ui, foreground=TEXT_MUTED, background=BG_MAIN)
        s.configure('Treeview', font=self.f_ui, rowheight=28, background='#fff', fieldbackground='#fff', borderwidth=0)
        s.configure('Treeview.Heading', font=('Segoe UI', 9, 'bold'), padding=(8, 8), background='#F1F5F9', borderwidth=0)
        s.configure('running.Treeview', background='#EFF6FF')
        s.configure('paused.Treeview', background='#FEF3C7')
        s.configure('done.Treeview', background='#ECFDF5')
        s.configure('failed.Treeview', background='#FEE2E2')

    def _build(self):
        side = tk.Frame(self, bg=BG_SIDE, width=200); side.pack(side='left', fill='y'); side.pack_propagate(False)
        tk.Label(side, text='🎵', bg=BG_SIDE, fg='#2DD4BF', font=('Segoe UI Emoji', 20)).pack(pady=(24, 4))
        tk.Label(side, text=APP_NAME, bg=BG_SIDE, fg='#FFFFFF', font=('Segoe UI', 14, 'bold')).pack()
        tk.Label(side, text='Music Downloader', bg=BG_SIDE, fg='#64748B', font=('Segoe UI', 8)).pack(pady=(2, 24))
        
        self.nav_items = {}
        for key, icon, label in [('download', '⬇️', 'Download'), ('jobs', '📋', 'Downloads')]:
            self._nav(side, key, icon, label)
        
        tk.Frame(side, bg=BG_SIDE).pack(expand=True)
        self.stat_frame = tk.Frame(side, bg=BG_SIDE); self.stat_frame.pack(fill='x', padx=16, pady=(0, 16))
        self.stat1 = tk.Label(self.stat_frame, text='', bg=BG_SIDE, fg='#94A3B8', font=('Segoe UI', 8), anchor='w'); self.stat1.pack(fill='x')
        self.stat2 = tk.Label(self.stat_frame, text='', bg=BG_SIDE, fg='#94A3B8', font=('Segoe UI', 8), anchor='w'); self.stat2.pack(fill='x')
        
        self.content = tk.Frame(self, bg=BG_MAIN); self.content.pack(side='left', fill='both', expand=True)
        self.views = {'download': DownloadView(self.content, self), 'jobs': JobsView(self.content, self)}
        self.current = None; self._update_status()

    def _nav(self, parent, key, icon, label):
        f = tk.Frame(parent, bg=BG_SIDE, cursor='hand2'); f.pack(fill='x', padx=10, pady=1)
        icon_lbl = tk.Label(f, text=icon, bg=BG_SIDE, fg='#94A3B8', font=('Segoe UI Emoji', 11)); icon_lbl.pack(side='left', padx=(8, 8), pady=8)
        text_lbl = tk.Label(f, text=label, bg=BG_SIDE, fg='#CBD5E1', font=('Segoe UI', 9), anchor='w'); text_lbl.pack(side='left', fill='x', expand=True, pady=8)
        def activate(e=None): self.show(key)
        def hover(e):
            if self.current != key:
                for w in (f, icon_lbl, text_lbl): w.configure(bg='#1E293B')
        def leave(e):
            if self.current != key:
                for w in (f, icon_lbl, text_lbl): w.configure(bg=BG_SIDE)
        for w in (f, icon_lbl, text_lbl): w.bind('<Button-1>', activate); w.bind('<Enter>', hover); w.bind('<Leave>', leave)
        self.nav_items[key] = {'f': f, 'icon': icon_lbl, 'text': text_lbl}

    def _nav_active(self, key):
        for k, w in self.nav_items.items():
            active = k == key; bg, fg, icon_fg = ('#334155', '#FFFFFF', '#2DD4BF') if active else (BG_SIDE, '#CBD5E1', '#94A3B8')
            for wid in (w['f'], w['icon'], w['text']): wid.configure(bg=bg)
            w['text'].configure(fg=fg, font=('Segoe UI', 9, 'bold') if active else ('Segoe UI', 9)); w['icon'].configure(fg=icon_fg)

    def show(self, key):
        if self.current == key: return
        for v in self.views.values(): v.pack_forget()
        v = self.views[key]; v.pack(fill='both', expand=True)
        if hasattr(v, 'on_show'): v.on_show()
        self.current = key; self._nav_active(key); self._update_status()

    def refresh(self):
        self._update_status()

    def submit(self, fn): self.ui_queue.put(fn)

    def _drain(self):
        try:
            while True:
                fn = self.ui_queue.get_nowait()
                try: fn()
                except Exception: pass
        except queue.Empty: pass
        self.after(80, self._drain)

    def on_job_line(self, job, line):
        if job.id in self.windows and 'log' in self.windows[job.id]:
            self.windows[job.id]['log'].append(line)
        if job.id in self.windows and 'songs' in self.windows[job.id]:
            self.windows[job.id]['songs'].refresh()
        try: self.views['jobs'].update_row(job)
        except Exception: pass

    def open_window(self, job, kind):
        if job.id in self.windows and kind in self.windows[job.id]:
            self.windows[job.id][kind].lift()
            return
        win = LogWindow(self, job) if kind == 'log' else SongsWindow(self, job)
        if job.id not in self.windows: self.windows[job.id] = {}
        self.windows[job.id][kind] = win

    def register_window(self, job_id, kind, win):
        if job_id not in self.windows: self.windows[job_id] = {}
        self.windows[job_id][kind] = win

    def unregister_window(self, job_id, kind):
        if job_id in self.windows and kind in self.windows[job_id]:
            del self.windows[job_id][kind]

    def _update_status(self):
        try:
            running = self.queue.current
            self.stat1.config(text=f'▶ {running.source} · {running.profile}' if running else 'Bereit')
            done = sum(1 for j in self.queue.jobs if j.status == 'done')
            self.stat2.config(text=f'{done}/{len(self.queue.jobs)} abgeschlossen')
        except Exception: pass

    def _on_close(self):
        if self.queue.current and not messagebox.askyesno('Beenden', 'Download läuft noch. Wirklich beenden?'): return
        self.queue.stop(); self.queue._save(); self.destroy()

def main():
    copy_self()
    if tool_installed('gamdl') and tool_installed('spotdl') and tool_installed('yt-dlp'):
        app = App(); app.protocol('WM_DELETE_WINDOW', app._on_close); app.mainloop()
    else:
        StartupWindow().mainloop()

if __name__ == '__main__':
    main()
