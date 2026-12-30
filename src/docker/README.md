# Kurze Einrichtungshilfe

Test Space
```
sudo echo "" && clear && echo "${USER}@$(hostname -s):$(pwd)\$" && sudo bash -c 'gb(){ awk -v b="${1:-0}" "BEGIN{printf \"%.2f\",b/1024^3}"; }; pct(){ awk -v u="${1:-0}" -v t="${2:-0}" "BEGIN{printf \"%.1f\",(t>0?u*100/t:0)}"; }; declare -A seen; parts=(); while IFS= read -r line; do eval "$line"; src="${SOURCE%%\[*}"; [[ $src == /dev/* && -z "${seen[$src]:-}" ]] || continue; seen[$src]=1; parts+=("$src|$TARGET|$SIZE|$USED"); done < <(findmnt -P -b -n -o SOURCE,TARGET,SIZE,USED); md=-1; mds=""; mp=-1; mps=""; mf=-1; mfs=""; for d in $(lsblk -dbrno NAME,TYPE | awk "\$2==\"disk\"{print \$1}"); do dsize=$(lsblk -dbrno SIZE /dev/$d); dparts=(); for p in "${parts[@]}"; do IFS="|" read -r src tgt size used <<< "$p"; disk=$(lsblk -sr -o NAME,TYPE "$src" 2>/dev/null | awk "\$2==\"disk\"{print \$1; exit}"); [[ "$disk" == "$d" ]] && dparts+=("$p"); done; dused=0; for p in "${dparts[@]}"; do IFS="|" read -r src tgt size used <<< "$p"; dused=$((dused+used)); done; dp=$(pct $dused $dsize); if awk -v a="$dp" -v b="$md" "BEGIN{exit (a>b)?0:1}"; then md=$dp; mds="/dev/$d ($(gb $dused)/$(gb $dsize) GB)"; fi; echo "/dev/$d  ($(gb $dsize) GB, $(pct $dused $dsize)%)"; np=${#dparts[@]}; for i in "${!dparts[@]}"; do IFS="|" read -r src tgt size used <<< "${dparts[$i]}"; if (( i == np - 1 )); then pprefix="└── "; cprefix="    "; else pprefix="├── "; cprefix="│   "; fi; pp=$(pct $used $size); if awk -v a="$pp" -v b="$mp" "BEGIN{exit (a>b)?0:1}"; then mp=$pp; mps="$src ($tgt)"; fi; echo "${pprefix}${src} → ${tgt}  [${pp}% | $(gb $used)/$(gb $size) GB]"; folders=(); while IFS="|" read -r sz pth; do folders+=("$sz|$pth"); done < <(du -x -B1 --max-depth=1 "$tgt" 2>/dev/null | awk -F"\t" -v t="$tgt" "\$2 != t {print \$1\"|\"\$2}" | sort -t"|" -k1,1 -rn | head -n 5); nf=${#folders[@]}; for j in "${!folders[@]}"; do IFS="|" read -r sz pth <<< "${folders[$j]}"; if (( j == nf - 1 )); then fprefix="└── "; else fprefix="├── "; fi; fp=$(pct $sz $size); if awk -v a="$fp" -v b="$mf" "BEGIN{exit (a>b)?0:1}"; then mf=$fp; mfs="$pth ($(gb $sz) GB)"; fi; echo "${cprefix}${fprefix}${pth}  ($(gb $sz) GB, ${fp}%)"; done; done; done; echo; echo "=== Zusammenfassung (höchste Belegung in %) ==="; echo "Laufwerk:  $mds  [${md}%]"; echo "Partition: $mps  [${mp}%]"; echo "Ordner:    $mfs  [${mf}% der Partition]"'
```

### Rechte setzen

Host-Rechte für `./config`, `./data` und `${MEDIA}`:
```bash
chown -R ${PUID}:${PGID} ./config ./data
```

Seerr läuft als `node`-User (UID 1000) und unterstützt kein PUID/PGID. Config-Ordner auf dem Host zuweisen:
```bash
chown -R 1000:1000 ./config/seerr
```

---

#### Mullvad WireGuard (Gluetun)

[mullvad.net](https://mullvad.net) öffnen → mit Kontonummer einloggen → WireGuard-Konfigurationsgenerator → Plattform wählen (z. B. Linux) → Generate key → Land/Stadt/Server auswählen → `.conf` herunterladen.  
Aus der `.conf` in `.env` übernehmen: `PrivateKey` → `MULLVAD_WG_PRIVATE_KEY`, `Address` (IPv4, z. B. `10.x.x.x/32`) → `MULLVAD_WG_ADDRESS`.  
Der Key ist serverunabhängig; der tatsächliche Standort wird in Gluetun über `SERVER_COUNTRIES` gesetzt.

### qBittorrent einrichten & verbinden

Temporäres Passwort holen:
```bash
docker logs qbittorrent | grep -i "temporary password"
```

`http://127.0.0.1:8081` öffnen → Login `admin` + temporäres Passwort → Passwort in Einstellungen → WebUI ändern.  
Einstellungen → Erweitert: Netzwerkschnittstelle `tun0` (Fallback bei Verbindungsproblemen: `Beliebiges Interface`).  
In Radarr/Sonarr unter Settings → Download Clients → qBittorrent: Host `gluetun`, Port `8080`, API Key/Benutzername/Passwort aus qBittorrent.

---

### Dienste verknüpfen (API-Keys)

Reihenfolge: Prowlarr → Radarr/Sonarr → Seerr → Jellyfin.

Radarr `http://127.0.0.1:7878` → Settings → General → API Key kopieren.  
Sonarr `http://127.0.0.1:8989` → Settings → General → API Key kopieren.

Prowlarr `http://127.0.0.1:9696` → Settings → Apps → Add Application: Radarr `http://radarr:7878` + API Key, Sonarr `http://sonarr:8989` + API Key, jeweils Test → Save.

Seerr-Setup: Jellyfin-URL `http://jellyfin:8096` + Jellyfin-Admin-Konto. Danach Seerr Settings → General → API Key kopieren.  
Seerr Settings → Services: Radarr `http://radarr:7878` + API Key, Sonarr `http://sonarr:8989` + API Key.

---

### FileBrowser

`http://127.0.0.1:8082` → `admin`/`admin` → Passwort sofort ändern.

---

### Übersicht: Lokal & Tailnet

#### Lokal (Host `127.0.0.1`)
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

#### Tailscale Funnel (öffentlich, HTTPS 443)
| Pfad | Ziel |
|---|---|
| `/jellyfin` | http://127.0.0.1:8096 |
| `/downtify` | http://127.0.0.1:8000 |
| `/seerr` | http://127.0.0.1:5055 |
| `/immich` | http://127.0.0.1:2283 |

#### Tailscale Serve (nur Tailnet, HTTPS 8443)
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

#### Docker-intern (Service-zu-Service)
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

<!--
- **Immich-Backup ergänzen**: Die Postgres-Daten liegen unter `./data/immich/postgres` und werden vom `backup`-Container **nicht** erfasst. Regelmäßig dumpen (z. B. per Cron auf dem Host):
  ```bash
  docker exec immich-postgres pg_dump -U "${DB_USERNAME}" "${DB_DATABASE_NAME}" > ./config/immich/db.sql
  ```
  -->
