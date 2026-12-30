# jellyfin-media-stack

Kurze Einrichtungshilfe

<details>
<summary>Mullvad WireGuard (Gluetun)</summary>

[https://mullvad.net](https://mullvad.net)
mit Kontonummer einloggen
**>WireGuard-Konfigurationsgenerator** klicken
Plattform wählen (z. B. Linux)
**>Generate key** klicken
Land/Stadt/Server auswählen und `.conf` herunterladen.
Aus der `.conf` in `.env` übernehmen:
- `PrivateKey` → `MULLVAD_WG_PRIVATE_KEY`
- `Address` (IPv4, z. B. `10.x.x.x/32`) → `MULLVAD_WG_ADDRESS`

> Der Key ist serverunabhängig; der tatsächliche Standort wird in Gluetun über `SERVER_COUNTRIES` gesetzt

</details>

<details>
<summary>Seerr-Rechte setzen</summary>

Seerr läuft als `node`-User (UID 1000) und unterstützt kein PUID/PGID. Der Config-Ordner muss auf dem Host diesem User gehören:

```bash
chown -R 1000:1000 ./config/seerr
```

</details>

<details>
<summary>Dienste verknüpfen (API-Keys)</summary>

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

</details>

<details>
<summary>Übersicht: Lokal & Tailnet</summary>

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

</details>



### qBittorrent einrichten & verbinden

1. **Temporäres Passwort holen**:
   ```bash
   docker logs qbittorrent | grep -i "temporary password"
   ```
2. **WebUI öffnen**: `http://127.0.0.1:8081` → mit `admin` + temporärem Passwort einloggen → Passwort in **Einstellungen → WebUI** ändern.
3. **VPN-Bindung in qBittorrent setzen** (**Einstellungen → Erweitert**):
   - Netzwerkschnittstelle: `tun0` (Fallback bei Verbindungsproblemen: `Beliebiges Interface`)
   - Optionale IP-Adresse: `Alle IPv4`
4. **Kategorien anlegen** (**Torrents → Kategorien**): `radarr` und `sonarr`.
5. **In Radarr/Sonarr eintragen** (**Settings → Download Clients → qBittorrent**):
   - Host: `gluetun`
   - Port: `8080`
   - Benutzername/Passwort: aus qBittorrent
   - Category: `radarr` bzw. `sonarr`

---

### Weitere einmalige/externe Schritte

- **Host-Rechte für `./config`, `./data` und `${MEDIA}`**:
  ```bash
  chown -R ${PUID}:${PGID} ./config ./data
  ```
- **Immich-Backup ergänzen**: Die Postgres-Daten liegen unter `./data/immich/postgres` und werden vom `backup`-Container **nicht** erfasst. Regelmäßig dumpen (z. B. per Cron auf dem Host):
  ```bash
  docker exec immich-postgres pg_dump -U "${DB_USERNAME}" "${DB_DATABASE_NAME}" > ./config/immich/db.sql
  ```
- **FileBrowser**: Erster Login unter `http://127.0.0.1:8082` (`admin`/`admin`), Passwort sofort ändern.
- **Jellyfin-Mediatheken**: Nach dem Assistenten `/media/movies` und `/media/tv` hinzufügen.
- **IPTV-EPG Output prüfen**: Falls der Container standardmäßig nicht nach `/epg/output` schreibt, Startbefehl/Argument in Compose auf `--output=/epg/output/guide.xml` setzen, sonst bleibt `./data/iptv-epg` leer.
- **Tokens in `.env`**: `TS_AUTHKEY` (Tailscale Admin → Settings → Keys), `CLOUDFLARE_API_KEY` (Cloudflare Zero Trust → Tunnel-Token), `TDARR_API_KEY` (Tdarr WebUI → Settings → API) vor dem Start eintragen.

<details>
<summary>Hier klicken zum Ausklappen</summary>

Inhalt hier (Markdown geht, wenn eine Leerzeile nach `</summary>` steht).

</details>
