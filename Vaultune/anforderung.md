# Anforderungsanalyse — Vaultune Final (minimal)

## Scope
- Ein Script (`Vaultune.py`), nur stdlib
- Debian + GNOME (GUI) + SSH (CLI)
- Config `vaultune.json` neben Script

## Was "lokal" heißt
- Songs = Dateien auf Platte in `music_root`
- Keine lokalen Playlists (keine M3U8)
- Jellyfin = einziger Ort mit Playlists, optional
- Ohne Jellyfin: nur Dateien im Ordner, keine Playlist-Struktur

## Nutzer (in config)
Pro User:
- `name`
- `music_root` (wo Songs landen)
- `playlist_root` (reserviert, aktuell ungenutzt)
- `deleted_action` (`keep_as_local` | `move` | `delete`)
- `deleted_target` (nur für `move`)
- `spotify_cookies`, `apple_token`
- `sources` (URL-Liste)
- `jellyfin_user` (leer = kein Mirror)

## Sources = nur URL
- User gibt **URL** ein
- Service automatisch erkannt aus URL (spotify/apple/youtube/soundcloud)
- Typ automatisch erkannt:
  - **Playlist-URL** (`/playlist/ID`, `/album/ID`, `/track/ID`) → **1 Playlist-Source**
  - **Profil-URL** (`/user/NAME`) → Discovery holt alle öffentlichen Playlists → jede wird **eigene Playlist-Source**
  - **Mediathek-URL** (`/collection/tracks`, etc.) → **1 Playlist-Source** (braucht Cookie/Token)
- **Kein Unterschied** zwischen Profil / Mediathek außer Auth — beides sind URLs die Playlists liefern
- **Keine aggregierte Playlist** (kein `_Profil_<label>.m3u8`, kein `_lokal.m3u8`)

## Playlist-Identität
- Jede Playlist hat: **Service** + **Label**
- Beispiel: `Spotify - Chill Mix`, `YouTube - Workout`
- Label = Playlist-Name (aus URL-Slug / og:title), manuell editierbar

## Sync-Ablauf
1. **Discovery**: für jede Profil-Source → Playlists entdecken → als neue Playlist-Sources anlegen (nur wenn URL neu)
2. **Für jede Playlist-Source**:
   - Track-Liste holen (via Tool, abhängig vom Service)
   - Removals: Tracks in `last_tracks` die nicht mehr in Source → Datei-Aktion + Jellyfin-Aktion (siehe unten)
   - Missing: Tracks die nicht im `music_root` → Download via Tool → Picard-Naming
   - `last_tracks` aktualisieren
3. **Jellyfin-Mirror** (nur wenn `jellyfin_user` gesetzt):
   - Pro Playlist-Source: Delta-Sync zur gleichnamigen Jellyfin-Playlist

## Datei-Naming
- `<artist>/<album>/<track>. <title>.<ext>`
- Tags aus ffprobe, Fallbacks: `Unknown Artist` / `Unknown Album` / `00` / Dateiname
- `sanitize()` für alle Teile

## Track-Matching
- Index: 3 Schlüssel pro Datei (`artist - title`, `title`, `stem`), alle `normalize()`d
- Kein Fuzzy-Match

## Jellyfin-Mirror
- Server global in Config: `jellyfin_url`, `jellyfin_api_key`
- Pro User: `jellyfin_user` (aus Dropdown der Server-User; leer = kein Mirror)
- **Playlist-Name in Jellyfin** = `<Service> - <Label>` (gleiches Format wie Vaultune intern)
- **Verhalten**:
  - Bei erster Sync: Playlist neu anlegen (`is_public=False`)
  - Neue Tracks in Source → auch in Jellyfin-Playlist
  - Track entfernt aus Source → **Jellyfin-Aktion siehe deleted_action**
- **User-first**: wenn User Playlist umbenennt/löscht/public macht → wir machen nichts außer neu anlegen wenn nötig
- **Manuell hinzugefügte Tracks** in Jellyfin bleiben (nicht in unserem Delta)
- Library-Scan wird angestoßen (fire & forget)

## deleted_action (Datei + Jellyfin gemeinsam)
Wenn Track aus Source verschwindet:

- **`keep_as_local`** (Default): 
  - Datei bleibt in `music_root`
  - Jellyfin-Playlist **behält** den Track (Playlist = historisch vollständig)
  - Datei ist "lokal, aber nicht mehr aktiv gemanagt"
- **`move`**:
  - Datei nach `deleted_target` verschoben (Picard-Naming)
  - Jellyfin-Playlist **entfernt** den Track
  - Voraussetzung: `deleted_target` gesetzt (sonst Warnung, wie `keep_as_local`)
- **`delete`**:
  - Datei gelöscht
  - Jellyfin-Playlist **entfernt** den Track

**Merke**: Jellyfin-Playlist ist **append-only** bei `keep_as_local`, aber **mirror** bei `move`/`delete`. Der User entscheidet über `deleted_action` wie strikt Jellyfin synchron bleibt.

## Queue
- Tasks aus State gebaut (Preview + Ausführung)
- Task-Typen: `profile_discover`, `source_sync`, `jellyfin_sync`
- **2 Phasen**: 1) Discovery → 2) Sync (nutzt neue Sources aus Phase 1)
- Steuerung: Update (Preview) / Start / Pause / Stop
- Task-Fehler → geloggt, Queue läuft weiter
- **Nicht persistent** — fehlgeschlagene Tracks werden beim nächsten Lauf wieder probiert

## Cron
- `*/N * * * * <python> <script> --cron >> vaultune_cron.log 2>&1 # VAULTUNE_CRON`
- Marker zum sauberen Entfernen
- `--cron` = alle Nutzer syncen
- User-Crontab, kein root

## Auto-Setup
- Config-Datei wird beim ersten Start angelegt
- Script wird `+x` gemacht
- Fehlende Tools (`spotdl`, `yt-dlp`, `gamdl`, `ffmpeg`) → automatisch installieren
  - pip: `--user` (kein root)
  - apt: via `pkexec` (GNOME-Dialog) / `sudo` / direkt wenn root
- GUI zeigt Install-Dialog mit Live-Log
- CLI installiert lautlos mit Log

## GUI — 3 Views
- **👤 Nutzer**: Liste links, Details rechts (Ordner, deleted_action, Credentials, Jellyfin-User-Dropdown, Sources mit URL-Input, „Diesen Nutzer syncen" Button)
- **📋 Queue**: Update/Start/Pause/Stop + Task-Liste + Log + Cron-Toggle
- **🎬 Jellyfin**: Server-URL + API-Key + Test + Info-Box
- Add-User-Dialog: Name, Pfade, deleted_action + Target, Jellyfin inline (Server/Key Test oder User-Dropdown)
- Sources: ➕ Playlist URL / ➕ Profil URL (nur URL, Rest auto)

## Thread-Safety
- **Alle** tkinter-Aufrufe nur vom Main-Thread
- Worker → `queue.Queue` → Main-Thread pollt via `.after(50, drain)`
- **Kein** `root.after(0, ...)` aus Worker-Threads (crasht auf Linux)
- Log-Updates, Task-Updates, Dialog-Updates alle über die UI-Queue

## CLI
- `--sync [user]`, `--update [user]`, `--cron`
- `--list-users`, `--cron-install <min>`, `--cron-remove`
- `--install-tools`, `--help`

## Bewusst NICHT drin
- Keine lokalen M3U8-Playlists
- Kein `_Profil_`-Aggregat
- Kein `_lokal.m3u8`
- Kein Export
- Kein Setup-Wizard
- Kein User-Mapping-Dialog (nur Dropdown im User-Detail)
- Kein Watcher / keine Persistenz der Queue
