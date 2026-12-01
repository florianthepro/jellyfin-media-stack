<!--ToDo: 1: prüfen ob alles u.a. backup/rclone in github passt 2: backup soll auch in rclone ordner landen 3: final prüfen/anpassen
clean alle sachen machen
-->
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
#### channels.xml` lokal kopiren
```
cd /opt/jfms && sudo mkdir -p ./config/iptv-epg/public && sudo curl -fL "https://raw.githubusercontent.com/florianthepro/jellyfin-media-stack/main/src/livetv/channels.xml" -o ./config/iptv-epg/public/channels.xml.tmp && sudo test -s ./config/iptv-epg/public/channels.xml.tmp && sudo mv -f ./config/iptv-epg/public/channels.xml.tmp ./config/iptv-epg/public/channels.xml && sudo docker compose stop iptv-epg && sudo docker compose rm -f iptv-epg && sudo rm -f ./config/iptv-epg/public/guide.xml ./config/iptv-epg/public/guide.xml.gz && sudo docker compose pull iptv-epg && sudo docker compose up -d --force-recreate --no-deps iptv-epg && sudo docker compose logs --tail=100 -f iptv-epg
```
```
cd /opt/jfms && sudo mkdir -p ./config/iptv-epg/public && sudo curl -fL "https://raw.githubusercontent.com/florianthepro/jellyfin-media-stack/main/src/livetv/channels_v3.xml" -o ./config/iptv-epg/public/ channels_v3.xml.tmp && sudo test -s ./config/iptv-epg/public/ channels_v3.xml.tmp && sudo mv -f ./config/iptv-epg/public/ channels_v3.xml.tmp ./config/iptv-epg/public/ channels_v3.xml && sudo docker compose stop iptv-epg && sudo docker compose rm -f iptv-epg && sudo rm -f ./config/iptv-epg/public/guide.xml ./config/iptv-epg/public/guide.xml.gz && sudo docker compose pull iptv-epg && sudo docker compose up -d --force-recreate --no-deps iptv-epg && sudo docker compose logs --tail=100 -f iptv-epg
```
#### M3U Tuner URL
```
https://raw.githubusercontent.com/florianthepro/jellyfin-media-stack/main/src/livetv/channels.m3u
```
#### XMLTV URL
```
http://iptv-epg:3000/guide.xml
```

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
