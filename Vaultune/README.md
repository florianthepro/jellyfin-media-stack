### 🚀 Nutzung

**Der primäre Befehl für Automatisierung (Cron):**
```bash
Vaultune.py update --all
```
Macht genau: Downloads (Mediathek + Playlists) → wartet → Library-Scan (prüft ob schon läuft) → wartet auf Scan-Ende → Jellyfin-Playlists updaten. Verwendet die Settings aus der Config (die auch die GUI setzt).

**Mit Overrides:**
```bash
Vaultune.py update alice --no-scan               # nur Download + Jellyfin-Update (ohne Scan)
Vaultune.py update --all --no-jellyfin           # nur Downloads + Scan
Vaultune.py update alice --scan-per-download     # nach jedem Task einzeln scannen
Vaultune.py update --all --only-mediathek        # nur Mediatheken, keine Playlists
```

**Cron (täglich 04:00):**
```cron
0 4 * * * /home/user/Vaultune.py update --all >> /var/log/vaultune.log 2>&1
```

**GUI**: `./Vaultune.py` – im Download-Tab Nutzer wählen, Aktionen anhaken, „▶ Ausführen" klicken. Reihenfolge ist nummeriert (1→5) und passiert genau so: Downloads → Scan (wartet) → Check → Jellyfin.

---

### ✅ Was v12 gegenüber v11 ändert (nur die neuen Punkte)

| Anforderung | Umsetzung |
|---|---|
| Library-Update **vor** Jellyfin-Playlist-Update | `jellyfin_sync_user(..., scan_first=True)` triggert Scan + wartet, **dann** Playlists |
| Scan-Coalescing (2 fertige → 1 Scan) | `JellyfinScanService.scan_and_wait()` prüft `is_scan_running()` **vor** Trigger → wenn läuft: nur warten |
| Scan-Fortschritt sichtbar | `scan_progress()` liest `CurrentProgressPercentage` aus `/ScheduledTasks`; loggt alle 15s |
| Scan optional nach jedem Download | `scan_per_download` Setting + GUI-Checkbox + CLI `--scan-per-download` |
| Generischer CLI-`update`-Flag | `Vaultune.py update [user\|--all]` nutzt Config-Settings; Overrides per Flags |
| Gleiche Settings wie GUI | `scan_after_download`, `jellyfin_after_scan`, `scan_per_download`, `scan_timeout` in `config.json` |
| GUI-Reihenfolge klar | Nummerierte Checkboxen 1→5 im Download-Tab, Button-Status „⏳ Läuft…", Status-Label |

Alle bisherigen Funktionen (Multi-Account, manuelle Dateien mit Tag, `on_track_removed`, Export, Picard-Naming, Spotify-Discovery) bleiben unverändert erhalten.
