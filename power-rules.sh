#!/bin/bash
# power-rules.sh – Listet alle aktiven Sleep/Poweroff-Regeln als Tabelle auf
# Für Debian + GNOME

echo -e "\n🔋  AKTIVE SLEEP- / POWEROFF-REGELN  🔋\n"

# 1. systemd-Inhibitoren (was blockiert Sleep/Shutdown?)
echo "── 1. systemd-Inhibitoren (Blockaden) ──"
systemd-inhibit --list --no-pager 2>/dev/null | column -t -s $'\t'
echo

# 2. systemd-Timer (geplante Sleep/Poweroff-Aktionen)
echo "── 2. systemd-Timer ──"
systemctl list-timers --all --no-pager 2>/dev/null | column -t
echo

# 3. GNOME-Energieeinstellungen (gsettings)
echo "── 3. GNOME-Energieeinstellungen ──"
gsettings list-recursively org.gnome.settings-daemon.plugins.power 2>/dev/null | \
    grep -E 'sleep-inactive|idle-delay|power-button|suspend' | column -t
echo

# 4. GNOME-Session-Idle-Delay (Bildschirmschoner/Idle)
echo "── 4. GNOME-Session-Idle ──"
gsettings get org.gnome.desktop.session idle-delay 2>/dev/null | \
    awk '{print "idle-delay (Sekunden): " $0}'
echo

# 5. Cron-Jobs (alle Benutzer)
echo "── 5. Cron-Jobs ──"
for user in $(cut -f1 -d: /etc/passwd); do
    crontab -l -u "$user" 2>/dev/null | grep -v '^#' | grep -v '^$' | \
        sed "s/^/[$user] /"
done | column -t
echo

# 6. at-Jobs (einmalige geplante Aktionen)
echo "── 6. at-Jobs ──"
atq 2>/dev/null | column -t
echo

# 7. Geplante Shutdowns (systemd)
echo "── 7. Geplante Shutdowns ──"
if [ -f /run/systemd/shutdown/scheduled ]; then
    cat /run/systemd/shutdown/scheduled | column -t
else
    echo "Keine geplanten Shutdowns gefunden."
fi
echo

# 8. X11-DPMS-Einstellungen (nur falls X11 läuft)
echo "── 8. X11-DPMS (Standby/Suspend-Zeiten) ──"
if command -v xset &>/dev/null && [ -n "$DISPLAY" ]; then
    xset q 2>/dev/null | grep -A2 'DPMS' | column -t
else
    echo "xset nicht verfügbar oder keine X11-Sitzung."
fi
echo

# 9. logind-Idle-Hinweise (optional)
echo "── 9. logind-Idle-Hinweise ──"
loginctl show-session $(loginctl | awk '/tty|seat/ {print $1; exit}') -p IdleHint -p IdleSinceHint 2>/dev/null
echo

echo -e "✅  Fertig. Alle aktiven Regeln wurden aufgelistet.\n"
