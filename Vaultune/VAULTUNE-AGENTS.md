# VAULTUNE-AGENTS.md

Projekt-spezifische Anweisungen für LLMs, die an Vaultune arbeiten. Wenn etwas hier dem generischen AGENTS.md widerspricht, gewinnt **diese Datei**.

Diese Datei beschreibt das Zielbild (v28): was der Nutzer sieht, was unter der Haube passiert, was „fertig" bedeutet, und was **nicht** gebaut werden darf.

---

## 1. Was Vaultune ist

Ein Jellyfin-Musik-Sync-Tool. Es beobachtet Musik-Quellen (Spotify, YouTube Music, SoundCloud, Apple Music), lädt Tracks in per-Nutzer Musikordner, taggt sie mit `VAULTUNE_*`-Metadaten und verwaltet Jellyfin-Playlists. Läuft als modulares Python-GUI auf Debian/GNOME oder per Cron.

**Mentales Modell:** Quellen rein → Jellyfin-Bibliothek raus. Der Nutzer sieht nie Tags, Diffs oder Dateipfade — er sieht **Aktionen** (Download, Entfernen, Playlist-Update), **Nutzer** und **Einstellungen**.

---

## 2. Konzept

Drei Entitäten — nicht mehr, nicht weniger:

- **Nutzer** — 1:1 zu einem Jellyfin-Benutzer. Hat einen Musikordner, Quellen und eigene Settings.
- **Quelle** — eine URL. Hat Dienst, Typ, Playlist-Name und optionale per-Quelle-Settings.
- **Aktion** — was die Queue ausführt. Drei Typen: `Download`, `Entfernen`, `Playlist-Update`. Die Queue zeigt **nur Typ + Ziel** — keine internen Details (Tag-Pfade, IDs, Dateinamen).

---

## 3. Aktionen

### 3.1 Was in der Queue erscheint

| Aktion | Ziel | Auslöser |
|---|---|---|
| ⬇ **Download** | Track | Quelle hat Track neu |
| ✖ **Entfernen** | Track | Quelle hat Track nicht mehr |
| ↻ **Playlist-Update** | Playlist | Neue Tracks für Jellyfin-Playlist |

Nichts anderes erscheint in der Queue. Kein „Tag schreiben", kein „Scan auslösen" — das sind **interne Phasen** einer Aktion, nicht eigene Aktionen.

### 3.2 Was `✖ Entfernen` auslöst

Zwei **unabhängige** Aktionen, jede aus dem Konfigurations-Level (§5):

**Datei-Aktion**

| Wert | Auswirkung |
|---|---|
| `Löschen` | Datei wird entfernt |
| `Behalten` | Datei bleibt, als Local-Only markiert |
| `Verschieben` | Datei in Admin-Pfad verschoben |

**Playlist-Aktion**

| Wert | Auswirkung |
|---|---|
| `Entfernen` | Track aus Playlist entfernt |
| `Local-Only` | Track in Local-Only-Playlist verschoben |
| `Behalten` | Track bleibt in Playlist |

Die zwei Aktionen sind unabhängig — „Datei löschen, Playlist behalten" ist eine gültige Kombination.

### 3.3 Was Jellyfin implizit tut

Nicht konfigurierbar, immer aktiv:

- Playlist **anlegen** (privat), wenn nicht vorhanden
- Track **hinzufügen** (append-only — bestehende Einträge werden nie umgeordnet)
- Track **entfernen**
- Track **zwischen Playlists verschieben** (Normal ↔ Local-Only)

---

## 4. GUI

### 4.1 Setup-Wizard (erster Start, 5 Schritte)

1. **Abhängigkeiten** — Tools automatisch installieren (pkexec / pip)
2. **Jellyfin** — URL + API-Key, Verbindung testen
3. **Pfade** — Musik-Root + Vaultune-Pfad
4. **Defaults** — Datei-Aktion + Playlist-Aktion (global)
5. **Cron** — aktiv + Intervall

Der Wizard hat **keine** Nutzer-Anlage. Nutzer kommen in der Haupt-GUI (§4.2).

### 4.2 Haupt-GUI (3 Tabs)

| Tab | Inhalt |
|---|---|
| **Queue** | Aktions-Liste (`⬇`, `✖`, `↻`), Button „Jetzt synchronisieren", Log-Box |
| **Nutzer** | Liste, Button „+ Nutzer hinzufügen" |
| **Einstellungen** | Jellyfin, Pfade, Cron, Admin-Ziel, „Setup erneut" |

### 4.3 Nutzer-Dialog (5 Felder)

| Feld | Optionen |
|---|---|
| Jellyfin-User | Dropdown aus Server-API |
| Pfad | Default = `Musik-Root/<Name>`, überschreibbar |
| Local-Only | An / Aus |
| Datei-Aktion | Global / Löschen / Behalten / Verschieben |
| Playlist-Aktion | Global / Entfernen / Local-Only / Behalten |

### 4.4 Quelle-Dialog — **URL rein, Rest automatisch**

**Der Nutzer fügt nur eine URL ein. Alles andere wird erkannt.**

Kein Dropdown für Dienst. Kein Dropdown für Typ. Kein Playlist-Name-Feld, das der Nutzer ausfüllen muss. Die GUI parst die URL, zeigt das Ergebnis, und speichert.

#### Erkennungsregeln

**YouTube / YouTube Music**
- `youtube.com/playlist?list=...` → playlist
- `youtube.com/watch?v=...` → single
- `music.youtube.com/watch?v=...` → single
- `music.youtube.com/playlist?list=...` → playlist
- `youtube.com/@channel` → **Fehler** (Kanäle nicht unterstützt)

**Spotify**
- `open.spotify.com/playlist/...` → playlist
- `open.spotify.com/track/...` → single
- `open.spotify.com/album/...` → playlist (Album als Playlist)
- `spotify:playlist:...` → playlist

**SoundCloud**
- `soundcloud.com/{user}/{track}` → single
- `soundcloud.com/{user}/sets/{set}` → playlist
- `soundcloud.com/{user}` → **Fehler** (Profile nicht unterstützt)

**Apple Music**
- `music.apple.com/.../song/...` → single
- `music.apple.com/.../playlist/...` → playlist
- `music.apple.com/.../album/...` → playlist

#### Was der Dialog nach Erkennung zeigt

| Feld | Wert |
|---|---|
| Dienst | Icon + Label — **read-only**, aus URL erkannt |
| Typ | `Einzelsong` oder `Playlist` — **read-only**, aus URL erkannt |
| URL | Die eingefügte URL — **editierbar** |
| Playlist-Name | Vorbefüllt aus Quell-Metadaten (siehe unten) |
| Datei-Aktion | `Global` oder überschreiben (advanced) |
| Playlist-Aktion | `Global` oder überschreiben (advanced) |

#### Playlist-Name: vorbefüllt aus Quelle

- Bei **Playlist**: wird aus Quell-Metadaten gefetcht (`yt-dlp --print-json` liefert `playlist_title`, `spotdl --dry-run` liefert den Namen)
- Bei **Einzelsong**: kein Playlist-Name — Singles sind per Definition local-only
- Wenn Metadaten nicht abrufbar sind (Netzwerkfehler, ungültige URL): Feld bleibt leer, ist **Pflicht** bei Typ=Playlist, sonst wird nicht gespeichert

#### Was der Nutzer NICHT auswählt

- Dienst (auto aus URL)
- Typ (auto aus URL)
- Playlist-Name bei Einzelsong (single = local-only, keine Playlist)
- Format (fix pro Dienst: apple=`aac`, alle anderen=`mp3`)

#### Bei nicht erkannter URL

- Dialog zeigt klare Fehlermeldung: *„URL nicht erkannt. Unterstützte Muster: YouTube/YT Music, Spotify, SoundCloud, Apple Music."*
- „Speichern" ist disabled
- Kein „Trotzdem speichern"-Dialog

---

## 5. Konfigurationsebenen

**Global** (Setup/Einstellungen) → **Nutzer** → **Quelle**.

Jede Ebene kann die vorherige überschreiben. Default: Quelle erbt von Nutzer, Nutzer erbt von Global. Der Wert `Global` in einem Dropdown heißt „erben".

---

## 6. Was wegfällt (gegenüber v27) — **nicht wieder einbauen**

Diese Features wurden explizit entfernt. Sie dürfen **nicht** wieder hinzugefügt werden, auch nicht als „Option":

| Was | Grund |
|---|---|
| Cross-Download (Spotify-Metadaten → Apple-Audio) | War nie funktional, zu komplex |
| Profil- / Mediathek-Quell-Typen | Nur `Einzelsong` + `Playlist` bleiben |
| Pause / Resume | Nur Stop — Pause funktioniert mit Subprozess-Kindern nicht zuverlässig |
| Per-Song-Retry | Nur ganzer Job (Tools skippen existierende Dateien) |
| Export-Funktion | Nicht relevant für Sync |
| `expose_playlist` Checkbox | `Playlist` = Playlist, `Einzelsong` = Local-Only — implizit |
| `local_only_mode` (per_user / global) | Local-Only ist **immer** pro Nutzer |
| `local_only_playlist_name` | Immer `Local Only` — nicht konfigurierbar |
| `admin_mode` Dropdown | Admin-Ziel ist Setting, kein Modus |

---

## 7. Was bleibt (Kern)

- Multi-User (Jellyfin-Benutzer)
- Local-Only-Konzept + Local-Only-Playlist
- Admin-Pfad (Vaultune-Pfad, Default-Ablage für Ausgelagertes)
- Entfernungs-Hierarchie (global → user → source)
- Cron (gleicher Lauf wie GUI-Button)
- Conflict-Dialog bei Datei-Kollision (Nutzer entscheidet: ersetzen / beide behalten / überspringen)
- Tags (`VAULTUNE_*`) — **implizit, nicht user-facing**

---

## 8. Modul-Struktur

Alle Module liegen im selben Ordner. Abhängigkeiten nur in eine Richtung, keine Zyklen.

```
vaultune_core.py        Config, State, Logging, Utils
vaultune_tags.py        VAULTUNE_* Tag-System (read/write/scan)
vaultune_jellyfin.py    Jellyfin REST-Client
vaultune_sources.py     yt-dlp/spotdl/gamdl + URL-Erkennung
vaultune_queue.py       Diff, Execute, Conflict-Resolution
vaultune_cron.py        Crontab-Eintrag schreiben/entfernen
vaultune_deps.py        Tool-Check + Installation
vaultune_gui.py         Alle GUI-Klassen
vaultune_main.py        Entry-Point (--cron / Setup / MainGUI)
```

Jedes Modul:
- Importiert nur aus `vaultune_core` + explizitem Modul + stdlib
- Hat `if __name__ == "__main__":` mit Self-Test
- Kein `main()` außer `vaultune_main.py`

**Auswirkung der v28-Vereinfachung:**

| Modul | Änderung |
|---|---|
| `vaultune_sources.py` | `SERVICES[x]["types"]` nur noch `["single","playlist"]`; neue Funktion `detect_url(url) → {service, type, id}` |
| `vaultune_queue.py` | Aktionen auf 3 Typen reduziert; Detail-Felder bleiben intern |
| `vaultune_gui.py` | Nutzer-Dialog: 5 Felder; Quelle-Dialog: URL-only mit Auto-Detect |
| `vaultune_core.py` | `DEFAULT_CFG` entschlackt (siehe §6) |
| `vaultune_tags.py` | Unverändert (Tags sind intern) |

---

## 9. Was „clean" bedeutet

Das Tool muss nach **jeder** Operation sauber hinterlassen:

### 9.1 Keine verwaisten Dateien

- Wenn Track aus Quelle entfernt: Datei ist **entweder** gelöscht, **oder** in Admin-Pfad verschoben, **oder** mit `TAG_LOCAL_ONLY=1` markiert — **nie** halb-verarbeitet
- Nach erfolgreichem Sync: `_incoming/<hash>/` Verzeichnisse sind leer/entfernt
- Keine temporären Dateien in Musikordnern

### 9.2 Keine verwaisten Playlists

- Jellyfin-Playlists spiegeln was im Ordner des Nutzers ist
- Leere Playlist nach Entfernung: **bleibt** (Jellyfin löscht nicht auto) — aber wenn der Nutzer sie manuell löscht, wird sie beim nächsten Sync nur neu angelegt wenn Tracks dafür existieren

### 9.3 Keine verwaisten Tags

- Jede Audio-Datei in einem Nutzer-Ordner hat **entweder** `TAG_SOURCE_ID` (getrackt), **oder** `TAG_USER` (gehört zu einem Nutzer), **oder** ist eine ungetaggte Bestandsdatei (vom Nutzer explizit behalten)
- Tags werden **nie** geschrieben, die nicht zur aktuellen Realität passen
- Beim Entfernen: `TAG_LOCAL_ONLY` und `TAG_SYNCED` werden gesetzt, `TAG_PLAYLIST` bleibt erhalten (reversibel)

### 9.4 Keine Duplikate

- Zwei Tracks mit gleichem Dateinamen → einer bekommt ` (2)`-Suffix
- Nie stilles Überschreiben
- Nie doppelte Einträge in Jellyfin-Playlists

### 9.5 Keine halbfertigen Operationen

- Bei Unterbrechung: `_incoming/` wird aufgeräumt
- Tag-Writes sind atomar (Write + Rename)
- Jellyfin-Playlist-Updates sind idempotent (Rerun dupliziert nicht)
- Conflict-Entscheidungen werden **deferred** an GUI wenn Cron läuft (nicht stillschweigend überschreiben)

### 9.6 Keine versteckten Fehler

- Jeder Fehler landet in `~/.config/vaultune/vaultune.log`
- Jeder Fehler, der den Nutzer betrifft, landet in der GUI (Banner, Toast, oder Dialog)
- Bei Cron: nur Log, keine GUI

### 9.7 Idempotenter Sync

- Sync zweimal hintereinander = gleiches Ergebnis wie einmal
- Keine doppelten Downloads
- Keine doppelten Playlist-Einträge
- Keine doppelten Tag-Writes

---

## 10. Was „fertig" bedeutet

Das Tool ist korrekt wenn **alle** diese Szenarien funktionieren:

1. **Neuer Nutzer + neue Spotify-Playlist-URL** →
   - Tracks werden heruntergeladen
   - Jellyfin-Playlist wird angelegt (mit dem Namen aus der URL / Quelle)
   - Tags werden korrekt geschrieben
   - Zweiter Sync-Lauf: keine Duplikate

2. **Track aus Quelle entfernt** →
   - Datei-Aktion gemäß Settings ausgeführt (delete / keep / move)
   - Playlist-Aktion gemäß Settings ausgeführt (remove / local-only / keep)
   - Keine verwaisten Tags, keine verwaisten Dateien

3. **Cron-Sync und GUI-Button-Sync** → identisches Ergebnis

4. **Zwei Nutzer auf demselben Jellyfin-Server** → keine Interferenz (getrennte Ordner, getrennte Playlists)

5. **URL einfügen im Quelle-Dialog** →
   - Dienst wird erkannt
   - Typ wird erkannt
   - Playlist-Name wird vorbefüllt (wenn Playlist)
   - „Speichern" wird nur enabled wenn alles valide

6. **Namenskollision** →
   - GUI zeigt Conflict-Dialog
   - Nutzer entscheidet
   - Keine Datei wird ohne Entscheidung überschrieben

7. **Unterbrochener Sync** → keine `_incoming/`-Reste, keine halb-geschriebenen Tags

8. **Nicht erkannte URL** → klare Fehlermeldung, kein Speichern

---

## 11. Test-Anforderungen

Self-Tests in jedem Modul:

- Laufen **ohne Netzwerk** für Core-Logik-Tests
- Modifizieren **keine** Nutzer-Daten (nutzen `/tmp`-Kopien)
- Drucken `OK` oder `FAILED` pro Test
- Exit 0 bei Erfolg

Integration-Tests (Queue + Jellyfin + Sources):

- Müssen gegen echte Jellyfin-Instanz laufen
- Müssen aufräumen (Test-Playlists entfernen, Test-Dateien löschen)
- Müssen vorher ankündigen was sie tun

**Nicht** im Self-Test:
- Echte Downloads (Netzwerk + Zeit)
- Echte Playlist-Modifikationen (Seiteneffekte)
- Echte Cron-Schreibvorgänge

---

## 12. Code-Style (projekt-spezifisch)

- **Sprache:** Python-Identifiers + Kommentare auf Englisch (Konsistenz mit bestehendem Code); UI-Strings auf Deutsch (Zielgruppe)
- **Imports:** nur stdlib + `vaultune_core` + explizites Modul + dessen dokumentierte Dependencies
- **Kein `tkinter` außerhalb `vaultune_gui.py`** (und dort nur in `if HAS_TK:`)
- **Keine Farben außerhalb `vaultune_gui.py`**
- **Keine Magic-Strings** — Konstanten am Modulkopf
- **Fehler nie verschlucken** — entweder loggen oder an GUI propagieren oder an Aufrufer zurückgeben
- **`try/except` immer mit konkretem Grund** — `except Exception:` nur in Wrappern die loggen + Default zurückgeben

---

## 13. Was NICHT tun (Anti-Scope)

- Keine Features aus §6 wieder einbauen — auch nicht als „Option für Power-User"
- Keine Netzwerk-Calls beim Modul-Import (Self-Tests dürfen laufen ohne Netz)
- Keine Datei-Operationen außerhalb `/tmp` in Self-Tests
- Keine `mainloop()`-Aufrufe in Self-Tests
- Keine GUI-Klassen außerhalb `vaultune_gui.py` definieren
- Keine `print()`-Statements außer in Self-Tests (alles andere → `log()`)
- Keine Konfigurations-Optionen erfinden, die nicht in §5 oder §7 stehen
- Keine „flexiblen" Felder die der Nutzer nicht versteht — wenn ein Setting nicht klar erklärbar ist, gehört es nicht in die GUI

**Diese Datei ist die Referenz.** Wenn ein LLM an Vaultune arbeitet und unsicher ist — diese Datei lesen, nicht raten. Wenn etwas hier fehlt oder widersprüchlich ist, **fragen**, nicht annehmen.
