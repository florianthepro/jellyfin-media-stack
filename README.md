> [!NOTE]
> Dieses README beschreibt die Einrichtung des Docker-Stacks, die Jellyfin-Einstellungen und die Wartung.

> [!IMPORTANT]
> **Für die Einbindung der Medien via Internxt siehe [SETUP-RCLONE.md](./SETUP-RCLONE.md).**
> 
> Die Medien werden über das **rclone Docker Volume Plugin** als natives Docker-Volume (`internxt-media`) eingebunden. Es wird kein NFS-Host-Mount mehr benötigt.

# JFMS – Jellyfin Media Stack

Stack: Jellyfin · Tdarr · IPTV-EPG · Portainer · Cloudflared · Backup  
Storage: Docker-Volume `internxt-media` (rclone Plugin)

---

## Setup Docker Stack

**1. Voraussetzungen & Docker installieren:**
```bash
sudo apt update && sudo apt install -y curl docker.io docker-compose-plugin micro fuse3
sudo systemctl enable --now docker
```

**2. Projektverzeichnis vorbereiten:**
```bash
sudo mkdir -p /opt/jfms && sudo chown $USER:$USER /opt/jfms && cd /opt/jfms
```

**3. Docker-Konfiguration beziehen:**
```bash
curl -fsSL https://raw.githubusercontent.com/florianthepro/jellyfin-media-stack/main/src/docker/compose.yaml -o /opt/jfms/compose.yaml
curl -fsSL https://raw.githubusercontent.com/florianthepro/jellyfin-media-stack/main/src/docker/beispiel.env -o /opt/jfms/.env
sudo chmod 600 /opt/jfms/.env
```

**4. rclone Plugin & Volume einrichten:**
*Folge der Anleitung in [SETUP-RCLONE.md](./SETUP-RCLONE.md), um das Docker-Plugin zu installieren und das Volume `internxt-media` zu erstellen.*

**5. `.env` anpassen:**
```bash
sudo micro /opt/jfms/.env
```
Trage hier deine API-Keys, `PUID`, `PGID` und `TZ` ein. 
*Hinweis: `MEDIA` steht standardmäßig auf `internxt-media`. Dies ist der Name des Docker-Volumes, nicht ein Dateipfad!*

**6. Stack starten:**
```bash
cd /opt/jfms && sudo docker compose up -d
```

---

## Wichtige Einstellungen in Jellyfin

### Echtzeitüberwachung deaktivieren
Da es sich um ein Netzwerk-Dateisystem handelt, **muss** die Echtzeitüberwachung deaktiviert werden, da sonst Endlos-Scans und massive Log-Fehler auftreten:
`Dashboard → Bibliothek → [Bibliothek] → Echtzeitüberwachung AUS`
*(Gilt für jede Bibliothek einzeln).*

### IPTV / M3U-Tuner
Die Konfigurationsdatei (`channels.xml`) für den IPTV-EPG-Container liegt nicht im rclone-Volume, sondern lokal unter `/opt/jfms/data/iptv-epg/public/channels.xml`, damit der EPG-Generator sie zuverlässig beschreiben kann. In Jellyfin selbst wird der Tuner ganz normal über die M3U-URL eingebunden.

---

## Manuelle Befehle (Wartung & Fehlerbehebung)

### Backup wiederherstellen

**Schritt 1:** Backup in ein temporäres Verzeichnis entpacken
```bash
export BACKUP_FILE=/opt/jfms/backup/jfms-config-YYYYMMDD-HHMMSS.tar
sudo rm -rf /tmp/jfms-restore && sudo mkdir -p /tmp/jfms-restore
sudo tar -xf "$BACKUP_FILE" -C /tmp/jfms-restore
```

**Schritt 2:** Kettenbefehl zum Einspielen und Neustart
> [!CAUTION]
> Löscht vor dem Einspielen alle Container des JFMS-Stacks.
```bash
export BACKUP_FILE=/opt/jfms/backup/jfms-config-YYYYMMDD-HHMMSS.tar && \
cd /opt/jfms && \
echo ">>> 1. Force-Reset..." && \
sudo docker compose down --remove-orphans || true && \
echo ">>> 2. Dateien wiederherstellen..." && \
sudo cp -a /tmp/jfms-restore/config/* ./config/ && \
sudo cp -a /tmp/jfms-restore/compose.yaml ./compose.yaml && \
sudo cp -a /tmp/jfms-restore/.env ./.env && \
sudo chown -R 1000:1000 ./config/jellyfin && \
echo ">>> 3. Stack starten..." && \
sudo docker compose up -d --force-recreate
```
*Hinweis: Die `rclone.conf` wird über das Plugin verwaltet und muss bei einem kompletten System-Restore manuell unter `/var/lib/docker-plugins/rclone/config/rclone.conf` wiederhergestellt werden.*

### Manuelles Backup
```bash
sudo docker compose -f /opt/jfms/compose.yaml exec backup /usr/local/bin/backup.sh
sudo docker logs jfms-backup --tail 50
ls -lt /opt/jfms/backup/*.tar | head
```

### rclone Plugin Fehlerbehebung
```bash
# Plugin-Status prüfen
sudo docker plugin ls

# Falls Container den Mount verloren haben (z.B. nach einem Host-Reboot)
sudo docker compose restart jellyfin tdarr

# VFS-Cache des Plugins leeren (bei "Max space used"-Fehlern)
sudo docker compose down
sudo rm -rf /var/lib/docker-plugins/rclone/cache/*
sudo docker compose up -d
```
```

---

### 📄 2. Die neue `SETUP-RCLONE.md`

Ersetze den Inhalt von `SETUP-RCLONE.md` mit dieser Plugin-spezifischen Anleitung:

```markdown
# rclone Docker Volume Plugin (Internxt)

Diese Anleitung beschreibt die Einbindung von Internxt als natives Docker-Volume über das offizielle rclone Docker Volume Plugin. Es wird **kein** NFS-Mount und **kein** systemd-Service auf dem Host mehr benötigt.

## 1. Voraussetzungen
Stelle sicher, dass `fuse3` auf dem Host installiert ist:
```bash
sudo apt update && sudo apt install -y fuse3
```

## 2. rclone-Konfiguration vorbereiten
Erstelle die rclone-Konfiguration für Internxt (falls noch nicht geschehen):
```bash
rclone config
# Name: internxt
# Typ: internxt
# (Folge den Anweisungen für Login/Passwort)
```

Da Docker-Plugins isoliert laufen, müssen wir die Config an einen sicheren Ort kopieren:
```bash
sudo mkdir -p /var/lib/docker-plugins/rclone/config
sudo mkdir -p /var/lib/docker-plugins/rclone/cache
sudo cp ~/.config/rclone/rclone.conf /var/lib/docker-plugins/rclone/config/rclone.conf
sudo chmod 600 /var/lib/docker-plugins/rclone/config/rclone.conf
```

## 3. Plugin installieren
```bash
sudo docker plugin install rclone/docker-volume-rclone:amd64 \
  args="-v" --alias rclone --grant-all-permissions
```
Prüfe, ob das Plugin läuft (`ENABLED true`):
```bash
sudo docker plugin ls
```

## 4. Docker-Volume erstellen
Hier wird das Volume erstellt und direkt auf den Ordner `media` im Internxt-Account beschränkt:
```bash
sudo docker volume create internxt-media \
  -d rclone \
  -o remote=internxt:media \
  -o vfs-cache-mode=full \
  -o vfs-cache-max-size=50G \
  -o allow-other=true
```

**Erklärung der Parameter:**
*   `remote=internxt:media`: Zeigt exakt auf den Ordner `/media` in der Internxt-Cloud.
*   `vfs-cache-mode=full`: Zwingend erforderlich, damit Jellyfin und Tdarr schreiben können.
*   `vfs-cache-max-size=50G`: Begrenzt den lokalen Cache auf 50 GB (verhindert, dass die Host-Festplatte vollläuft).
*   `allow-other=true`: Erlaubt den Zugriff durch die Docker-Container.

## 5. Testen
```bash
# Kurzer Test, ob das Volume die richtigen Daten liefert:
sudo docker run --rm -v internxt-media:/data alpine:3.20 ls /data
```
```

---

### 📄 3. Änderungen an `src/docker/compose.yaml`

Entferne in deiner Repo-Datei den `rclone-gui`-Service komplett. Passe außerdem die Volumes bei Jellyfin und Tdarr an (keine Sub-Paths mehr) und entferne den rclone-Mount beim Backup.

Die finale Version der `compose.yaml` im Repo sollte so aussehen:

```yaml
name: jellyfin-media-stack
services:
  seerr:
    image: ghcr.io/seerr-team/seerr:latest
    container_name: seerr
    init: true
    environment:
      TZ: "${TZ}"
    ports:
      - "5055:5055"
    volumes:
      - "./config/seerr:/app/config"
    restart: unless-stopped
  portainer:
    image: portainer/portainer-ce:lts
    container_name: portainer
    volumes:
      - "/var/run/docker.sock:/var/run/docker.sock"
      - "./config/portainer:/data"
    restart: always
  cloudflared:
    profiles: [always-active]
    image: cloudflare/cloudflared:latest
    container_name: cloudflared
    command: ["tunnel", "--no-autoupdate", "run", "--token", "${CLOUDFLARE_API_KEY}"]
    extra_hosts: ["host.docker.internal:host-gateway"]
    restart: always
  jellyfin:
    image: jellyfin/jellyfin:latest
    container_name: jellyfin
    environment: {TZ: "${TZ}"}
    volumes:
      - "./config/jellyfin/config:/config"
      - "./data/jellyfin/cache:/cache"
      - "${MEDIA}:/media:rw"
      - "./config/jellyfin/livetv/channels:/livetv/channels"
    restart: unless-stopped
  tdarr:
    image: ghcr.io/haveagitgat/tdarr:latest
    container_name: tdarr
    environment: {TZ: "${TZ}", PUID: "${PUID}", PGID: "${PGID}", serverIP: "0.0.0.0", serverPort: "8266", webUIPort: "8265", internalNode: "true", inContainer: "true", auth: "true", apiKey: "${TDARR_API_KEY}"}
    cpus: "0.7"
    volumes:
      - "./config/tdarr/server:/app/server"
      - "./config/tdarr/configs:/app/configs"
      - "./data/tdarr/logs:/app/logs"
      - "./data/tdarr/temp:/temp"
      - "${MEDIA}:/media:rw"
    restart: unless-stopped
  iptv-epg:
    image: ghcr.io/iptv-org/epg:master
    container_name: iptv-epg
    environment: {TZ: "${TZ}", CRON_SCHEDULE: "30 2 * * *", DAYS: "7", RUN_AT_STARTUP: "true"}
    volumes:
      - "./data/iptv-epg/public:/epg/public"
      - "${IPTV_CHANNELS_XML}:/epg/public/channels.xml:ro"
    restart: unless-stopped
  backup:
    image: alpine:3.20
    container_name: jfms-backup
    entrypoint: ["/bin/sh", "/entrypoint.sh"]
    environment:
      TZ: "${TZ}"
    volumes:
      - "./config/backup/entrypoint.sh:/entrypoint.sh:ro"
      - "./config/backup/backup.sh:/usr/local/bin/backup.sh:ro"
      - "./config:/backup-src/config:ro"
      - "./compose.yaml:/backup-src/compose.yaml:ro"
      - "./.env:/backup-src/.env:ro"
      - "${BACKUP_DIR}:/backup-dest"
    restart: unless-stopped
volumes:
  internxt-media:
    external: true
```

---

### 📄 4. Änderungen an `src/docker/beispiel.env`

Entferne die veralteten rclone-Variablen und passe die Pfade an:

```env
NAME=jellyfin-media-stack
PUID=1000
PGID=1000
TZ=Europe/Berlin

# WICHTIG: Dies ist der Name des Docker-Volumes, KEIN Dateipfad!
MEDIA=internxt-media

# Lokaler Pfad für die IPTV-Konfiguration
IPTV_CHANNELS_XML=/opt/jfms/data/iptv-epg/public/channels.xml

# Lokaler Pfad für Backups (Nicht auf das rclone-Volume legen!)
BACKUP_DIR=/opt/jfms/backup/

CLOUDFLARE_API_KEY=
TDARR_API_KEY=
```
