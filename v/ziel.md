# Anforderungsanalyse — Vaultune Final

## Scope
- Ein Python-Script, eine Datei (`Vaultune.py`)
- Läuft auf Debian + GNOME (inklusive gui), auch per SSH nutzbar (CLI-Modus)
- Config-Datei `vaultune.json` im selben Ordner wie das Script

## Was "lokal" bedeutet
- **Alle Playlists** sind M3U8-Dateien auf der Festplatte im `playlist_root` des Nutzers
- **Alle Songs** sind Audiodateien auf der Festplatte im `music_root` des Nutzers
- Kein Streaming, kein Server-Zugriff für lokale Funktionen — nur Files
- Jellyfin ist **optionaler Mirror**, kein Bestandteil des lokalen Kern-Workflows
- Wenn Jellyfin nicht konfiguriert → alle Jellyfin-Tasks werden übersprungen, lokaler Sync läuft vollständig durch

## Nutzer-Modell (pro User in `vaultune.json`)
Jeder User hat:
- `name` (eindeutig)
- `music_root` (Pfad, wo Songs landen)
- `playlist_root` (Pfad, wo M3U8s landen)
- `deleted_action` (`keep_as_local` | `move` | `delete`) (wenn file auß source verschwindet)
- `deleted_target` (Pfad, nur relevant bei `move`)
- `sources` (Liste von Source-Objekten)
- `jellyfin_user` (auswahl aus allen jellyfin nutzer-nur sichtbar wenn jellyfin configurirt, leer = kein Mirror, kein löschen von liedern aus jellyfin außer wenn in `deleted_action` und `deleted_target` spezifizirt)
- `last_synced_playlists` (Dict: playlist_name → Liste von Pfaden)

## Source-Typen
Jede Source hat `id`, `type`, `service`, `label`, `url`, `from_profile`, `last_tracks`.

- **`playlist`** — eine URL → eine M3U8 mit `<label>.m3u8`. Service erkannt aus URL (spotify/apple/youtube/soundcloud).
- **`profile`** — eine Profil-URL (z. B. `open.spotify.com/user/NAME`). Discovery holt alle öffentlichen Playlists, legt pro Playlist eine `playlist`-Source an (`from_profile=id`). 
- **`mediathek`** — Service-spezifische Mediathek (Spotify: `collection/tracks`, Apple: `--use-library`). Discovery holt alle öffentlichen Playlists, legt pro Playlist eine `playlist`-Source an (`from_profile=id`).

## Sync-Ablauf (was passiert bei `--sync` / Queue-Start)
1. **Profile-Discovery** — für jede `profile`-Source: HTTP GET Profilseite, alle Playlist-URLs extrahieren, Playlist-Namen via `<meta property="og:title">`, neue `playlist`-Sources anlegen (nur wenn URL noch nicht vorhanden).
2. **Source-Sync** — für jede `playlist` / `mediathek`:
   - Track-Liste holen (Spotify via `spotdl save`, YouTube/SoundCloud via `yt-dlp --flat-playlist`, Apple via `gamdl` ohne Listing → direkter Download).
   - **Removals**: Tracks die in `last_tracks` waren und nicht mehr in aktueller Liste sind → `handle_deleted_file` gemäß `deleted_action`.
   - **Missing**: Tracks in aktueller Liste die nicht im `music_root` (per Index-Match) sind → Download via Tool → Picard-Naming → `music_root`.
   - `last_tracks` auf aktuelle Liste setzen.
3. **Playlists bauen** — pro Source M3U8 schreiben (`<label>.m3u8`), pro Profil Gesamt-M3U8 (`_Profil_<label>.m3u8`), `_lokal.m3u8` mit allen Files im `music_root` die in keiner Source sind.
4. **Jellyfin-Mirror** — falls User `jellyfin_user` gesetzt und Server konfiguriert: pro M3U8 Delta-Sync zur gleichnamigen Jellyfin-Playlist.

## Datei-Naming (fest)
- Format: `<artist>/<album>/<track>. <title>.<ext>`
- `artist` = `albumartist` oder `artist` aus ffprobe-Tags, Fallback „Unknown Artist"
- `album` = `album`-Tag, Fallback „Unknown Album"
- `track` = 2-stellig numerisch (01, 02, …) aus `track`/`tracknumber`-Tag, Fallback „00"
- `title` = `title`-Tag, Fallback Dateiname ohne Extension
- Alle Teile via `sanitize()` (verbotene Zeichen → `_`, Whitespace normalisiert, getrimmt, max 80 Zeichen)

## Track-Matching (Datei ↔ Source-Titel)
- Index baut 3 Schlüssel pro Datei: `normalize("artist - title")`, `normalize(title)`, `normalize(stem)`
- `normalize()` = lowercase, Satzzeichen entfernt, Whitespace normalisiert
- Lookup probiert `normalize(title)` und `normalize(title_only(title))`
- `title_only()` = Split an `" - "`, letzter Teil (falls „Artist - Title" Format)
- Kein Fuzzy-Match, keine Levenshtein-Distanz — nur exakte normalisierte Gleichheit

## Deleted-Verhalten (3 Aktionen, exakt)
- **`keep_as_local`** (Default): Datei bleibt unverändert im `music_root`, wird in keiner Source-M3U8 mehr referenziert, erscheint automatisch in `_lokal.m3u8`.
- **`move`**: Datei wird nach `deleted_target` verschoben (gleiches Picard-Naming), aus allen Source-M3U8s entfernt (weil `last_tracks` aktualisiert), nicht mehr in `_lokal.m3u8`. **Voraussetzung**: `deleted_target` nicht leer, sonst Warnung + Datei bleibt.
- **`delete`**: Datei wird gelöscht (`unlink`). Eintrag verschwindet aus allen M3U8s.
- Datei-Erkennung beim Löschen: über Track-Name aus `last_tracks` via Index-Lookup.
- Keine Bestätigungs-Dialoge beim Sync (läuft unbeaufsichtigt durch Cron).

## Playlists (M3U8, exakt)
- **Pro Source**: `<sanitize(label)>.m3u8` mit `<label>` = Source-Label
- **Pro Profil**: `_Profil_<sanitize(label)>.m3u8` — Union aller Tracks aus `from_profile=id` Sources
- **`_lokal.m3u8`** — alle Dateien im `music_root` die in keiner Source vorkommen
- Format: `#EXTM3U`, dann pro Track `#EXTINF:-1,<stem>`, dann relativer Pfad (POSIX-Slashes)
- Base für relative Pfade = Ordner der M3U8-Datei
- Bei jedem `rebuild_playlists`-Task werden alle M3U8s neu geschrieben (kein Append)
- Leere M3U8s werden nicht geschrieben (wenn keine Tracks matchbar)

## Queue
- `Queue.build_preview()` erzeugt Liste von Tasks aus aktuellen Sources (ohne auszuführen)
- Tasks haben `kind` (`profile_discover` | `source_sync` | `rebuild_playlists` | `jellyfin_sync`), `user`, `src_id`, `label`, `status`
- Status: `pending` → `running` → `done` | `failed`
- **Phasen**: Phase 1 = alle `profile_discover`, danach Phase 2 = `source_sync` + `rebuild_playlists` + `jellyfin_sync`
- Nach Phase 1 werden neu entdeckte Sources automatisch in Phase 2 aufgenommen
- **Task-Fehler** (Exception) → `status=failed`, geloggt, Queue läuft mit nächstem Task weiter
- **Track-Fehler** (Download/Listing) → innerhalb des Tasks geloggt, Task läuft weiter oder endet „done" — kein Abbruch der Queue
- **Steuerung**: `start()` startet Worker-Thread, `pause()` pausiert zwischen Tasks, `resume()`, `stop()` bricht ab
- **Nicht persistent** — bei jedem `--sync` wird Queue neu gebaut, fehlgeschlagene Tracks werden beim nächsten Lauf wieder versucht

## Cron
- Eintrag: `*/N * * * * <python> <script> --cron >> <logfile> 2>&1 # VAULTUNE_CRON`
- Log: `vaultune_cron.log` neben dem Script
- Marker `# VAULTUNE_CRON` zur sauberen Identifikation
- `--cron` = identisch zu `--sync` ohne Argumente (= alle Nutzer)
- Cron-Install nutzt `crontab -l` / `crontab -` (User-Crontab, kein root)
- Entfernt nur Zeilen mit Marker, lässt andere Cronjobs unberührt
- GUI: Toggle-Button mit Dialog für Minuten-Intervall

## Jellyfin-Mirror (Delta-basiert, User-first)
- **Global in Config**: `jellyfin_url`, `jellyfin_api_key`
- **Pro User**: `jellyfin_user` (Name aus Server-User-Liste)
- Wenn `jellyfin_user` leer → Task wird nicht erzeugt
- **Ablauf**:
  1. Server-Verbindung prüfen, User-ID holen
  2. Library-Scan anstoßen (fire & forget)
  3. Library-Audio-Pfade holen (`GET /Items?IncludeItemTypes=Audio`)
  4. Pro lokaler M3U8:
     - Aktuelle Pfade lesen (`read_m3u8_paths`)
     - Delta berechnen gegen `last_synced_playlists[pl_name]`
     - Add: Pfade in current − last → Jellyfin-IDs auflösen (Pfad-Match, Fallback Filename-Match lowercase) → `POST /Playlists/{id}/Items`
     - Remove: Pfade in last − current → Jellyfin-Item-IDs auflösen (`GET /Playlists/{id}/Items`) → `DELETE /Playlists/{id}/Items?entryIds=...`
     - Playlist existiert nicht → `POST /Playlists` mit `IsPublic=false`
     - Nach Erfolg: `last_synced_playlists[pl_name]` = current_paths aktualisieren
- **User-first**: Umbenannt/gelöscht/public gemacht → wir machen nichts außer neu anlegen wenn nötig. Manuell hinzugefügte Tracks bleiben (nicht in unserem Delta).
- **Falls Add/Remove fehlschlägt**: `last_synced_playlists` wird **nicht** aktualisiert → Retry beim nächsten Sync
- **Falls Library-Abfrage fehlschlägt**: Task endet, kein `last_synced_playlists`-Update, lokaler Sync war vorher schon fertig

## Auto-Setup beim ersten Start
- `vaultune.json` wird erstellt wenn nicht vorhanden (leeres Schema)
- Script wird `+x` gemacht (Linux/macOS, wenn nicht schon)
- **Tools-Check**: `which spotdl`, `which yt-dlp`, `which gamdl`, `which ffprobe` (Linux)
- Fehlende pip-Tools → `pip install --user --upgrade <tool>` (kein root nötig)
- Fehlendes ffmpeg → `apt-get install -y ffmpeg` (via `pkexec` = GNOME-Dialog, oder `sudo`, oder direkte Ausführung wenn root)
- GUI-Start mit fehlenden Tools → Dialog „Fehlende Tools: … Jetzt installieren?" → Install-Fenster mit Live-Log → nach Fertig GUI-Start
- Bei CLI-Start (`--sync`) → Tools werden automatisch installiert ohne Dialog (loggt Fortschritt)

## GUI (3 Views, tkinter/ttk)
- **Sidebar**: 3 Nav-Items (👤 Nutzer, 📋 Queue, 🎬 Jellyfin), aktives farblich hervorgehoben
- **Nutzer-View**:
  - Links: Treeview mit User-Liste + ➕ Nutzer hinzufügen + 🗑 Entfernen
  - Rechts: Details-Panel für ausgewählten User:
    - Header mit Name + „▶ Diesen Nutzer syncen" Button (startet Queue nur für diesen User, wechselt zu Queue-View)
    - **Ordner**: 2 Entries (Music Root, Playlist Root) mit 📂 Picker + 💾 Speichern
    - **Verhalten bei entfernten Songs**: 3 Radiobuttons + Ziel-Ordner-Entry (nur bei „move") + 💾 Speichern + Validierung (bei „move" muss Ziel gesetzt sein)
    - **Credentials**: Spotify Cookies Textarea + Apple Token Entry + 💾 Speichern
    - **Jellyfin-Zuordnung**: Combobox mit Server-User-Liste (oder Hinweis „Server nicht konfiguriert") + 💾 Speichern
    - **Quellen**: Treeview mit Service/Typ/Name/Status + ➕ Playlist + ➕ Profil + ➕ Mediathek + 🗑 Entfernen
  - Add-User-Dialog: Name, Music Root, Playlist Root, Deleted-Verhalten (3 Radio + Target), Jellyfin inline (Server + Key + Test falls nicht konfiguriert, sonst User-Dropdown), Validierung aller Pflichtfelder
- **Queue-View**:
  - Toolbar: 🔄 Update (Preview), ▶ Start, ⏸ Pause / ▶ Resume, ⏹ Stop, Status-Label, Cron-Status + ⏰ Cron Toggle
  - Task-Treeview mit Status-Icons (⏳ ▶ ✓ ✗) + Task-Label
  - Log-Textarea (dunkel, Consolas, read-only)
- **Jellyfin-View**:
  - Server URL Entry, API Key Entry (show=*), Status-Label
  - 💾 Speichern + 🔄 Verbindung testen (zeigt Anzahl User + erste 6 Namen)
  - Info-Box mit Kurzerklärung des Delta-Sync-Verhaltens
- **Fenster**: 1280x820, Style „clam", Farben: BG #F8FAFC, Sidebar #0F172A, Accent #0D9488

## Thread-Safety (kritisch — aktueller Bug)
- **Alle** tkinter-Aufrufe (`.after`, `.config`, `.insert`, Widget-Erstellung) **nur vom Main-Thread**
- Worker-Threads (Queue, Install, Discovery) → `queue.Queue` → Main-Thread pollt alle 50ms via `.after(50, drain)`
- **Kein** direkter `.after()`-Aufruf aus Worker-Threads (auch nicht `root.after(0, ...)` — das crasht auf Linux/tkinter mit „main thread is not in main loop")
- Pattern:
  ```python
  def ui_call(fn, *args):
      ui_queue.put((fn, args))
  def drain():
      while True:
          try: fn, args = ui_queue.get_nowait()
          except Empty: break
          try: fn(*args)
          except: pass
      root.after(50, drain)
  ```
- Log-Updates aus Workern: `ui_call(log_append, msg)`
- Task-Status-Updates: `ui_call(refresh_queue)`
- Install-Dialog: eigener UI-Thread, aber auch über `ui_queue`

## CLI (unverändert)
- `--sync [user]` — Queue bauen + ausführen (alle oder ein User)
- `--update [user]` — Queue-Preview (nur anzeigen, nicht ausführen)
- `--cron` — identisch zu `--sync` ohne Argumente
- `--list-users` — Tabelle mit Name, Pfade, Source-Count, Jellyfin-User
- `--cron-install <min>` — Cronjob setzen
- `--cron-remove` — Cronjob entfernen
- `--install-tools` — Tools manuell nachinstallieren
- `--help` — Usage
- Exit-Code 0 bei Erfolg, 1 bei Fehler

## Was **nicht** drin ist (bewusst)
- Kein Sync-Button (Tasks werden aus State gebaut → Queue)
- Kein globales Setup-Wizard
- Kein Export-Feature
- Kein Jellyfin-Benutzer-Mapping-Dialog (nur Dropdown in User-Details)
- Keine Watcher (Config wird beim GUI-Start + nach Aktionen neu gelesen)
- Keine DB, kein Cache außer `_META_CACHE` (Session-Speicher)
- Keine Playlist-Track-Reihenfolge-Garantie (M3U8 in Source-Reihenfolge)
- Keine Apple-Playlist-Listings (nur direkt-Download via gamdl, da Apple kein Listing-API hat)
