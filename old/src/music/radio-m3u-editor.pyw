import re
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

THEMES = [
    ("Christmas", ["christmas", "xmas", "x-mas", "weihnacht", "advent"]),
    ("Alpen", ["alpen", "alpin", "alpine", "tirol"]),
    ("Schlager", ["schlager", "volksmusik"]),
    ("Oldies", ["oldies", "oldie", "golden oldies"]),
    ("Jazz", ["jazz"]), ("Rock", ["rock"]),
    ("Pop / Hits", ["pop", "hits", "charts"]),
    ("Dance / Electronic", ["dance", "electronic", "electro", "house", "techno", "trance"]),
    ("Klassik", ["classical", "klassik", "classic"]),
    ("Country / Folk", ["country", "folk", "bluegrass"]),
    ("Lounge / Chill", ["lounge", "chill", "ambient", "relax"]),
    ("News / Info", ["news", "nachrichten", "info", "information"])
]

def norm(value):
    return "".join(c for c in (value or "").casefold() if c.isalnum())

def title_from_extinf(line):
    if not line:
        return ""
    if "," in line:
        return line.split(",", 1)[1].strip()
    match = re.search(r'tvg-name="([^"]+)"', line, re.I)
    return match.group(1).strip() if match else ""

def set_title(line, title):
    if not line:
        return f'#EXTINF:-1 tvg-name="{title}",{title}'
    if re.search(r'tvg-name="[^"]*"', line, re.I):
        line = re.sub(r'tvg-name="[^"]*"', f'tvg-name="{title}"', line, flags=re.I)
    if "," in line:
        return line.split(",", 1)[0] + "," + title
    return line + "," + title

def make_entry(lines):
    extinf = next((x for x in lines if x.upper().startswith("#EXTINF:")), "")
    url = next((x for x in lines if not x.startswith("#")), "")
    return {"lines": list(lines), "extinf": extinf, "title": title_from_extinf(extinf), "url": url, "state": "active"}

def parse_m3u(text):
    header, entries, pending, loose = [], [], None, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            if pending:
                entries.append(make_entry(pending))
            pending, loose = loose + [line], []
        elif pending is not None:
            pending.append(line)
            if not line.startswith("#"):
                entries.append(make_entry(pending))
                pending = None
        elif line.startswith("#"):
            (loose if entries else header).append(line)
        else:
            entries.append(make_entry(loose + [line]))
            loose = []
    if pending:
        entries.append(make_entry(pending))
    if not any(x.upper().startswith("#EXTM3U") for x in header):
        header.insert(0, "#EXTM3U")
    return header, entries

def url_parts(url):
    try:
        p = urlsplit(url or "")
        segments = [x for x in p.path.split("/") if x]
        filename = segments[-1] if segments else ""
        match = re.search(r"\.([a-z0-9]{2,5})$", filename, re.I)
        extension = match.group(1).lower() if match else "ohne Endung"
        path = "/" + "/".join(segments[:-1] if match else segments)
        return p.netloc.casefold() or "kein Host", path or "/", extension
    except ValueError:
        return "ungültig", "/", "unbekannt"

def stream_family_key(url):
    try:
        p = urlsplit((url or "").strip())
        path = re.sub(r"\.(mp3|aacp?|m4a|ogg|opus|flac|wav)$", "", p.path.rstrip("/"), flags=re.I)
        query = "&".join(sorted(x for x in p.query.split("&") if x and not re.match(r"^(format|type|codec)=", x, re.I)))
        return urlunsplit((p.scheme.casefold(), p.netloc.casefold(), path or "/", query, ""))
    except ValueError:
        return norm(url)

def canonical_url(url):
    try:
        p = urlsplit((url or "").strip())
        return urlunsplit((p.scheme.casefold(), p.netloc.casefold(), p.path.rstrip("/") or "/", p.query, ""))
    except ValueError:
        return (url or "").casefold()

PLAYLIST_EXTENSIONS = {"m3u", "m3u8", "pls", "asx", "xspf"}

def looks_like_playlist_url(url):
    try:
        path = urlsplit(url).path.casefold()
        return any(path.endswith("." + extension) for extension in PLAYLIST_EXTENSIONS)
    except ValueError:
        return False

def extract_playlist_urls(text, base_url):
    urls = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pls = re.match(r"File\d+\s*=\s*(.+)", line, re.I)
        if pls:
            line = pls.group(1).strip()
        xml_match = re.search(r"(?:href|src|location)\s*=\s*[\"']?([^\"'<>\s]+)", line, re.I)
        if xml_match:
            line = xml_match.group(1).strip()
        elif line.startswith("<"):
            location = re.search(r"<location>\s*([^<]+)\s*</location>", line, re.I)
            if not location:
                continue
            line = location.group(1).strip()
        candidate = urljoin(base_url, line)
        if urlsplit(candidate).scheme in {"http", "https"} and candidate not in urls:
            urls.append(candidate)
    return urls

class Manager:
    def __init__(self, root):
        self.root = root
        self.root.title("M3U Manager V4")
        self.root.geometry("1320x840")
        self.root.minsize(1050, 680)
        self.header = ["#EXTM3U"]
        self.entries = []
        self.file = None
        self.node_members = {}
        self.node_labels = {}
        self.node_kind = {}
        self.current = []
        self.custom_groups = []
        self.playlist_warnings = []
        self.resolved_playlists = 0
        self.ambiguous_urls = []
        self.preferred_node_path = None
        self.build_ui()

    def build_ui(self):
        self.build_menu()
        style = ttk.Style()
        style.configure("Treeview", rowheight=25)
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")
        ttk.Button(top, text="Öffnen", command=self.open_file).pack(side="left")
        ttk.Button(top, text="Gesamt speichern", command=self.save_all).pack(side="left", padx=5)
        ttk.Button(top, text="Playlist-URLs auflösen", command=self.resolve_playlist_urls).pack(side="left", padx=5)
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(top, text="Aktionen über Menü, Rechtsklick oder Tastatur: Entf = löschen, Leertaste = Status wechseln").pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.render_rows())
        ttk.Entry(top, textvariable=self.search, width=28).pack(side="right")
        ttk.Label(top, text="Suchen:").pack(side="right", padx=5)
        self.status = ttk.Label(self.root, text="Öffne eine M3U-Datei.", padding=(10, 0))
        self.status.pack(fill="x")
        pane = ttk.Panedwindow(self.root, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        left, right = ttk.Frame(pane), ttk.Frame(pane)
        pane.add(left, weight=1)
        pane.add(right, weight=3)
        ttk.Label(left, text="Gruppen, Mehrfachauswahl mit Strg/Umschalt").pack(anchor="w", pady=(0, 5))
        self.groups = ttk.Treeview(left, show="tree", selectmode="extended")
        self.groups.pack(side="left", fill="both", expand=True)
        group_scroll = ttk.Scrollbar(left, command=self.groups.yview)
        group_scroll.pack(side="right", fill="y")
        self.groups.configure(yscrollcommand=group_scroll.set)
        self.groups.bind("<<TreeviewSelect>>", self.select_groups)
        self.groups.bind("<Button-3>", self.group_context)
        ttk.Label(right, text="Einträge, Mehrfachauswahl mit Strg/Umschalt").pack(anchor="w", pady=(0, 5))
        columns = ("state", "title", "type", "host", "url")
        self.rows = ttk.Treeview(right, columns=columns, show="headings", selectmode="extended")
        for col, label, width in [("state", "Status", 80), ("title", "Titel", 230), ("type", "Typ", 65), ("host", "Host", 170), ("url", "URL", 440)]:
            self.rows.heading(col, text=label)
            self.rows.column(col, width=width, anchor="w")
        self.rows.pack(fill="both", expand=True)
        self.rows.bind("<<TreeviewSelect>>", self.load_editor)
        self.rows.bind("<Button-3>", self.row_context)
        self.rows.bind("<Delete>", lambda _e: self.set_state("deleted"))
        self.rows.bind("<space>", lambda _e: self.cycle_state())
        editor = ttk.LabelFrame(right, text="Einzelbearbeitung", padding=8)
        editor.pack(fill="x", pady=(8, 0))
        self.title_var, self.url_var = tk.StringVar(), tk.StringVar()
        ttk.Label(editor, text="Titel").grid(row=0, column=0, sticky="w")
        ttk.Entry(editor, textvariable=self.title_var).grid(row=0, column=1, sticky="ew", padx=5)
        ttk.Label(editor, text="URL").grid(row=1, column=0, sticky="w")
        ttk.Entry(editor, textvariable=self.url_var).grid(row=1, column=1, sticky="ew", padx=5)
        ttk.Button(editor, text="Übernehmen", command=self.apply_edit).grid(row=0, column=2, rowspan=2)
        editor.columnconfigure(1, weight=1)
        self.group_menu = tk.Menu(self.root, tearoff=False)
        self.group_menu.add_command(label="Gruppe exportieren und überspringen", command=self.export_selected_groups)
        self.group_menu.add_command(label="Aus Gesamt-Playlist überspringen", command=lambda: self.set_state("skipped", groups=True))
        self.group_menu.add_command(label="Wieder in Gesamt-Playlist aufnehmen", command=lambda: self.set_state("active", groups=True))
        self.group_menu.add_separator()
        self.group_menu.add_command(label="Ausgewählte Gruppen zusammenführen", command=self.merge_groups)
        self.group_menu.add_command(label="URL-Teil in Gruppen ersetzen", command=self.replace_url_part)
        self.row_menu = tk.Menu(self.root, tearoff=False)
        self.row_menu.add_command(label="Behalten", command=lambda: self.set_state("active"))
        self.row_menu.add_command(label="Überspringen", command=lambda: self.set_state("skipped"))
        self.row_menu.add_command(label="Löschen", command=lambda: self.set_state("deleted"))
        self.row_menu.add_separator()
        self.row_menu.add_command(label="Nur markierten Eintrag dieses Duplikats behalten", command=self.resolve_duplicate)

    def build_menu(self):
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="M3U öffnen", command=self.open_file)
        file_menu.add_command(label="Gesamt-Playlist speichern", command=self.save_all)
        file_menu.add_separator()
        file_menu.add_command(label="Original neu laden", command=self.reload)
        file_menu.add_command(label="Beenden", command=self.root.destroy)
        menu.add_cascade(label="Datei", menu=file_menu)
        selection = tk.Menu(menu, tearoff=False)
        selection.add_command(label="Behalten", command=lambda: self.set_state("active"))
        selection.add_command(label="Überspringen", command=lambda: self.set_state("skipped"))
        selection.add_command(label="Löschen", command=lambda: self.set_state("deleted"))
        selection.add_command(label="Gelöschte wiederherstellen", command=lambda: self.set_state("active"))
        menu.add_cascade(label="Auswahl", menu=selection)
        group_menu = tk.Menu(menu, tearoff=False)
        group_menu.add_command(label="Gruppen exportieren und überspringen", command=self.export_selected_groups)
        group_menu.add_command(label="Gruppen zusammenführen / EXTINF vereinheitlichen", command=self.merge_groups)
        group_menu.add_command(label="URL-Teil gruppenweise ersetzen", command=self.replace_url_part)
        group_menu.add_separator()
        group_menu.add_command(label="Enthaltene Playlist-URLs auflösen", command=self.resolve_playlist_urls)
        group_menu.add_command(label="Unklare URL manuell vervollständigen", command=self.complete_selected_url)
        menu.add_cascade(label="Gruppen", menu=group_menu)
        self.root.config(menu=menu)

    def open_file(self):
        filename = filedialog.askopenfilename(filetypes=[("M3U", "*.m3u *.m3u8"), ("Alle Dateien", "*.*")])
        if filename:
            self.file = filename
            self.load(filename)

    def reload(self):
        if self.file and messagebox.askyesno("Neu laden", "Alle ungespeicherten Änderungen verwerfen?"):
            self.load(self.file)

    def load(self, filename):
        try:
            text = Path(filename).read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            messagebox.showerror("Öffnen fehlgeschlagen", str(exc))
            return
        self.header, self.entries = parse_m3u(text)
        self.custom_groups = []
        self.playlist_warnings = []
        self.resolved_playlists = 0
        self.ambiguous_urls = []
        self.resolve_playlist_urls(show_result=False)

    def add_node(self, parent, label, indices, kind="group", opened=False):
        indices = sorted(set(indices))
        node = self.groups.insert(parent, "end", text=f"{label} ({len(indices)})", open=opened)
        self.node_members[node] = indices
        self.node_labels[node] = label
        self.node_kind[node] = kind
        return node

    def active_indices(self):
        return [i for i, e in enumerate(self.entries) if e["state"] == "active"]

    def fetch_playlist(self, url):
        request = Request(url, headers={"User-Agent": "M3U-Manager-V5/1.0", "Accept": "audio/x-mpegurl, application/vnd.apple.mpegurl, audio/x-scpls, application/xml, text/plain, */*"})
        with urlopen(request, timeout=12) as response:
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Playlist ist größer als 2 MB")
            charset = response.headers.get_content_charset() or "utf-8"
            return data.decode(charset, errors="replace")

    def playlist_candidates(self, url):
        try:
            p = urlsplit(url.strip())
        except ValueError:
            return []
        if p.scheme not in {"http", "https"} or not p.netloc:
            return []
        clean_path = p.path.rstrip("/")
        base = urlunsplit((p.scheme, p.netloc, clean_path or "/", p.query, ""))
        candidates = [url.strip()]
        if url.endswith("/"):
            candidates.append(base)
        name = clean_path.rsplit("/", 1)[-1]
        if not re.search(r"\.[a-z0-9]{2,5}$", name, re.I):
            candidates.extend(base + ext for ext in (".m3u8", ".m3u", ".pls", ".xspf", ".asx"))
            if clean_path in {"", "/"}:
                root = urlunsplit((p.scheme, p.netloc, "", "", ""))
                candidates.extend(root + suffix for suffix in ("/listen.m3u", "/listen.pls", "/stream.m3u8", "/playlist.m3u"))
        return list(dict.fromkeys(candidates))

    def resolve_one_playlist(self, start_url, allow_probe=False):
        current = start_url
        if allow_probe:
            successful = []
            for candidate in self.playlist_candidates(start_url):
                try:
                    text = self.fetch_playlist(candidate)
                    urls = extract_playlist_urls(text, candidate)
                    if urls:
                        successful.append((candidate, text, urls))
                except Exception:
                    pass
            if len(successful) == 1:
                current = successful[0][0]
            elif len(successful) > 1:
                return None, f"mehrere mögliche Playlist-URLs gefunden: {', '.join(x[0] for x in successful[:4])}"
            elif not looks_like_playlist_url(start_url):
                return None, "Dateityp unklar; vollständige Playlist-URL manuell angeben"
        visited = set()
        for _depth in range(5):
            if current in visited:
                return None, "Playlist-Schleife erkannt"
            visited.add(current)
            try:
                text = self.fetch_playlist(current)
            except Exception as exc:
                return None, f"Abruf fehlgeschlagen: {exc}"
            urls = extract_playlist_urls(text, current)
            if len(urls) == 0:
                return None, "keine Stream-URL enthalten"
            if len(urls) > 1:
                return None, f"enthält {len(urls)} URLs; nicht automatisch ersetzt"
            target = urls[0]
            if looks_like_playlist_url(target):
                current = target
                continue
            return target, None
        return None, "mehr als 5 verschachtelte Playlists"

    def resolve_playlist_urls(self, show_result=True):
        candidates = [(i, entry["url"]) for i, entry in enumerate(self.entries) if entry["state"] == "active" and (looks_like_playlist_url(entry["url"]) or not re.search(r"\.[a-z0-9]{2,5}$", urlsplit(entry["url"]).path.rstrip("/"), re.I))]
        if not candidates:
            self.rebuild()
            if show_result:
                messagebox.showinfo("Playlist-URLs", "Keine auflösbaren M3U-, M3U8-, PLS-, ASX- oder XSPF-URLs gefunden.")
            return
        warnings = []
        resolved = 0
        for index, source in candidates:
            target, warning = self.resolve_one_playlist(source, allow_probe=not looks_like_playlist_url(source))
            if target:
                self.entries[index]["url"] = target
                resolved += 1
            else:
                warnings.append(f"{self.entries[index]['title'] or source}: {warning}")
                self.ambiguous_urls.append(index)
        self.resolved_playlists += resolved
        self.playlist_warnings = warnings
        self.rebuild()
        if show_result or warnings:
            message = f"{resolved} Playlist-URL(s) auf eine einzelne Stream-URL aufgelöst.\nDuplikatgruppen wurden anschließend neu berechnet."
            if warnings:
                preview = "\n".join("• " + item for item in warnings[:12])
                rest = len(warnings) - 12
                message += f"\n\nNicht automatisch aufgelöst:\n{preview}"
                if rest > 0:
                    message += f"\n• … und {rest} weitere"
            messagebox.showwarning("Playlist-Auflösung", message) if warnings else messagebox.showinfo("Playlist-Auflösung", message)

    def node_path(self, node):
        path = []
        while node:
            path.append(self.node_labels.get(node, ""))
            node = self.groups.parent(node)
        return tuple(reversed(path))

    def choose_navigation_target(self, old_path):
        nodes = []
        def walk(parent=""):
            for node in self.groups.get_children(parent):
                nodes.append(node)
                walk(node)
        walk()
        if not nodes:
            return None
        exact = next((n for n in nodes if self.node_path(n) == old_path), None)
        if exact:
            return exact
        for length in range(len(old_path) - 1, 0, -1):
            parent_path = old_path[:length]
            children = [n for n in nodes if self.node_path(n)[:-1] == parent_path]
            if children:
                return children[0]
            parent = next((n for n in nodes if self.node_path(n) == parent_path), None)
            if parent:
                return parent
        return nodes[0]

    def complete_selected_url(self):
        indices = self.selected_entries()
        if len(indices) != 1:
            messagebox.showinfo("URL vervollständigen", "Genau einen Eintrag auswählen.")
            return
        i = indices[0]
        current = self.entries[i]["url"]
        value = simpledialog.askstring("Vollständige URL", "Vollständige Stream- oder Playlist-URL eingeben:", initialvalue=current, parent=self.root)
        if not value:
            return
        value = value.strip().replace("\\", "/")
        if value.endswith("/") and messagebox.askyesno("Abschließenden Slash entfernen", "Soll der abschließende / entfernt werden?"):
            value = value.rstrip("/")
        self.entries[i]["url"] = value
        self.resolve_playlist_urls(show_result=True)

    def rebuild(self):
        selected_nodes = list(self.groups.selection()) if self.node_labels else []
        old_path = self.node_path(selected_nodes[0]) if len(selected_nodes) == 1 else None
        selected_labels = {self.node_labels.get(x) for x in selected_nodes}
        self.groups.delete(*self.groups.get_children())
        self.node_members, self.node_labels, self.node_kind = {}, {}, {}
        active = self.active_indices()
        self.add_node("", "Aktive Gesamt-Playlist", active, "root", True)
        skipped = [i for i, e in enumerate(self.entries) if e["state"] == "skipped"]
        deleted = [i for i, e in enumerate(self.entries) if e["state"] == "deleted"]
        self.add_node("", "Übersprungen", skipped, "special")
        self.add_node("", "Papierkorb", deleted, "special")
        unclear = [i for i in dict.fromkeys(self.ambiguous_urls) if i in active]
        if unclear:
            self.add_node("", "Unklare URLs - bitte vervollständigen", unclear, "special", True)
        duplicate_root = self.add_node("", "Duplikate", active, "root", True)
        for field, label, key_fn in [
            ("title", "Gleicher Titel", lambda e: norm(e["title"])),
            ("url", "Gleiche URL", lambda e: canonical_url(e["url"])),
            ("url", "Nur Dateityp unterschiedlich (z. B. MP3/AAC)", lambda e: stream_family_key(e["url"]))
        ]:
            buckets = {}
            for i in active:
                key = key_fn(self.entries[i])
                if key:
                    buckets.setdefault(key, []).append(i)
            matches = [i for values in buckets.values() if len(values) > 1 for i in values]
            parent = self.add_node(duplicate_root, label, matches, "root")
            for values in buckets.values():
                if len(values) > 1:
                    self.add_node(parent, self.entries[values[0]][field], values, "duplicate")
        theme_root = self.add_node("", "Themen", active, "root", True)
        for label, terms in THEMES:
            values = [i for i in active if any(term in (self.entries[i]["extinf"] + " " + self.entries[i]["title"]).casefold() for term in terms)]
            if values:
                self.add_node(theme_root, label, values, "theme")
        for label, values in self.custom_groups:
            values = [i for i in values if self.entries[i]["state"] == "active"]
            if values:
                self.add_node(theme_root, label, values, "theme")
        format_root = self.add_node("", "Dateityp / Host / Pfad", active, "root")
        formats = {}
        for i in active:
            host, path, extension = url_parts(self.entries[i]["url"])
            formats.setdefault(extension, {}).setdefault(host, {}).setdefault(path, []).append(i)
        for extension, hosts in sorted(formats.items()):
            ext_node = self.add_node(format_root, extension, [i for paths in hosts.values() for values in paths.values() for i in values])
            for host, paths in sorted(hosts.items()):
                host_node = self.add_node(ext_node, host, [i for values in paths.values() for i in values])
                for path, values in sorted(paths.items()):
                    self.add_node(host_node, path, values)
        restore = [node for node, label in self.node_labels.items() if label in selected_labels]
        selection = restore
        if old_path and not selection:
            target = self.choose_navigation_target(old_path)
            selection = [target] if target else []
        if not selection and self.groups.get_children():
            selection = [self.groups.get_children()[0]]
        if selection:
            self.groups.selection_set(selection)
            self.groups.see(selection[0])
        self.select_groups()

    def select_groups(self, _event=None):
        indices = set()
        for node in self.groups.selection():
            indices.update(self.node_members.get(node, []))
        self.current = sorted(indices)
        self.render_rows()

    def render_rows(self):
        self.rows.delete(*self.rows.get_children())
        query = norm(self.search.get())
        for i in self.current:
            entry = self.entries[i]
            if query and query not in norm(entry["title"] + entry["url"] + entry["extinf"]):
                continue
            host, _path, extension = url_parts(entry["url"])
            label = {"active": "Aktiv", "skipped": "Übersprungen", "deleted": "Gelöscht"}[entry["state"]]
            self.rows.insert("", "end", iid=str(i), values=(label, entry["title"], extension, host, entry["url"]))
        self.update_status()

    def selected_entries(self, groups=False):
        if groups:
            result = set()
            for node in self.groups.selection():
                result.update(self.node_members.get(node, []))
            return sorted(result)
        selection = self.rows.selection()
        return [int(x) for x in selection] if selection else list(self.current)

    def set_state(self, state, groups=False):
        indices = self.selected_entries(groups)
        if not indices:
            return
        if state == "deleted" and not messagebox.askyesno("Löschen", f"{len(indices)} Einträge in den Papierkorb verschieben?"):
            return
        for i in indices:
            self.entries[i]["state"] = state
        self.rebuild()

    def cycle_state(self):
        indices = self.selected_entries()
        for i in indices:
            self.entries[i]["state"] = "skipped" if self.entries[i]["state"] == "active" else "active"
        self.rebuild()

    def group_context(self, event):
        node = self.groups.identify_row(event.y)
        if node and node not in self.groups.selection():
            self.groups.selection_set(node)
        self.group_menu.tk_popup(event.x_root, event.y_root)

    def row_context(self, event):
        row = self.rows.identify_row(event.y)
        if row and row not in self.rows.selection():
            self.rows.selection_set(row)
        self.row_menu.tk_popup(event.x_root, event.y_root)

    def load_editor(self, _event=None):
        selection = self.rows.selection()
        if len(selection) == 1:
            entry = self.entries[int(selection[0])]
            self.title_var.set(entry["title"])
            self.url_var.set(entry["url"])

    def apply_edit(self):
        selection = self.rows.selection()
        if len(selection) != 1:
            messagebox.showinfo("Einzelauswahl", "Genau einen Eintrag markieren.")
            return
        entry = self.entries[int(selection[0])]
        entry["title"] = self.title_var.get().strip()
        entry["url"] = self.url_var.get().strip()
        entry["extinf"] = set_title(entry["extinf"], entry["title"])
        self.rebuild()

    def resolve_duplicate(self):
        group_selection = self.groups.selection()
        row_selection = self.rows.selection()
        if len(group_selection) != 1 or self.node_kind.get(group_selection[0]) != "duplicate" or len(row_selection) != 1:
            messagebox.showinfo("Duplikat", "Eine konkrete Duplikatgruppe und darin genau einen Eintrag auswählen.")
            return
        keep = int(row_selection[0])
        for i in self.node_members[group_selection[0]]:
            self.entries[i]["state"] = "active" if i == keep else "deleted"
        self.rebuild()

    def export_selected_groups(self):
        indices = self.selected_entries(groups=True)
        if not indices:
            messagebox.showinfo("Gruppenwahl", "Mindestens eine Gruppe auswählen.")
            return
        filename = filedialog.asksaveasfilename(defaultextension=".m3u", initialfile="gruppe-export.m3u", filetypes=[("M3U", "*.m3u")])
        if not filename:
            return
        if self.write_playlist(filename, indices):
            for i in indices:
                if self.entries[i]["state"] == "active":
                    self.entries[i]["state"] = "skipped"
            self.rebuild()
            messagebox.showinfo("Exportiert", f"{len(indices)} Einträge exportiert und aus der Gesamt-Playlist übersprungen.")

    def merge_groups(self):
        nodes = list(self.groups.selection())
        if len(nodes) < 2:
            messagebox.showinfo("Gruppen zusammenführen", "Mindestens zwei Gruppen mit Strg oder Umschalt auswählen.")
            return
        indices = self.selected_entries(groups=True)
        labels = [self.node_labels[n] for n in nodes]
        target = simpledialog.askstring("Gruppen zusammenführen", "Gemeinsamer Begriff für EXTINF und Titel:", initialvalue=labels[0], parent=self.root)
        if not target:
            return
        source_default = ", ".join(dict.fromkeys(term for label in labels for term in re.findall(r"[A-Za-zÄÖÜäöüß-]+", label) if len(term) > 2))
        sources = simpledialog.askstring("Begriffe ersetzen", "Diese Begriffe ersetzen, mit Komma getrennt:", initialvalue=source_default, parent=self.root)
        if sources is None:
            return
        terms = [x.strip() for x in sources.split(",") if x.strip()]
        changed = 0
        for i in indices:
            entry = self.entries[i]
            old_title, old_extinf = entry["title"], entry["extinf"]
            for term in terms:
                entry["title"] = re.sub(re.escape(term), target, entry["title"], flags=re.I)
                entry["extinf"] = re.sub(re.escape(term), target, entry["extinf"], flags=re.I)
            entry["extinf"] = set_title(entry["extinf"], entry["title"])
            changed += (entry["title"] != old_title or entry["extinf"] != old_extinf)
        self.custom_groups.append((target, indices))
        self.rebuild()
        messagebox.showinfo("Zusammengeführt", f"Neue Gruppe „{target}“ mit {len(indices)} Einträgen. {changed} Einträge textlich geändert.")

    def replace_url_part(self):
        indices = self.selected_entries(groups=True)
        if not indices:
            return
        old = simpledialog.askstring("URL ersetzen", "Vorhandener URL-Teil:", parent=self.root)
        if not old:
            return
        new = simpledialog.askstring("URL ersetzen", "Neuer URL-Teil:", parent=self.root)
        if new is None:
            return
        hits = [i for i in indices if old in self.entries[i]["url"]]
        if not hits:
            messagebox.showinfo("Keine Treffer", "Der URL-Teil wurde in den ausgewählten Gruppen nicht gefunden.")
            return
        if messagebox.askyesno("URL ändern", f"URL-Teil in {len(hits)} Einträgen ersetzen? Dies konvertiert keine Audiodaten."):
            for i in hits:
                self.entries[i]["url"] = self.entries[i]["url"].replace(old, new)
            self.rebuild()

    def output_lines(self, indices):
        output = list(self.header)
        for i in indices:
            entry = self.entries[i]
            lines = list(entry["lines"])
            extinf_done = url_done = False
            for position, line in enumerate(lines):
                if line.upper().startswith("#EXTINF:"):
                    lines[position], extinf_done = entry["extinf"], True
                elif not line.startswith("#") and not url_done:
                    lines[position], url_done = entry["url"], True
            if not extinf_done:
                lines.insert(0, entry["extinf"])
            if not url_done:
                lines.append(entry["url"])
            output.extend(lines)
        return output

    def write_playlist(self, filename, indices):
        try:
            Path(filename).write_text("\n".join(self.output_lines(indices)) + "\n", encoding="utf-8")
            return True
        except OSError as exc:
            messagebox.showerror("Speichern fehlgeschlagen", str(exc))
            return False

    def save_all(self):
        indices = self.active_indices()
        if not indices:
            messagebox.showinfo("Leer", "Die aktive Gesamt-Playlist enthält keine Einträge.")
            return
        filename = filedialog.asksaveasfilename(defaultextension=".m3u", initialfile="playlist-bereinigt-v4.m3u", filetypes=[("M3U", "*.m3u")])
        if filename and self.write_playlist(filename, indices):
            messagebox.showinfo("Gespeichert", f"{len(indices)} aktive Einträge gespeichert. Übersprungene und gelöschte Einträge sind nicht enthalten.")

    def update_status(self):
        counts = {state: sum(e["state"] == state for e in self.entries) for state in ("active", "skipped", "deleted")}
        self.status.config(text=f"Aktiv: {counts['active']} | Übersprungen: {counts['skipped']} | Papierkorb: {counts['deleted']} | Aufgelöste Playlists: {self.resolved_playlists} | Hinweise: {len(self.playlist_warnings)} | Ansicht: {len(self.current)}")

if __name__ == "__main__":
    root = tk.Tk()
    Manager(root)
    root.mainloop()
