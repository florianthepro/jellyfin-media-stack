# Setup – rclone Docker Volume Plugin (Internxt)

Dieses Dokument beschreibt die Einbindung der Internxt-Cloud als **natives Docker-Volume** über das offizielle rclone Docker Volume Plugin. 
Es wird **kein** NFS-Mount, **kein** systemd-Service und **kein** Host-Verzeichnis (`/mnt/internxt`) mehr benötigt. Docker verwaltet den Mount isoliert im Hintergrund.

## 1. Voraussetzungen
Stelle sicher, dass Docker und `fuse3` auf dem Host installiert sind:
```bash
sudo apt update && sudo apt install -y fuse3 curl
```
*(Hinweis: `nfs-common` wird für diesen Ansatz nicht mehr benötigt und kann entfernt werden.)*

## 2. rclone-Konfiguration vorbereiten
Erstelle die rclone-Konfiguration für Internxt (falls noch nicht geschehen):
```bash
rclone config
# Name: internxt
# Typ: internxt
# (Folge den Anweisungen für Login/Passwort und 2FA)
```

Da Docker-Plugins isoliert laufen, müssen wir die Config an einen sicheren Ort kopieren, den das Plugin lesen darf. Zusätzlich legen wir die benötigten Plugin-Verzeichnisse an:
```bash
sudo mkdir -p /var/lib/docker-plugins/rclone/config
sudo mkdir -p /var/lib/docker-plugins/rclone/cache

# Config kopieren und Rechte setzen
sudo cp ~/.config/rclone/rclone.conf /var/lib/docker-plugins/rclone/config/rclone.conf
sudo chmod 600 /var/lib/docker-plugins/rclone/config/rclone.conf
```

## 3. Plugin installieren
Installiere das offizielle rclone-Plugin. Der Parameter `--grant-all-permissions` erlaubt dem Plugin den Zugriff auf `/dev/fuse` und die eben erstellten Verzeichnisse:
```bash
sudo docker plugin install rclone/docker-volume-rclone:amd64 \
  args="-v" --alias rclone --grant-all-permissions
```

Prüfe, ob das Plugin aktiviert ist (`ENABLED true`):
```bash
sudo docker plugin ls
```

## 4. Docker-Volume erstellen
Hier wird das Docker-Volume erstellt und direkt auf den Ordner `media` im Internxt-Account beschränkt:
```bash
sudo docker volume create internxt-media \
  -d rclone \
  -o remote=internxt:media \
  -o vfs-cache-mode=full \
  -o vfs-cache-max-size=50G \
  -o allow-other=true
```

**Erklärung der Parameter:**
*   `remote=internxt:media`: Zeigt exakt auf den Ordner `/media` in der Internxt-Cloud (nicht auf den Account-Root).
*   `vfs-cache-mode=full`: Zwingend erforderlich, damit Jellyfin und Tdarr Schreibzugriff haben.
*   `vfs-cache-max-size=50G`: Begrenzt den lokalen Cache auf 50 GB (verhindert, dass die Host-Festplatte vollläuft).
*   `allow-other=true`: Erlaubt den Zugriff durch die Docker-Container (Jellyfin/Tdarr).

## 5. Überprüfung
Teste kurz, ob das Volume die richtigen Daten aus Internxt liefert:
```bash
sudo docker run --rm -v internxt-media:/data alpine:3.20 ls /data
```
Du solltest nun den Inhalt deines Internxt-Ordners `media` sehen (z.B. `backup`, `jellyfin`, `livetv`, `tdarr`).

## 6. Wartung & Fehlerbehebung
*   **Nach einem Host-Reboot:** Wenn Container den Mount verloren haben (z.B. `transport endpoint is not connected`), müssen nur die betroffenen Container neu gestartet werden:
    ```bash
    cd /opt/jfms && sudo docker compose restart jellyfin tdarr
    ```
*   **Cache leeren:** Bei Platzproblemen kann der VFS-Cache des Plugins geleert werden:
    ```bash
    sudo docker compose down
    sudo rm -rf /var/lib/docker-plugins/rclone/cache/*
    sudo docker compose up -d
    ```
