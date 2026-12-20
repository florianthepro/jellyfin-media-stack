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
