#!/usr/bin/env python3
"""
power-manager.py – Saubere Verwaltung aller Sleep-/Poweroff-Regeln unter Debian + GNOME.

Erkennt alle aktiven Regeln (systemd, GNOME, logind, acpid, pm-utils, cron, at, …),
zeigt sie als Tabelle an und bietet ein globales Menü zur konsistenten Verwaltung.
"""

import subprocess
import os
import sys
import json
import configparser
from pathlib import Path
from typing import Dict, List, Tuple, Optional, Any


# ============================================================================
# Hilfsfunktionen
# ============================================================================

def run_command(cmd: List[str], check: bool = False) -> Tuple[int, str, str]:
    """Führt einen Befehl aus und gibt (returncode, stdout, stderr) zurück."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=check, timeout=10
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)


def read_file(path: Path) -> Optional[str]:
    """Liest eine Datei und gibt ihren Inhalt zurück, oder None bei Fehler."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def parse_systemd_conf(path: Path) -> Dict[str, str]:
    """Parst eine systemd-Konfigurationsdatei (INI-ähnlich)."""
    content = read_file(path)
    if not content:
        return {}
    cfg = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cfg.read_string(content)
    except Exception:
        return {}
    return dict(cfg.get("Sleep", {}))


# ============================================================================
# Regel-Erkennung
# ============================================================================

class RuleCollector:
    """Sammelt alle Sleep-/Poweroff-Regeln aus den verschiedenen Quellen."""

    def __init__(self):
        self.rules: List[Dict[str, Any]] = []

    def add_rule(self, source: str, key: str, value: str, description: str = ""):
        self.rules.append({
            "source": source,
            "key": key,
            "value": value,
            "description": description,
        })

    def collect_all(self):
        self._collect_systemd_sleep()
        self._collect_logind()
        self._collect_gnome_gsettings()
        self._collect_gdm_dconf()
        self._collect_systemd_inhibitors()
        self._collect_acpid()
        self._collect_pm_utils()
        self._collect_cron()
        self._collect_at()
        self._collect_autostart()

    def _collect_systemd_sleep(self):
        """Liest /etc/systemd/sleep.conf und Drop-Ins."""
        paths = [
            Path("/etc/systemd/sleep.conf"),
            Path("/etc/systemd/sleep.conf.d"),
        ]
        # Hauptdatei
        main = parse_systemd_conf(paths[0])
        for key, value in main.items():
            self.add_rule("systemd/sleep.conf", key, value)

        # Drop-Ins
        dropin_dir = paths[1]
        if dropin_dir.is_dir():
            for file in sorted(dropin_dir.glob("*.conf")):
                cfg = parse_systemd_conf(file)
                for key, value in cfg.items():
                    self.add_rule(f"systemd/sleep.conf.d/{file.name}", key, value)

    def _collect_logind(self):
        """Liest /etc/systemd/logind.conf und Drop-Ins."""
        keys = [
            "HandlePowerKey",
            "HandleSuspendKey",
            "HandleHibernateKey",
            "HandleLidSwitch",
            "HandleLidSwitchExternalPower",
            "HandleLidSwitchDocked",
            "IdleAction",
            "IdleActionSec",
        ]
        # Hauptdatei
        cfg = self._parse_logind(Path("/etc/systemd/logind.conf"))
        for key in keys:
            if key in cfg:
                self.add_rule("systemd/logind.conf", key, cfg[key])

        # Drop-Ins
        dropin_dir = Path("/etc/systemd/logind.conf.d")
        if dropin_dir.is_dir():
            for file in sorted(dropin_dir.glob("*.conf")):
                cfg = self._parse_logind(file)
                for key in keys:
                    if key in cfg:
                        self.add_rule(
                            f"systemd/logind.conf.d/{file.name}", key, cfg[key]
                        )

    @staticmethod
    def _parse_logind(path: Path) -> Dict[str, str]:
        content = read_file(path)
        if not content:
            return {}
        cfg = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            cfg.read_string(content)
        except Exception:
            return {}
        return dict(cfg.get("Login", {}))

    def _collect_gnome_gsettings(self):
        """Liest die relevanten GNOME-Energieeinstellungen des aktuellen Benutzers."""
        # Mapping: gsettings-Schlüssel -> Beschreibung
        keys = {
            "org.gnome.settings-daemon.plugins.power": [
                "sleep-inactive-ac-timeout",
                "sleep-inactive-ac-type",
                "sleep-inactive-battery-timeout",
                "sleep-inactive-battery-type",
                "power-button-action",
            ],
            "org.gnome.desktop.session": [
                "idle-delay",
            ],
            "org.gnome.desktop.screensaver": [
                "lock-enabled",
            ],
        }
        for schema, schema_keys in keys.items():
            for key in schema_keys:
                rc, out, _ = run_command(["gsettings", "get", schema, key])
                if rc == 0 and out:
                    self.add_rule(f"gsettings (Benutzer)", f"{schema} {key}", out)

    def _collect_gdm_dconf(self):
        """Liest systemweite dconf-Einstellungen für GDM und den Benutzer."""
        # GDM-spezifische dconf-Dateien
        gdm_dir = Path("/etc/dconf/db/gdm.d")
        if gdm_dir.is_dir():
            for file in sorted(gdm_dir.glob("*")):
                content = read_file(file)
                if content:
                    self.add_rule(
                        f"dconf (GDM) {file.name}",
                        "Inhalt",
                        content.replace("\n", " | ")[:200],
                    )

        # Benutzerweite systemd-dconf-Dateien
        local_dir = Path("/etc/dconf/db/local.d")
        if local_dir.is_dir():
            for file in sorted(local_dir.glob("*")):
                content = read_file(file)
                if content and ("power" in file.name.lower() or "sleep" in file.name.lower()):
                    self.add_rule(
                        f"dconf (systemweit) {file.name}",
                        "Inhalt",
                        content.replace("\n", " | ")[:200],
                    )

    def _collect_systemd_inhibitors(self):
        """Listet aktive Inhibitoren auf (was blockiert Sleep/Shutdown?)."""
        rc, out, _ = run_command(
            ["systemd-inhibit", "--list", "--no-pager", "--no-legend"]
        )
        if rc == 0 and out:
            for line in out.splitlines():
                parts = line.split(None, 4)
                if len(parts) >= 4:
                    who, what, why, mode = parts[0], parts[1], parts[2], parts[3]
                    self.add_rule(
                        "systemd-inhibit",
                        f"{who} blockiert {what}",
                        f"Grund: {why} (Modus: {mode})",
                    )

    def _collect_acpid(self):
        """Prüft, ob acpid aktiv ist und liest die Handler-Konfiguration."""
        rc, out, _ = run_command(["systemctl", "is-active", "acpid"])
        if rc == 0 and out == "active":
            handler = Path("/etc/acpi/handler.sh")
            if handler.exists():
                self.add_rule(
                    "acpid",
                    "handler.sh",
                    "ACPI-Ereignisse werden von /etc/acpi/handler.sh verarbeitet",
                )
            # Event-Dateien
            events_dir = Path("/etc/acpi/events")
            if events_dir.is_dir():
                for file in sorted(events_dir.glob("*")):
                    content = read_file(file)
                    if content:
                        self.add_rule(
                            f"acpid/events/{file.name}",
                            "Regel",
                            content.replace("\n", " | ")[:150],
                        )

    def _collect_pm_utils(self):
        """Prüft pm-utils Sleep-Hooks."""
        hook_dir = Path("/etc/pm/sleep.d")
        if hook_dir.is_dir():
            hooks = list(hook_dir.glob("*"))
            if hooks:
                self.add_rule(
                    "pm-utils",
                    "sleep.d",
                    f"{len(hooks)} Hook(s) in /etc/pm/sleep.d/",
                )

    def _collect_cron(self):
        """Listet Cron-Jobs auf, die 'sleep' oder 'shutdown' enthalten."""
        # Systemweite Cron-Dateien
        for cron_dir in [Path("/etc/cron.d"), Path("/etc/cron.daily"), Path("/etc/cron.hourly")]:
            if cron_dir.is_dir():
                for file in sorted(cron_dir.glob("*")):
                    content = read_file(file)
                    if content and any(
                        kw in content.lower() for kw in ("sleep", "shutdown", "poweroff", "suspend")
                    ):
                        self.add_rule(
                            f"cron {file}",
                            "Potenzielle Regel",
                            content.replace("\n", " | ")[:150],
                        )
        # Benutzer-Crontabs
        rc, out, _ = run_command(["crontab", "-l"])
        if rc == 0 and out:
            for line in out.splitlines():
                if any(kw in line.lower() for kw in ("sleep", "shutdown", "poweroff", "suspend")):
                    self.add_rule("cron (Benutzer)", "Potenzielle Regel", line[:150])

    def _collect_at(self):
        """Listet at-Jobs auf."""
        rc, out, _ = run_command(["atq"])
        if rc == 0 and out:
            self.add_rule("at", "Geplante Jobs", out.replace("\n", " | ")[:200])

    def _collect_autostart(self):
        """Prüft Autostart-Einträge auf power-relevante Skripte."""
        dirs = [
            Path.home() / ".config/autostart",
            Path("/etc/xdg/autostart"),
        ]
        for d in dirs:
            if d.is_dir():
                for file in sorted(d.glob("*.desktop")):
                    content = read_file(file)
                    if content and any(
                        kw in content.lower() for kw in ("sleep", "suspend", "poweroff", "shutdown")
                    ):
                        self.add_rule(
                            f"autostart {file.name}",
                            "Potenzielle Regel",
                            content.replace("\n", " | ")[:150],
                        )


# ============================================================================
# Tabellen-Anzeige
# ============================================================================

def print_rules_table(rules: List[Dict[str, Any]]):
    """Gibt die gesammelten Regeln als formatierte Tabelle aus."""
    if not rules:
        print("Keine aktiven Regeln gefunden.")
        return

    # Spaltenbreiten berechnen
    col1 = max(len(r["source"]) for r in rules) + 2
    col2 = max(len(r["key"]) for r in rules) + 2
    col3 = 40

    header = f"{'Quelle':<{col1}} {'Schlüssel':<{col2}} {'Wert':<{col3}}"
    print(header)
    print("-" * len(header))
    for r in rules:
        value = r["value"]
        if len(value) > col3:
            value = value[:col3 - 3] + "..."
        print(f"{r['source']:<{col1}} {r['key']:<{col2}} {value:<{col3}}")


# ============================================================================
# Interaktives Menü
# ============================================================================

class PowerMenu:
    """Globales Menü zur sauberen Verwaltung der Power-Regeln."""

    def __init__(self):
        self.collector = RuleCollector()
        self.collector.collect_all()

    def show_menu(self):
        print("\n" + "=" * 60)
        print("  🔋  GLOBALES POWER-MENÜ  🔋")
        print("=" * 60)
        print("1. Alle aktuellen Regeln anzeigen")
        print("2. Sleep-Timeout für Netzbetrieb (AC) setzen")
        print("3. Sleep-Timeout für Akkubetrieb setzen")
        print("4. Verhalten beim Schließen des Deckels setzen")
        print("5. Verhalten bei Power-Taste setzen")
        print("6. Alle Regeln auf 'Nie' (nichts tun) setzen")
        print("7. Widersprüche prüfen und bereinigen")
        print("8. Beenden")
        print("-" * 60)

    def run(self):
        while True:
            self.show_menu()
            choice = input("\nAuswahl (1-8): ").strip()
            if choice == "1":
                print_rules_table(self.collector.rules)
            elif choice == "2":
                self.set_sleep_timeout("ac")
            elif choice == "3":
                self.set_sleep_timeout("battery")
            elif choice == "4":
                self.set_lid_action()
            elif choice == "5":
                self.set_power_button_action()
            elif choice == "6":
                self.set_all_never()
            elif choice == "7":
                self.check_and_resolve_conflicts()
            elif choice == "8":
                print("Beendet.")
                break
            else:
                print("Ungültige Auswahl.")

    # --- Aktionen -----------------------------------------------------------

    def set_sleep_timeout(self, mode: str):
        """Setzt den Sleep-Timeout für AC oder Batterie über gsettings."""
        if mode == "ac":
            schema = "org.gnome.settings-daemon.plugins.power"
            timeout_key = "sleep-inactive-ac-timeout"
            type_key = "sleep-inactive-ac-type"
            label = "Netzbetrieb (AC)"
        else:
            schema = "org.gnome.settings-daemon.plugins.power"
            timeout_key = "sleep-inactive-battery-timeout"
            type_key = "sleep-inactive-battery-type"
            label = "Akkubetrieb"

        print(f"\n--- Sleep-Timeout für {label} ---")
        print("0 = Nie, 300 = 5 Min, 600 = 10 Min, 1200 = 20 Min, 1800 = 30 Min")
        try:
            seconds = int(input("Timeout in Sekunden: ").strip())
        except ValueError:
            print("Ungültige Eingabe.")
            return

        action = input("Aktion (suspend/hibernate/blank/nothing): ").strip().lower()
        if action not in ("suspend", "hibernate", "blank", "nothing"):
            print("Ungültige Aktion.")
            return

        run_command(["gsettings", "set", schema, timeout_key, str(seconds)])
        run_command(["gsettings", "set", schema, type_key, action])
        print(f"✅ {label}: Timeout={seconds}s, Aktion={action} gesetzt.")

    def set_lid_action(self):
        """Setzt das Verhalten beim Schließen des Deckels über logind.conf."""
        print("\n--- Verhalten beim Deckel-Schließen ---")
        print("Optionen: ignore, poweroff, reboot, suspend, hibernate, lock")
        action = input("Aktion: ").strip().lower()
        if action not in ("ignore", "poweroff", "reboot", "suspend", "hibernate", "lock"):
            print("Ungültige Aktion.")
            return

        # 1. systemd-logind konfigurieren (systemweit)
        logind_path = Path("/etc/systemd/logind.conf")
        self._update_systemd_conf(logind_path, "Login", "HandleLidSwitch", action)
        self._update_systemd_conf(
            logind_path, "Login", "HandleLidSwitchExternalPower", action
        )
        run_command(["systemctl", "restart", "systemd-logind"])

        # 2. GNOME-Seite (für den Benutzer) – gsettings hat kein direktes Lid-Setting,
        #    aber wir können den Power-Button-Action setzen (ähnlich).
        print(f"✅ Deckel-Aktion auf '{action}' gesetzt (logind.conf).")
        print("   Hinweis: GNOME kann eigene Logik haben; prüfe ggf. die GNOME-Einstellungen.")

    def set_power_button_action(self):
        """Setzt das Verhalten bei Drücken der Power-Taste."""
        print("\n--- Verhalten bei Power-Taste ---")
        print("Optionen: nothing, suspend, hibernate, interactive")
        action = input("Aktion: ").strip().lower()
        if action not in ("nothing", "suspend", "hibernate", "interactive"):
            print("Ungültige Aktion.")
            return

        # 1. GNOME (Benutzer)
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "power-button-action", action
        ])

        # 2. logind (systemweit, falls GNOME nicht läuft)
        logind_path = Path("/etc/systemd/logind.conf")
        logind_action = {
            "nothing": "ignore",
            "suspend": "suspend",
            "hibernate": "hibernate",
            "interactive": "ignore",
        }[action]
        self._update_systemd_conf(
            logind_path, "Login", "HandlePowerKey", logind_action
        )
        run_command(["systemctl", "restart", "systemd-logind"])
        print(f"✅ Power-Taste: '{action}' gesetzt (GNOME + logind).")

    def set_all_never(self):
        """Setzt alle Sleep- und Suspend-Regeln auf 'nie' bzw. 'ignore'."""
        print("\n--- Alle Regeln auf 'Nie' setzen ---")
        confirm = input("Wirklich alle Sleep-Regeln deaktivieren? (j/n): ").strip().lower()
        if confirm != "j":
            print("Abgebrochen.")
            return

        # GNOME: Timeouts auf 0
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-timeout", "0"
        ])
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-type", "nothing"
        ])
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-battery-timeout", "0"
        ])
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-battery-type", "nothing"
        ])
        run_command([
            "gsettings", "set",
            "org.gnome.desktop.session",
            "idle-delay", "0"
        ])

        # logind: Deckel und Power-Taste auf ignore
        logind_path = Path("/etc/systemd/logind.conf")
        for key in (
            "HandleLidSwitch",
            "HandleLidSwitchExternalPower",
            "HandlePowerKey",
            "HandleSuspendKey",
            "HandleHibernateKey",
        ):
            self._update_systemd_conf(logind_path, "Login", key, "ignore")
        run_command(["systemctl", "restart", "systemd-logind"])

        print("✅ Alle Sleep-Regeln deaktiviert (GNOME + logind).")

    def check_and_resolve_conflicts(self):
        """Prüft auf Widersprüche zwischen den Quellen und bietet Bereinigung an."""
        print("\n--- Widersprüche prüfen ---")
        conflicts = self._find_conflicts()
        if not conflicts:
            print("Keine offensichtlichen Widersprüche gefunden.")
            return

        for c in conflicts:
            print(f"⚠️  {c}")
        confirm = input("\nBereinigen? (j/n): ").strip().lower()
        if confirm != "j":
            print("Abgebrochen.")
            return
        self._cleanup_conflicts()
        print("✅ Bereinigung durchgeführt.")

    def _find_conflicts(self) -> List[str]:
        """Findet mögliche Widersprüche (einfache Heuristik)."""
        conflicts = []
        # Beispiel: GNOME-Timeout aktiv, aber logind sagt ignore
        gnome_timeout = self._get_gsettings(
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-timeout",
        )
        gnome_type = self._get_gsettings(
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-type",
        )
        logind_lid = self._get_logind_value("HandleLidSwitch")

        if gnome_timeout and gnome_timeout != "0" and gnome_type not in ("nothing", ""):
            if logind_lid == "ignore":
                conflicts.append(
                    "GNOME hat einen Sleep-Timeout aktiv, aber logind ignoriert Deckel-Schließen."
                )
        return conflicts

    def _cleanup_conflicts(self):
        """Bereinigt Widersprüche, indem es die Quellen konsistent setzt."""
        # GNOME-Timeout auf 0 setzen, wenn logind ignoriert
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-timeout", "0"
        ])
        run_command([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "sleep-inactive-ac-type", "nothing"
        ])

    # --- Hilfsmethoden ------------------------------------------------------

    @staticmethod
    def _get_gsettings(schema: str, key: str) -> Optional[str]:
        rc, out, _ = run_command(["gsettings", "get", schema, key])
        if rc == 0 and out:
            return out.strip("'\"")
        return None

    @staticmethod
    def _get_logind_value(key: str) -> Optional[str]:
        cfg = RuleCollector._parse_logind(Path("/etc/systemd/logind.conf"))
        return cfg.get(key)

    @staticmethod
    def _update_systemd_conf(path: Path, section: str, key: str, value: str):
        """Aktualisiert eine systemd-Konfigurationsdatei (erstellt sie bei Bedarf)."""
        content = ""
        if path.exists():
            content = path.read_text(encoding="utf-8", errors="replace")

        # Einfache Textbearbeitung: Zeile ersetzen oder anhängen
        lines = content.splitlines()
        new_lines = []
        found = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(f"{key}="):
                new_lines.append(f"{key}={value}")
                found = True
            elif stripped.startswith("[") and stripped.endswith("]"):
                # Section-Header
                if stripped.lower() == f"[{section.lower()}]":
                    new_lines.append(line)
                else:
                    new_lines.append(line)
            else:
                new_lines.append(line)

        if not found:
            # Section finden oder am Ende anhängen
            if f"[{section}]" not in content:
                new_lines.append(f"\n[{section}]")
            new_lines.append(f"{key}={value}")

        try:
            path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        except Exception as e:
            print(f"Fehler beim Schreiben von {path}: {e}")


# ============================================================================
# Hauptprogramm
# ============================================================================

def main():
    """Einstiegspunkt: Sammelt Regeln und startet das Menü."""
    print("🔋 Power-Manager für Debian + GNOME")
    print("Sammle aktive Regeln...")

    collector = RuleCollector()
    collector.collect_all()

    print(f"\n{len(collector.rules)} Regel(n) gefunden.")
    print_rules_table(collector.rules)

    menu = PowerMenu()
    menu.run()


if __name__ == "__main__":
    main()
