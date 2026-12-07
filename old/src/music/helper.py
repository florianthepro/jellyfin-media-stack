#!/usr/bin/env python3
"""
gamdl / spotdl Re-Download Helper  (v4)
=======================================

Key-Features:
  • Erkennt automatisch gamdl vs. spotdl aus dem Log
  • Setzt das Tool-Dropdown automatisch auf die erkannte Quelle
  • Bei gamdl: löst die Apple-Music-URL automatisch via iTunes-Search-API auf
    → Command ist sofort fertig, kein Platzhalter mehr
  • Bei spotdl: `spotdl "Artist - Title"` funktioniert direkt
  • Fehlgeschlagene Songs werden standardmäßig angezeigt
  • Wenn URL-Auflösung scheitert: spotdl-Fallback, damit immer ein
    copy-paste-barer Befehl da ist
"""

import re
import csv
import sys
import os
import json
import subprocess
import traceback
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import quote_plus
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import ttk, filedialog, messagebox


# ============================================================
#  Konstanten
# ============================================================

STATUS_SYMBOLS = '✓↷✗⇣⇡⇄⟳'
ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')
PENDING = '⏳ URL wird gesucht...'


def strip_ansi(text):
    return ANSI_ESCAPE.sub('', text)


# ============================================================
#  Quellen-Erkennung
# ============================================================

def detect_source(text):
    t = strip_ansi(text).lower()
    g, s = 0, 0
    if re.search(r'gamdl\s+\d+\.\d+', t):      g += 10
    if 'authenticated' in t:                    g += 5
    if 'skipped →' in t or 'downloaded →' in t: g += 8
    if 'finished:' in t and ('skipped' in t or 'downloaded' in t): g += 5
    if 'gamdlapiresponseerror' in t:            g += 5
    if re.search(r'\bspotdl\b', t):             s += 6
    if re.search(r'downloaded\s+"', t):         s += 8
    if re.search(r'\bskipping\b', t) or re.search(r'\bskipped\s+"', t): s += 5
    if 'lookuperror' in t or 'no results found' in t: s += 4
    if 'found ' in t and 'song' in t:           s += 3
    if s > g:   return 'spotdl'
    if g > s:   return 'gamdl'
    return 'gamdl' if any(c in text for c in STATUS_SYMBOLS) else 'spotdl'


# ============================================================
#  Parser
# ============================================================

SUMMARY_PREFIXES = (
    'Finished:', 'Errors (', 'Exception traceback', 'Traceback (',
    'Gamdl ', 'Authenticated', 'Discovered', 'Warnings (', 'PS ', '> ',
)


def _unwrap_lines(text):
    out, cur = [], ''
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            if cur:
                out.append(cur); cur = ''
            continue
        if any(s.startswith(p) for p in SUMMARY_PREFIXES):
            if cur:
                out.append(cur); cur = ''
            out.append(s); continue
        if s and s[0] in STATUS_SYMBOLS and (len(s) == 1 or s[1].isspace()):
            if cur:
                out.append(cur)
            cur = s
        else:
            cur = (cur + ' ' + s) if cur else s
    if cur:
        out.append(cur)
    return out


def _artist_album_from_path(path):
    try:
        parts = list(Path(path).parts)
        try:
            idx = parts.index('gamdl')
        except ValueError:
            return '', ''
        artist = parts[idx + 1] if idx + 1 < len(parts) else ''
        album = parts[idx + 2] if idx + 2 < len(parts) - 1 else ''
        return artist, album
    except Exception:
        return '', ''


def parse_gamdl(text):
    text = strip_ansi(text)
    if 'Exception tracebacks' in text:
        text = text.split('Exception tracebacks', 1)[0]
    if 'Traceback (most recent call last):' in text:
        text = text.split('Traceback (most recent call last):', 1)[0]

    main, errors_sec = text, ''
    if 'Errors (' in main:
        a, b = main.split('Errors (', 1)
        main, errors_sec = a, 'Errors (' + b

    items = []
    for line in _unwrap_lines(main):
        m = re.match(
            r'^[✓↷⇣⇡⇄⟳]\s+(.+?):\s*'
            r'(downloaded|skipped|overwritten|moved)\s*→\s*(.+)$',
            line, re.IGNORECASE)
        if m:
            title = m.group(1).strip()
            status = m.group(2).strip().lower()
            path = m.group(3).strip()
            artist, album = _artist_album_from_path(path)
            items.append(dict(status=status, title=title, artist=artist,
                              album=album, path=path, error='', raw=line,
                              resolved_url='', resolving=False))
            continue
        m = re.match(r'^[✗]\s+(.+?):\s*(.+)$', line)
        if m:
            items.append(dict(status='failed', title=m.group(1).strip(),
                              artist='', album='', path='',
                              error=m.group(2).strip(), raw=line,
                              resolved_url='', resolving=False))

    for raw in errors_sec.splitlines():
        s = raw.strip()
        m = re.match(r'^[✗]\s+(.+?):\s*(.+)$', s)
        if m:
            items.append(dict(status='failed', title=m.group(1).strip(),
                              artist='', album='', path='',
                              error=m.group(2).strip(), raw=s,
                              resolved_url='', resolving=False))
    return items


_SPOT_PATTERNS = [
    (re.compile(r'\bdownloaded\s+"([^"]+)"(?:\s+by\s+(.+?))?(?:\s*$|\s*[.,])', re.I), 'downloaded'),
    (re.compile(r"\bdownloaded\s+'([^']+)'(?:\s+by\s+(.+?))?(?:\s*$|\s*[.,])", re.I), 'downloaded'),
    (re.compile(r'\bskipp?(?:ing|ed)\s+"([^"]+)"(?:\s+by\s+(.+?))?(?:\s*$|\s*[.,])', re.I), 'skipped'),
    (re.compile(r"\bskipp?(?:ing|ed)\s+'([^']+)'(?:\s+by\s+(.+?))?(?:\s*$|\s*[.,])", re.I), 'skipped'),
]


def parse_spotdl(text):
    text = strip_ansi(text)
    items, seen = [], set()
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        for pat, status in _SPOT_PATTERNS:
            m = pat.search(s)
            if not m:
                continue
            title = m.group(1).strip()
            artist = (m.group(2) or '').strip()
            if not title or title.lower() in ('songs', 'song', 'track'):
                continue
            key = (title.lower(), artist.lower(), status)
            if key in seen:
                continue
            seen.add(key)
            items.append(dict(status=status, title=title, artist=artist,
                              album='', path='', error='', raw=s,
                              resolved_url='', resolving=False))
            break
    for raw in text.splitlines():
        s = raw.strip()
        m = re.search(r'(?:ERROR|Error)\s*[:：]\s*(.+)$', s)
        if m and not any(i['raw'] == s for i in items):
            items.append(dict(status='failed', title=s[:80], artist='',
                              album='', path='', error=m.group(1).strip(),
                              raw=s, resolved_url='', resolving=False))
    return items


# ============================================================
#  iTunes-Search-API (öffentlich, kein Key)
# ============================================================

def itunes_resolve(artist, title):
    """Liefert Apple-Music-Song-URL via iTunes Search API."""
    q = ' '.join(filter(None, [artist, title])).strip()
    if not q:
        return None
    try:
        url = (f'https://itunes.apple.com/search'
               f'?term={quote_plus(q)}&entity=song&limit=5')
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode('utf-8'))
        results = data.get('results', [])
        if not results:
            return None

        title_l = (title or '').lower().strip()
        artist_l = (artist or '').lower().strip()

        best = None
        best_score = -1
        for r in results:
            tv_url = r.get('trackViewUrl')
            if not tv_url:
                continue
            tn = (r.get('trackName') or '').lower()
            an = (r.get('artistName') or '').lower()
            score = 0
            if title_l and (title_l in tn or tn in title_l):
                score += 2
            if artist_l and (artist_l in an or an in artist_l):
                score += 4
            if score > best_score:
                best_score = score
                best = tv_url

        if best and best_score >= 2:
            return best
        # Fallback: erster Treffer mit URL
        for r in results:
            if r.get('trackViewUrl'):
                return r['trackViewUrl']
    except Exception:
        return None
    return None


# ============================================================
#  Commands
# ============================================================

def _query(item):
    a = (item.get('artist') or '').strip()
    t = (item.get('title') or '').strip()
    return f'{a} - {t}' if (a and t) else (t or a)


def make_search_urls(item):
    q = _query(item)
    if not q:
        return {}
    qq = quote_plus(q)
    return {
        'Apple Music':   f'https://music.apple.com/us/search?term={qq}',
        'Spotify':       f'https://open.spotify.com/search/{qq}',
        'YouTube Music': f'https://music.youtube.com/search?q={qq}',
    }


# ============================================================
#  GUI
# ============================================================

class App:
    def __init__(self, root):
        self.root = root
        root.title('gamdl / spotdl Re-Download Helper  v4')
        root.geometry('1320x860')
        root.minsize(900, 560)

        self.items = []
        self.filtered_items = []
        self.source = 'gamdl'
        self.sort_col = None
        self.sort_reverse = False
        self.command_tool = tk.StringVar(value='spotdl')
        self._last_url = ''
        self._executor = None

        if sys.platform == 'win32':
            self.ui_font    = ('Segoe UI', 9)
            self.mono_font  = ('Consolas', 9)
            self.bold_font  = ('Segoe UI', 9, 'bold')
            self.title_font = ('Segoe UI', 13, 'bold')
            self.meta_font  = ('Segoe UI', 9)
            self.header_font = ('Segoe UI', 15, 'bold')
        else:
            self.ui_font    = ('Helvetica', 10)
            self.mono_font  = ('Courier', 10)
            self.bold_font  = ('Helvetica', 10, 'bold')
            self.title_font = ('Helvetica', 14, 'bold')
            self.meta_font  = ('Helvetica', 10)
            self.header_font = ('Helvetica', 16, 'bold')

        self._setup_style()
        self._build_ui()
        self._bind_shortcuts()

    def _setup_style(self):
        style = ttk.Style()
        for pref in ('clam', 'vista', 'winnative', 'alt', 'default'):
            try:
                if pref in style.theme_names():
                    style.theme_use(pref)
                    break
            except tk.TclError:
                continue
        style.configure('.', font=self.ui_font)
        style.configure('TButton',   font=self.ui_font, padding=(10, 5))
        style.configure('TCombobox', font=self.ui_font, padding=4)
        style.configure('TEntry',    font=self.ui_font, padding=5)
        style.configure('Treeview',  font=self.ui_font, rowheight=26,
                        background='#ffffff', fieldbackground='#ffffff')
        style.configure('Treeview.Heading',
                        font=self.bold_font, padding=(6, 6),
                        background='#e8eaed')
        style.map('Treeview.Heading', background=[('active', '#d0d3d9')])
        style.configure('Summary.TLabel', font=self.bold_font)
        style.configure('Title.TLabel',   font=self.title_font)
        style.configure('Header.TLabel',  font=self.header_font)
        style.configure('Meta.TLabel',    font=self.meta_font, foreground='#555')
        style.configure('Error.TLabel',   font=self.ui_font, foreground='#c0392b')
        style.configure('Info.TLabel',    font=self.meta_font, foreground='#666')
        style.configure('Accent.TButton', font=self.bold_font, padding=(12, 6))
        style.configure('FailOnly.TButton', font=self.bold_font, padding=(12, 6))

    def _build_ui(self):
        header = ttk.Frame(self.root, padding=(16, 12, 16, 4))
        header.pack(fill='x')
        ttk.Label(header, text='🎵 gamdl / spotdl Re-Download Helper',
                  style='Header.TLabel').pack(side='left')
        ttk.Label(header, text='Log einfügen → fertigen Befehl kopieren',
                  style='Meta.TLabel').pack(side='left', padx=(14, 0))

        tb = ttk.Frame(self.root, padding=(16, 4, 16, 8))
        tb.pack(fill='x')

        ttk.Button(tb, text='📁 Datei laden',
                   command=self.load_file).pack(side='left', padx=(0, 4))
        ttk.Button(tb, text='📋 Aus Clipboard',
                   command=self.load_clipboard).pack(side='left', padx=(0, 4))
        ttk.Button(tb, text='🗑 Leeren',
                   command=self.clear).pack(side='left', padx=(0, 4))

        ttk.Separator(tb, orient='vertical').pack(side='left', fill='y', padx=10)

        self.fail_btn = ttk.Button(
            tb, text='✗ Nur Fehlgeschlagene', style='FailOnly.TButton',
            command=self.show_failed_only)
        self.fail_btn.pack(side='left', padx=(0, 8))

        ttk.Label(tb, text='Alle:').pack(side='left')
        self.status_var = tk.StringVar(value='failed')
        cb_st = ttk.Combobox(tb, textvariable=self.status_var,
                             values=['Alle', 'failed', 'downloaded', 'skipped'],
                             width=11, state='readonly')
        cb_st.pack(side='left', padx=(4, 10))
        cb_st.bind('<<ComboboxSelected>>', lambda e: self.apply_filter())

        ttk.Label(tb, text='Suche:').pack(side='left')
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(tb, textvariable=self.search_var, width=24)
        self.search_entry.pack(side='left', padx=(4, 0))
        self.search_entry.bind('<KeyRelease>', lambda e: self.apply_filter())

        ttk.Button(tb, text='💾 CSV',
                   command=self.export_csv).pack(side='right', padx=(4, 0))
        ttk.Button(tb, text='📋 Alle Commands',
                   command=self.copy_all_commands).pack(side='right', padx=(4, 0))

        ttk.Label(tb, text='Tool:').pack(side='right', padx=(10, 4))
        self.tool_cb = ttk.Combobox(tb, textvariable=self.command_tool,
                                    values=['spotdl', 'gamdl'],
                                    width=8, state='readonly')
        self.tool_cb.pack(side='right')
        self.tool_cb.bind('<<ComboboxSelected>>',
                          lambda e: self._on_tool_change())

        sum_frame = ttk.Frame(self.root, padding=(16, 0, 16, 6))
        sum_frame.pack(fill='x')
        self.summary_label = ttk.Label(sum_frame, text='Bereit.',
                                       style='Summary.TLabel')
        self.summary_label.pack(side='left')
        self.source_label = ttk.Label(sum_frame, text='', style='Meta.TLabel')
        self.source_label.pack(side='right')

        paned = ttk.PanedWindow(self.root, orient='vertical')
        paned.pack(fill='both', expand=True, padx=16, pady=(0, 16))

        tf = ttk.Frame(paned)
        paned.add(tf, weight=4)

        cols = ('status', 'title', 'artist', 'album', 'error', 'command')
        self.tree = ttk.Treeview(tf, columns=cols, show='headings',
                                 selectmode='extended')
        self._col_heads = {'status': 'Status', 'title': 'Titel',
                           'artist': 'Künstler', 'album': 'Album',
                           'error': 'Fehler', 'command': 'Command (fertig)'}
        widths = {'status': 85, 'title': 220, 'artist': 130,
                  'album': 130, 'error': 200, 'command': 500}
        for c in cols:
            self.tree.heading(c, text=self._col_heads[c],
                              command=lambda col=c: self.sort_by(col))
            self.tree.column(c, width=widths[c], anchor='w',
                             stretch=(c in ('title', 'error', 'command')))

        self.tree.tag_configure('downloaded', background='#e8f5e9')
        self.tree.tag_configure('skipped',    background='#fff8e1')
        self.tree.tag_configure('failed',     background='#fdecea')

        vsb = ttk.Scrollbar(tf, orient='vertical',   command=self.tree.yview)
        hsb = ttk.Scrollbar(tf, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        vsb.grid(row=0, column=1, sticky='ns')
        hsb.grid(row=1, column=0, sticky='ew')
        tf.rowconfigure(0, weight=1)
        tf.columnconfigure(0, weight=1)

        self.tree.bind('<<TreeviewSelect>>', lambda e: self._on_select())
        self.tree.bind('<Button-3>', self._show_context_menu)
        self.tree.bind('<Double-1>', lambda e: self._copy_selected_command())
        self.tree.bind('<Return>',   lambda e: self._copy_selected_command())

        det = ttk.Frame(paned, padding=(16, 12))
        paned.add(det, weight=1)

        self.detail_title = ttk.Label(det, text='Kein Song ausgewählt',
                                      style='Title.TLabel')
        self.detail_title.pack(anchor='w')
        self.detail_meta = ttk.Label(det, text='', style='Meta.TLabel')
        self.detail_meta.pack(anchor='w', pady=(2, 8))

        cf = ttk.Frame(det)
        cf.pack(fill='x', pady=(0, 4))
        ttk.Label(cf, text='Command:', style='Summary.TLabel').pack(side='left')
        self.cmd_entry = ttk.Entry(cf, font=self.mono_font)
        self.cmd_entry.pack(side='left', fill='x', expand=True, padx=(8, 8))
        ttk.Button(cf, text='📋 Kopieren', style='Accent.TButton',
                   command=self._copy_selected_command).pack(side='left')

        uf = ttk.Frame(det)
        uf.pack(fill='x', pady=(4, 8))
        ttk.Label(uf, text='URL (optional):',
                  style='Meta.TLabel').pack(side='left')
        self.url_entry = ttk.Entry(uf, font=self.mono_font, width=80)
        self.url_entry.pack(side='left', fill='x', expand=True, padx=(6, 6))
        ttk.Button(uf, text='Einfügen', command=self._paste_url).pack(side='left')
        ttk.Button(uf, text='Übernehmen', command=self._apply_url).pack(side='left', padx=(4, 0))

        self.info_label = ttk.Label(det, text='', style='Info.TLabel',
                                    wraplength=1200, justify='left')
        self.info_label.pack(anchor='w', pady=(0, 8))

        uf2 = ttk.Frame(det)
        uf2.pack(fill='x')
        ttk.Label(uf2, text='Suche:',
                  style='Summary.TLabel').pack(side='left', padx=(0, 8))
        for name in ('Apple Music', 'Spotify', 'YouTube Music'):
            ttk.Button(uf2, text=f'🌐 {name}',
                       command=lambda n=name: self._open_search(n)
                       ).pack(side='left', padx=(0, 4))
        ttk.Button(uf2, text='📁 Ordner',
                   command=self._open_folder).pack(side='left', padx=(16, 0))
        ttk.Button(uf2, text='📋 Pfad',
                   command=self._copy_path).pack(side='left', padx=(4, 0))

        self.error_label = ttk.Label(det, text='', style='Error.TLabel',
                                     wraplength=1200, justify='left')
        self.error_label.pack(anchor='w', pady=(8, 0))

    def _bind_shortcuts(self):
        self.root.bind('<Control-o>', lambda e: self.load_file())
        self.root.bind('<Control-v>', lambda e: self.load_clipboard())
        self.root.bind('<Control-c>', lambda e: self._copy_selected_command())
        self.root.bind('<Control-f>', lambda e: self.search_entry.focus_set())
        self.root.bind('<Control-e>', lambda e: self.export_csv())

    # ---------- Laden ----------

    def load_file(self):
        p = filedialog.askopenfilename(
            title='Terminal-Output wählen',
            filetypes=[('Text/Log', '*.txt *.log'), ('Alle', '*.*')])
        if not p:
            return
        try:
            text = Path(p).read_text(encoding='utf-8', errors='replace')
        except Exception as e:
            messagebox.showerror('Fehler', f'Datei nicht lesbar:\n{e}')
            return
        self._parse(text)

    def load_clipboard(self):
        try:
            text = self.root.clipboard_get()
        except Exception as e:
            messagebox.showerror('Fehler', f'Clipboard leer:\n{e}')
            return
        if not text or not text.strip():
            messagebox.showinfo('Info', 'Clipboard ist leer.')
            return
        self._parse(text)

    def clear(self):
        self.items = []
        self.filtered_items = []
        self.apply_filter()

    def _parse(self, text):
        try:
            self.source = detect_source(text)
            parser = parse_gamdl if self.source == 'gamdl' else parse_spotdl
            self.items = parser(text)
        except Exception as e:
            messagebox.showerror('Parse-Fehler',
                                 f'Output konnte nicht verarbeitet werden:\n{e}')
            return

        # Tool automatisch auf erkannte Quelle setzen
        self.command_tool.set(self.source)
        self.sort_col, self.sort_reverse = None, False

        failed = sum(1 for i in self.items if i['status'] == 'failed')
        if failed > 0:
            self.status_var.set('failed')
        else:
            self.status_var.set('Alle')

        self.apply_filter()

        if not self.items:
            messagebox.showinfo(
                'Kein Ergebnis',
                'Keine Einträge erkannt. Ist der Output wirklich von '
                'gamdl oder spotdl?')
            return

        # URL-Auflösung für gamdl-Failures starten
        if self.source == 'gamdl':
            self._start_resolution()

    # ---------- Auflösung ----------

    def _start_resolution(self):
        targets = [it for it in self.items
                   if it['status'] == 'failed'
                   and not it.get('resolved_url')
                   and not it.get('resolving')]
        if not targets:
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=4)
        for it in targets:
            it['resolving'] = True
            self._executor.submit(self._resolve_worker, it)
        self.apply_filter()

    def _resolve_worker(self, item):
        url = itunes_resolve(item.get('artist', ''), item.get('title', ''))
        def update():
            item['resolving'] = False
            item['resolved_url'] = url or ''
            self._update_row(item)
            self._update_resolution_status()
        try:
            self.root.after(0, update)
        except Exception:
            pass

    def _update_row(self, item):
        for i, fit in enumerate(self.filtered_items):
            if fit is item:
                iid = str(i)
                if self.tree.exists(iid):
                    try:
                        self.tree.set(iid, 'command',
                                      self._display_command(item))
                    except tk.TclError:
                        pass
                break

    def _update_resolution_status(self):
        pending = sum(1 for it in self.items if it.get('resolving'))
        if pending:
            self.source_label.config(
                text=f'Quelle: {self.source}   |   ⏳ {pending} URL(s) werden aufgelöst...')
        else:
            resolved = sum(1 for it in self.items if it.get('resolved_url'))
            unresolved = sum(1 for it in self.items
                             if it['status'] == 'failed'
                             and not it.get('resolved_url')
                             and not it.get('resolving'))
            if resolved or unresolved:
                self.source_label.config(
                    text=f'Quelle: {self.source}   |   ✓ {resolved} URL(s) aufgelöst'
                         + (f', ⚠ {unresolved} ohne URL (spotdl-Fallback)' if unresolved else ''))
            else:
                self.source_label.config(text=f'Quelle: {self.source}')

    def _on_tool_change(self):
        if self.command_tool.get() == 'gamdl':
            self._start_resolution()
        self.apply_filter()
        self._update_command_field()

    # ---------- Filter / Sort ----------

    def apply_filter(self):
        status_f = self.status_var.get()
        q = self.search_var.get().lower().strip()
        out = []
        for it in self.items:
            if status_f != 'Alle' and it['status'] != status_f:
                continue
            if q:
                hay = ' '.join([it.get('title', ''),
                                it.get('artist', ''),
                                it.get('album', ''),
                                it.get('error', '')]).lower()
                if q not in hay:
                    continue
            out.append(it)
        if self.sort_col:
            out.sort(key=lambda it: (str(it.get(self.sort_col) or '')).lower(),
                     reverse=self.sort_reverse)
        self.filtered_items = out
        self._refresh()

    def show_failed_only(self):
        self.status_var.set('failed')
        self.apply_filter()

    def sort_by(self, col):
        if self.sort_col == col:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_col, self.sort_reverse = col, False
        self.apply_filter()
        for c, head in self._col_heads.items():
            mark = ''
            if c == self.sort_col:
                mark = ' ▼' if self.sort_reverse else ' ▲'
            self.tree.heading(c, text=head + mark)

    # ---------- Command ----------

    def _real_command(self, item):
        """Copy-paste-barer Command, nie ein Platzhalter."""
        tool = self.command_tool.get()
        url_override = self._last_url.strip()

        if tool == 'gamdl':
            if url_override:
                return f'gamdl rip "{url_override}"'
            resolved = item.get('resolved_url', '')
            if resolved:
                return f'gamdl rip "{resolved}"'
            # Fallback: spotdl-Suche, funktioniert direkt
            q = _query(item)
            return f'spotdl "{q}"' if q else ''

        # spotdl
        if url_override:
            return f'spotdl download "{url_override}"'
        q = _query(item)
        return f'spotdl "{q}"' if q else ''

    def _display_command(self, item):
        """Anzeige-Version, darf PENDING zeigen."""
        if self.command_tool.get() == 'gamdl' \
                and not self._last_url.strip() \
                and item.get('resolving'):
            return PENDING
        return self._real_command(item)

    def _info_text(self):
        if self.command_tool.get() == 'gamdl':
            return ('gamdl 4.x → `gamdl rip "<Apple-Music-URL>"`. '
                    'Die URL wird automatisch über die iTunes-API aufgelöst. '
                    'Wenn ein Song nicht gefunden wird, steht dort als '
                    'Fallback der passende spotdl-Befehl.')
        return ('spotdl → `spotdl "Künstler - Titel"` – funktioniert direkt '
                'ohne URL. Für mehr Präzision kannst du unten eine '
                'Spotify-URL einfügen.')

    # ---------- Refresh ----------

    def _refresh(self):
        try:
            children = self.tree.get_children()
            if children:
                self.tree.delete(*children)
        except tk.TclError:
            pass

        for idx, it in enumerate(self.filtered_items):
            tag = it.get('status') or ''
            self.tree.insert('', 'end', iid=str(idx), values=(
                it.get('status', ''),
                it.get('title', ''),
                it.get('artist', ''),
                it.get('album', ''),
                it.get('error', ''),
                self._display_command(it),
            ), tags=(tag,))

        dl = sum(1 for i in self.items if i['status'] == 'downloaded')
        sk = sum(1 for i in self.items if i['status'] == 'skipped')
        fa = sum(1 for i in self.items if i['status'] == 'failed')
        self.summary_label.config(
            text=(f'Gesamt: {len(self.items)}   |   ✓ {dl}   ↷ {sk}   ✗ {fa}'
                  f'   |   sichtbar: {len(self.filtered_items)}'))
        self._update_resolution_status()
        self.info_label.config(text=self._info_text())
        self._reset_detail()

    def _reset_detail(self):
        try:
            self.detail_title.config(text='Kein Song ausgewählt')
            self.detail_meta.config(text='')
            self.cmd_entry.delete(0, 'end')
            self.error_label.config(text='')
            self.url_entry.delete(0, 'end')
            self._last_url = ''
        except tk.TclError:
            pass

    def _selected_items(self):
        out = []
        for iid in self.tree.selection():
            try:
                idx = int(iid)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(self.filtered_items):
                out.append(self.filtered_items[idx])
        return out

    def _on_select(self):
        sel = self._selected_items()
        if not sel:
            self._reset_detail()
            return
        it = sel[0]
        title = it.get('title', '')
        artist = it.get('artist', '')
        album = it.get('album', '')
        status = (it.get('status') or '').upper()

        self.detail_title.config(text=f'🎵 {title}')
        meta = ' • '.join(filter(None, [artist, album]))
        self.detail_meta.config(text=f'[{status}]    {meta}')

        self._last_url = ''
        self.url_entry.delete(0, 'end')
        # resolved_url ins URL-Feld übernehmen, damit man sie sieht
        if it.get('resolved_url'):
            self.url_entry.insert(0, it['resolved_url'])
        self._update_command_field()

        err = it.get('error', '')
        self.error_label.config(text=f'⚠️  {err}' if err else '')
        self.info_label.config(text=self._info_text())

    def _update_command_field(self):
        sel = self._selected_items()
        if not sel:
            return
        cmd = self._display_command(sel[0])
        self.cmd_entry.delete(0, 'end')
        self.cmd_entry.insert(0, cmd)

    def _paste_url(self):
        try:
            txt = self.root.clipboard_get().strip()
        except Exception:
            return
        if txt:
            self.url_entry.delete(0, 'end')
            self.url_entry.insert(0, txt)
            self._apply_url()

    def _apply_url(self):
        self._last_url = self.url_entry.get().strip()
        self._update_command_field()
        self.info_label.config(text=self._info_text())

    # ---------- Aktionen ----------

    def _copy_selected_command(self):
        sel = self._selected_items()
        if not sel:
            return
        cmds = [self._real_command(it) for it in sel]
        cmds = [c for c in cmds if c]
        if not cmds:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append('\n'.join(cmds))
        self.summary_label.config(
            text=f'✓ {len(cmds)} Command(s) kopiert.')

    def copy_all_commands(self):
        if not self.filtered_items:
            messagebox.showinfo('Info', 'Keine Einträge in der Ansicht.')
            return
        cmds = [self._real_command(it) for it in self.filtered_items]
        cmds = [c for c in cmds if c]
        if not cmds:
            messagebox.showinfo('Info', 'Keine Commands erzeugbar.')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append('\n'.join(cmds))
        self.summary_label.config(
            text=f'✓ {len(cmds)} Commands kopiert.')

    def _open_search(self, name):
        sel = self._selected_items()
        if not sel:
            return
        url = make_search_urls(sel[0]).get(name)
        if url:
            webbrowser.open(url)

    def _open_folder(self):
        sel = self._selected_items()
        if not sel:
            return
        path = sel[0].get('path') or ''
        if not path:
            messagebox.showinfo('Info',
                                'Kein Pfad für diesen Eintrag (z. B. spotdl).')
            return
        try:
            p = Path(path)
            folder = p.parent if p.suffix else p
        except Exception:
            return
        if not folder.exists():
            messagebox.showwarning('Nicht gefunden',
                                   f'Ordner existiert nicht:\n{folder}')
            return
        try:
            if sys.platform == 'win32':
                os.startfile(str(folder))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(folder)])
            else:
                subprocess.Popen(['xdg-open', str(folder)])
        except Exception as e:
            messagebox.showerror('Fehler', str(e))

    def _copy_path(self):
        sel = self._selected_items()
        if not sel:
            return
        path = sel[0].get('path') or ''
        if not path:
            messagebox.showinfo('Info', 'Kein Pfad für diesen Eintrag.')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(path)
        self.summary_label.config(text='Pfad kopiert.')

    def _show_context_menu(self, event):
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        sel = self._selected_items()
        if not sel:
            return
        try:
            m = tk.Menu(self.root, tearoff=0)
            cmd = self._real_command(sel[0])
            if cmd:
                preview = cmd if len(cmd) < 55 else cmd[:52] + '…'
                m.add_command(label=f'📋 {preview}',
                              command=self._copy_selected_command)
            m.add_command(label='📋 Alle sichtbaren Commands kopieren',
                          command=self.copy_all_commands)
            m.add_separator()
            for name, url in make_search_urls(sel[0]).items():
                m.add_command(label=f'🌐 {name} Suche',
                              command=lambda u=url: webbrowser.open(u))
            m.add_separator()
            if sel[0].get('path'):
                m.add_command(label='📁 Im Explorer öffnen',
                              command=self._open_folder)
                m.add_command(label='📋 Pfad kopieren',
                              command=self._copy_path)
            m.tk_popup(event.x_root, event.y_root)
        except tk.TclError:
            pass

    def export_csv(self):
        if not self.filtered_items:
            messagebox.showinfo('Info', 'Keine Einträge zum Exportieren.')
            return
        p = filedialog.asksaveasfilename(
            title='CSV speichern', defaultextension='.csv',
            filetypes=[('CSV', '*.csv')])
        if not p:
            return
        try:
            with open(p, 'w', newline='', encoding='utf-8-sig') as f:
                w = csv.writer(f, delimiter=';')
                w.writerow(['Status', 'Titel', 'Künstler', 'Album',
                            'Fehler', 'Command', 'Resolved URL', 'Pfad'])
                for it in self.filtered_items:
                    w.writerow([it['status'], it['title'], it['artist'],
                                it['album'], it.get('error', ''),
                                self._real_command(it),
                                it.get('resolved_url', ''),
                                it.get('path', '')])
            self.summary_label.config(text=f'CSV gespeichert: {p}')
        except Exception as e:
            messagebox.showerror('Fehler',
                                 f'CSV konnte nicht gespeichert werden:\n{e}')


# ============================================================
#  Main
# ============================================================

def main():
    root = tk.Tk()

    def on_error(exc, val, tb):
        err_msg = ''.join(traceback.format_exception(exc, val, tb))
        print(err_msg, file=sys.stderr)
        try:
            messagebox.showerror('Unerwarteter Fehler',
                                 f'{val}\n\nDetails in der Konsole.')
        except Exception:
            pass

    root.report_callback_exception = on_error
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
