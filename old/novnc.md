**Der SSH-Befehl für die Verbindung mit einem noVNC-Setup auf Debian ist `ssh -L 6080:localhost:6080 benutzer@server-ip`.** Damit leitest du den noVNC-Port vom Server auf deinen Rechner um, ohne ihn öffentlich freizugeben.

### Schritte auf dem Server (Debian)

1. Pakete installieren:
   ```bash
   sudo apt update
   sudo apt install novnc websockify tigervnc-standalone-server
   ```
2. VNC-Passwort setzen (als normaler Benutzer, nicht root):
   ```bash
   vncpasswd
   ```

```
U=benutzer; sudo tee /etc/systemd/system/vncserver@.service >/dev/null <<EOF
[Unit]
Description=TigerVNC Server auf Display %i
After=network.target

[Service]
Type=forking
User=$U
WorkingDirectory=/home/$U
PIDFile=/home/$U/.vnc/%H:%i.pid
ExecStartPre=-/usr/bin/vncserver -kill :%i
ExecStart=/usr/bin/vncserver :%i -localhost yes
ExecStop=/usr/bin/vncserver -kill :%i
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
sudo tee /etc/systemd/system/novnc.service >/dev/null <<EOF
[Unit]
Description=noVNC über websockify
After=network.target vncserver@1.service
Requires=vncserver@1.service

[Service]
Type=simple
ExecStart=/usr/bin/websockify --web /usr/share/novnc/ 6080 localhost:5901
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload && sudo systemctl enable --now vncserver@1.service novnc.service && sudo systemctl status --no-pager vncserver@1.service novnc.service
```
3. VNC-Server auf Display 1 (Port 5901) starten:
   ```bash
   vncserver :1
   ```
4. noVNC über websockify starten (Port 6080 leitet auf VNC-Port 5901 weiter):
   ```bash
   websockify --web /usr/share/novnc/ 6080 localhost:5901
   ```

### Verbindung vom eigenen Rechner

Öffne auf deinem Rechner ein Terminal und verbinde dich mit dem Tunnel:
```bash
ssh -L 6080:localhost:6080 benutzer@server-ip
```

Danach rufst du im Browser `http://localhost:6080/vnc.html` auf und gibst das VNC-Passwort ein.

### Hinweise

- Der Port 6080 sollte nicht direkt aus dem Internet erreichbar sein. Der SSH-Tunnel ist der sichere Weg.
- Wenn du den Tunnel dauerhaft brauchst, kannst du websockify als systemd-Dienst einrichten, damit es nach einem Neustart automatisch läuft.
- Falls du statt `vncserver :1` einen bereits laufenden Desktop (z. B. x11vnc) freigeben willst, passt der Port 5900 und du tauschst nur die Ziel-Adresse in websockify aus.

Welche VNC-Software nutzt du auf dem Server (TigerVNC, x11vnc oder etwas anderes)? Dann kann ich dir die Konfiguration genauer zuschneiden.
