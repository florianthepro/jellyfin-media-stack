### `README.md`

```markdown
# jellyfin-media-stack

Kurze Einrichtungshilfe für externe Schritte (VPN, Rechte, API-Keys).
Die Docker-Dienste selbst werden über `docker compose up -d` gestartet.

## 1. Mullvad WireGuard (Gluetun)

1. Auf [mullvad.net](https://mullvad.net) mit der Kontonummer einloggen.
2. WireGuard-Konfigurationsgenerator öffnen.
3. Plattform wählen (z. B. Linux), **Generate key** klicken.
4. Land/Stadt/Server auswählen und `.conf` herunterladen.
5. Aus der `.conf` in `.env` übernehmen:
   - `PrivateKey` → `MULLVAD_WG_PRIVATE_KEY`
   - `Address` (IPv4, z. B. `10.x.x.x/32`) → `MULLVAD_WG_ADDRESS`

> Der Key ist serverunabhängig; der tatsächliche Standort wird in Gluetun über `SERVER_COUNTRIES` gesetzt (aktuell `Sweden`).

## 2. Seerr-Rechte setzen (einmalig)

Seerr läuft als `node`-User (UID 1000) und unterstützt kein PUID/PGID. Der Config-Ordner muss auf dem Host diesem User gehören:

```bash
chown -R 1000:1000 ./config/seerr
```

## 3. Dienste verknüpfen (API-Keys)

Reihenfolge: Prowlarr → Radarr/Sonarr → Seerr → Jellyfin.

### 3.1 Radarr & Sonarr: API-Keys holen
- Radarr: `http://127.0.0.1:7878` → **Settings → General** → API Key kopieren.
- Sonarr: `http://127.0.0.1:8989` → **Settings → General** → API Key kopieren.

### 3.2 Prowlarr: Apps verbinden
- Prowlarr: `http://127.0.0.1:9696` → **Settings → Apps → Add Application**.
- **Radarr**: Server `http://radarr:7878`, API Key aus Radarr.
- **Sonarr**: Server `http://sonarr:8989`, API Key aus Sonarr.
- Jeweils **Test** → **Save**.

### 3.3 Seerr mit Jellyfin verbinden
- Beim Seerr-Setup Jellyfin-URL `http://jellyfin:8096` und ein Jellyfin-Admin-Konto angeben.
- Danach in Seerr: **Settings → General** → API Key kopieren (für optionale Jellyfin-Plugins).

### 3.4 Seerr mit Radarr/Sonarr verbinden
- In Seerr unter **Settings → Services**:
  - Radarr: `http://radarr:7878` + API Key
  - Sonarr: `http://sonarr:8989` + API Key

## 4. Übersicht: Lokal & Tailnet

### Lokal (Host `127.0.0.1`)
| Dienst | URL |
|---|---|
| Jellyfin | http://127.0.0.1:8096 |
| qBittorrent (via Gluetun) | http://127.0.0.1:8081 |
| Radarr | http://127.0.0.1:7878 |
| Sonarr | http://127.0.0.1:8989 |
| Prowlarr | http://127.0.0.1:9696 |
| Seerr | http://127.0.0.1:5055 |
| Immich | http://127.0.0.1:2283 |
| FileBrowser | http://127.0.0.1:8082 |
| Tdarr | http://127.0.0.1:8265 |
| Portainer | http://127.0.0.1:9000 |
| Downtify | http://127.0.0.1:8000 |
| IPTV-EPG | http://127.0.0.1:3000 |

### Tailscale Funnel (öffentlich, HTTPS 443)
| Pfad | Ziel |
|---|---|
| `/jellyfin` | http://127.0.0.1:8096 |
| `/downtify` | http://127.0.0.1:8000 |
| `/seerr` | http://127.0.0.1:5055 |
| `/immich` | http://127.0.0.1:2283 |

### Tailscale Serve (nur Tailnet, HTTPS 8443)
| Pfad | Ziel |
|---|---|
| `/epg` | http://127.0.0.1:3000 |
| `/radarr` | http://127.0.0.1:7878 |
| `/sonarr` | http://127.0.0.1:8989 |
| `/prowlarr` | http://127.0.0.1:9696 |
| `/tdarr` | http://127.0.0.1:8265 |
| `/qbittorrent` | http://127.0.0.1:8081 |
| `/filebrowser` | http://127.0.0.1:8082 |
| `/portainer` | http://127.0.0.1:9000 |

### Docker-intern (Service-zu-Service)
| Dienst | Host | Port |
|---|---|---|
| qBittorrent WebUI | `gluetun` | `8080` |
| Radarr | `radarr` | `7878` |
| Sonarr | `sonarr` | `8989` |
| Prowlarr | `prowlarr` | `9696` |
| Jellyfin | `jellyfin` | `8096` |
| Seerr | `seerr` | `5055` |
| Immich | `immich-server` | `2283` |
| IPTV-EPG | `iptv-epg` | `3000` |
```
