Hier sind die beiden fertigen Markdown-Dateien für dein GitHub-Repo.

### `README.md`

```markdown
# jellyfin-media-stack

Docker-Compose-Stack für Medienverwaltung, Downloads über Mullvad WireGuard (Gluetun), Immich, Tailscale-Funnel/Serve und automatisches Config-Backup.

## 1. Voraussetzungen & `.env`

1. **Mullvad WireGuard-Werte holen**:
   - Auf [mullvad.net](https://mullvad.net) einloggen → WireGuard-Konfiguration generieren.
   - Beliebiges Land wählen (z. B. Schweiz/Schweden) und `.conf` herunterladen.
   - Aus der `.conf` übernehmen:
     - `PrivateKey` → `MULLVAD_WG_PRIVATE_KEY`
     - `Address` (IPv4, z. B. `10.x.x.x/32`) → `MULLVAD_WG_ADDRESS`
2. **`.env` anlegen** (siehe `beispiel.env.txt`) und Werte für `TZ`, `PUID`, `PGID`, `MEDIA`, `BACKUP_DIR`, `DB_PASSWORD`, `TS_AUTHKEY`, `CLOUDFLARE_API_KEY`, `TDARR_API_KEY` eintragen.
3. **Verzeichnisse prüfen**:
   - `./config` = Konfigurationen & Zustand (wird gebackupt)
   - `./data` = Caches, Logs, Temps (kein Backup)
   - `${MEDIA}` = Medien & Downloads

## 2. Stack starten

```bash
docker compose up -d
```

VPN-Verbindung prüfen:

```bash
docker logs gluetun | grep -i "public ip"
```

## 3. Dienste in richtiger Reihenfolge einrichten

### 3.1 qBittorrent (läuft im Gluetun-Netzwerk)
1. Temporäres Passwort holen:
   ```bash
   docker logs qbittorrent | grep -i password
   ```
2. WebUI öffnen: `http://127.0.0.1:8081`
3. **Einstellungen → Erweitert**:
   - Netzwerkschnittstelle: `tun0` (bei Problemen: `Beliebiges Interface`)
   - Optionale IP-Adresse: `Alle IPv4`
4. Passwort in den Einstellungen ändern.

### 3.2 Prowlarr
1. WebUI öffnen: `http://127.0.0.1:9696`
2. **Settings → Apps → Add Application**:
   - Radarr: URL `http://radarr:7878`, API-Key aus Radarr
   - Sonarr: URL `http://sonarr:8989`, API-Key aus Sonarr
3. Indexer hinzufügen und per **Sync App Indexers** an Radarr/Sonarr übertragen.

### 3.3 Radarr & Sonarr
1. WebUIs öffnen: `http://127.0.0.1:7878` (Radarr), `http://127.0.0.1:8989` (Sonarr)
2. **Settings → Download Clients → qBittorrent**:
   - Host: `gluetun`
   - Port: `8080`
   - Benutzername/Passwort: aus qBittorrent
   - Kategorie: `radarr` bzw. `sonarr` (in qBittorrent anlegen)
3. **Root Folders**:
   - Radarr: `/media/movies`
   - Sonarr: `/media/tv`

### 3.4 Jellyfin
1. WebUI öffnen: `http://127.0.0.1:8096`
2. Setup-Assistent durchlaufen.
3. Mediatheken hinzufügen:
   - Filme: `/media/movies`
   - Serien: `/media/tv`
4. Optional Live-TV/EPG: XMLTV-URL `http://iptv-epg:3000` (bzw. gemountete EPG-Datei) und M3U-Playlist aus `./config/iptv-epg/public/channels_v3.xml`.

### 3.5 Seerr
1. WebUI öffnen: `http://127.0.0.1:5055`
2. Anmelden über Jellyfin (`http://jellyfin:8096`).
3. Services verbinden:
   - Radarr: `http://radarr:7878`
   - Sonarr: `http://sonarr:8989`

### 3.6 Immich
1. WebUI öffnen: `http://127.0.0.1:2283`
2. Admin-Konto anlegen; DB-Zugang kommt aus `.env` (`DB_USERNAME`, `DB_PASSWORD`, `DB_DATABASE_NAME`).

### 3.7 Weitere Dienste
- **FileBrowser**: `http://127.0.0.1:8082` (Standard-Login `admin`/`admin`, sofort ändern)
- **Tdarr**: `http://127.0.0.1:8265`
- **Downtify**: `http://127.0.0.1:8000`
- **Portainer**: `http://127.0.0.1:9000`

## 4. Remote-Zugriff prüfen

- **Tailscale**: Läuft im Host-Network-Modus; Funnel (443) und Serve (8443) werden beim Start automatisch gesetzt.
- **Cloudflared**: Tunnel-Token aus `.env` wird beim Start verwendet.

## 5. Backup-Hinweis

- Der `backup`-Container sichert `./config`, `compose.yaml` und `.env`.
- **Immich-Postgres** liegt in `./data/immich/postgres`. Für vollständiges Immich-Backup muss regelmäßig ein `pg_dump` nach `./config/immich/` geschrieben werden.
```

### `overview.md`

```markdown
# Service-Übersicht

## Lokal (Host `127.0.0.1`)

| Dienst | URL / Port | Hinweis |
|---|---|---|
| Jellyfin | http://127.0.0.1:8096 | Medien-Server |
| qBittorrent | http://127.0.0.1:8081 | via Gluetun (`8080` intern) |
| Radarr | http://127.0.0.1:7878 | Filme |
| Sonarr | http://127.0.0.1:8989 | Serien |
| Prowlarr | http://127.0.0.1:9696 | Indexer |
| Seerr | http://127.0.0.1:5055 | Requests |
| Immich | http://127.0.0.1:2283 | Fotos |
| FileBrowser | http://127.0.0.1:8082 | Dateien (`${MEDIA}`) |
| Tdarr | http://127.0.0.1:8265 | Transcoding |
| Portainer | http://127.0.0.1:9000 | Docker-UI |
| Downtify | http://127.0.0.1:8000 | Musik-Downloads |
| IPTV-EPG | http://127.0.0.1:3000 | EPG-Webserver |
| Tdarr/EPG intern | — | kein externer Port nötig |

## Docker-intern (Service-zu-Service)

| Ziel | Interner Host | Port |
|---|---|---|
| qBittorrent WebUI (für Radarr/Sonarr) | `gluetun` | `8080` |
| Radarr | `radarr` | `7878` |
| Sonarr | `sonarr` | `8989` |
| Prowlarr | `prowlarr` | `9696` |
| Jellyfin | `jellyfin` | `8096` |
| Seerr | `seerr` | `5055` |
| Immich | `immich-server` | `2283` |
| IPTV-EPG | `iptv-epg` | `3000` |

## Tailscale Funnel (öffentlich, HTTPS Port 443)

| Pfad | Ziel lokal |
|---|---|
| `/jellyfin` | `http://127.0.0.1:8096` |
| `/downtify` | `http://127.0.0.1:8000` |
| `/seerr` | `http://127.0.0.1:5055` |
| `/immich` | `http://127.0.0.1:2283` |

## Tailscale Serve (nur im Tailnet, HTTPS Port 8443)

| Pfad | Ziel lokal |
|---|---|
| `/epg` | `http://127.0.0.1:3000` |
| `/vaultune` | `http://127.0.0.1:8099` |
| `/radarr` | `http://127.0.0.1:7878` |
| `/sonarr` | `http://127.0.0.1:8989` |
| `/prowlarr` | `http://127.0.0.1:9696` |
| `/tdarr` | `http://127.0.0.1:8265` |
| `/qbittorrent` | `http://127.0.0.1:8081` |
| `/filebrowser` | `http://127.0.0.1:8082` |
| `/portainer` | `http://127.0.0.1:9000` |

## Ports & VPN

| Dienst | Port(s) | Bindung |
|---|---|---|
| Gluetun / qBittorrent | `8081:8080`, `6881:6881` TCP/UDP | Host → VPN-Container |
| Cloudflared / Tailscale | Host-Network | direkt am Host |

## Wichtige Pfade

| Pfad | Inhalt |
|---|---|
| `./config` | Konfigurationen, DBs, Zustände (Backup) |
| `./data` | Caches, Logs, Temps, Immich-Daten (kein Backup) |
| `${MEDIA}` | Medien, Downloads (`qbittorrent`), Aufnahmen |
```
