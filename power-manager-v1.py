#!/usr/bin/env python3
"""
power-manager.py — Saubere Verwaltung aller Sleep-/Poweroff-Regeln für Debian + GNOME.

Erkennt Regeln aus:
  - systemd/sleep.conf (+ Drop-Ins)
  - systemd/logind.conf (+ Drop-Ins)
  - GNOME gsettings (aktueller Benutzer)
  - systemweite dconf-Datenbanken (GDM + lokal)
  - systemd-inhibit (aktive Sperren)
  - systemd-Timer
  - acpid (falls aktiv)
  - pm-utils Sleep-Hooks
  - cron (system + Benutzer)
  - at-Jobs
  - Autostart-Einträge
  - geplante Shutdowns
  - X11 DPMS (xset)

Verhalten:
  * Läuft mit oder ohne sudo. gsettings/crontab/autostart werden immer für
    den ECHTEN Benutzer abgefragt (auch unter sudo).
  * Schreibzugriffe auf /etc/systemd/*.conf benötigen root — wird geprüft.
  * Sauberes Aufräumen („Alles aus") und Konfliktauflösung mit Nachfrage.
  * Einzelregel-Bearbeitung (Advanced) für jede gefundene Regel.
"""

import configparser
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ============================================================================
# Benutzer-/Privilegien-Kontext
# ============================================================================

def _is_sudo() -> bool:
    return bool(os.environ.get("SUDO_USER"))


def _real_username() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER", "root")


def _real_home() -> Path:
    user = _real_username()
    try:
        return Path(pwd.getpwnam(user).pw_dir)
    except Exception:
        return Path.home()


def _can_write_system() -> bool:
    return os.geteuid() == 0


# ============================================================================
# Prozess-Helfer
# ============================================================================

def run_command(cmd: List[str], timeout: int = 10) -> Tuple[int, str, str]:
    """Führt einen Befehl im aktuellen Kontext aus."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)


def run_as_user(cmd: List[str], timeout: int = 10) -> Tuple[int, str, str]:
    """Führt einen Befehl als den echten (nicht-sudo) Benutzer aus."""
    if not _is_sudo():
        return run_command(cmd, timeout)

    user = os.environ["SUDO_USER"]
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return run_command(cmd, timeout)

    env = os.environ.copy()
    env["HOME"] = pw.pw_dir
    env["USER"] = user
    env["LOGNAME"] = user
    env["XDG_RUNTIME_DIR"] = f"/run/user/{pw.pw_uid}"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{pw.pw_uid}/bus"

    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=env,
            user=pw.pw_uid, group=pw.pw_gid,
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)


# ============================================================================
# Datei-Helfer
# ============================================================================

def read_file(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def parse_ini_section(path: Path, section: str) -> Dict[str, str]:
    """Liest eine Sektion aus einer systemd-INI-Datei. Gibt {} bei Fehler."""
    content = read_file(path)
    if not content:
        return {}
    cfg = configparser.ConfigParser(strict=False, interpolation=None)
    cfg.optionxform = str  # case-sensitive erhalten
    try:
        cfg.read_string(content)
    except Exception:
        return {}
    if not cfg.has_section(section):
        return {}
    try:
        return dict(cfg.items(section))
    except Exception:
        return {}


def update_ini_key(path: Path, section: str, key: str, value: str) -> bool:
    """Aktualisiert einen Schlüssel in einer systemd-INI-Datei.
    Erhält Kommentare/Formatierung. Gibt True bei Erfolg zurück."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        content = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        lines = content.splitlines()

        current_section = None
        section_start = None
        section_end = None
        key_line_idx = None

        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if current_section == section and section_end is None:
                    section_end = i
                current_section = stripped[1:-1].strip()
                if current_section == section:
                    section_start = i
            elif current_section == section and "=" in stripped:
                lhs = stripped.split("=", 1)[0].strip()
                if lhs == key:
                    key_line_idx = i
                    break

        if key_line_idx is not None:
            lines[key_line_idx] = f"{key}={value}"
        elif section_start is not None:
            if section_end is not None:
                lines.insert(section_end, f"{key}={value}")
            else:
                lines.append(f"{key}={value}")
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section}]")
            lines.append(f"{key}={value}")

        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True
    except PermissionError:
        return False
    except Exception as e:
        print(f"  Fehler beim Schreiben von {path}: {e}")
        return False


def clean_gsettings_value(value: str) -> str:
    """Entfernt Typ-Präfixe (uint32 300) und Anführungszeichen ('suspend')."""
    if not value:
        return ""
    v = value.strip()
    parts = v.split(None, 1)
    if len(parts) == 2 and parts[0] in {
        "uint32", "int32", "uint64", "int64", "byte", "int16", "uint16",
        "boolean", "string", "objectpath", "signature", "double",
    }:
        v = parts[1].strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1]
    return v


# ============================================================================
# Regel-Sammler
# ============================================================================

class RuleCollector:
    def __init__(self):
        self.rules: List[Dict[str, Any]] = []

    def add(self, source: str, key: str, value: str) -> None:
        self.rules.append({"source": source, "key": key, "value": value})

    def collect_all(self) -> None:
        self._systemd_sleep()
        self._logind()
        self._gnome_gsettings()
        self._dconf_systemwide()
        self._inhibitors()
        self._timers()
        self._acpid()
        self._pm_utils()
        self._cron()
        self._at()
        self._autostart()
        self._scheduled_shutdowns()
        self._x11_dpms()

    # -- 1. systemd sleep.conf ------------------------------------------------
    def _systemd_sleep(self) -> None:
        main = parse_ini_section(Path("/etc/systemd/sleep.conf"), "Sleep")
        for k, v in main.items():
            self.add("systemd/sleep.conf", k, v)
        dropdir = Path("/etc/systemd/sleep.conf.d")
        if dropdir.is_dir():
            for f in sorted(dropdir.glob("*.conf")):
                for k, v in parse_ini_section(f, "Sleep").items():
                    self.add(f"systemd/sleep.conf.d/{f.name}", k, v)

    # -- 2. systemd logind.conf ----------------------------------------------
    def _logind(self) -> None:
        keys = (
            "HandlePowerKey", "HandleSuspendKey", "HandleHibernateKey",
            "HandleLidSwitch", "HandleLidSwitchExternalPower",
            "HandleLidSwitchDocked", "IdleAction", "IdleActionSec",
        )
        main = parse_ini_section(Path("/etc/systemd/logind.conf"), "Login")
        for k in keys:
            if k in main:
                self.add("systemd/logind.conf", k, main[k])
        dropdir = Path("/etc/systemd/logind.conf.d")
        if dropdir.is_dir():
            for f in sorted(dropdir.glob("*.conf")):
                sec = parse_ini_section(f, "Login")
                for k in keys:
                    if k in sec:
                        self.add(f"systemd/logind.conf.d/{f.name}", k, sec[k])

    # -- 3. GNOME gsettings --------------------------------------------------
    def _gnome_gsettings(self) -> None:
        query = {
            "org.gnome.settings-daemon.plugins.power": (
                "sleep-inactive-ac-timeout",
                "sleep-inactive-ac-type",
                "sleep-inactive-battery-timeout",
                "sleep-inactive-battery-type",
                "power-button-action",
            ),
            "org.gnome.desktop.session": ("idle-delay",),
            "org.gnome.desktop.screensaver": ("lock-enabled",),
        }
        for schema, keys in query.items():
            for key in keys:
                rc, out, _ = run_as_user(["gsettings", "get", schema, key])
                if rc == 0 and out:
                    self.add("gsettings (Benutzer)", f"{schema} {key}",
                             clean_gsettings_value(out))

    # -- 4. systemweite dconf-Dateien ---------------------------------------
    def _dconf_systemwide(self) -> None:
        for base in (Path("/etc/dconf/db/gdm.d"), Path("/etc/dconf/db/local.d")):
            if not base.is_dir():
                continue
            for f in sorted(base.iterdir()):
                if not f.is_file():
                    continue
                content = read_file(f) or ""
                if any(w in content.lower() for w in ("power", "sleep", "suspend", "idle")):
                    tag = "GDM" if "gdm" in base.name else "systemweit"
                    self.add(f"dconf ({tag}) {f.name}", "Inhalt",
                             content.replace("\n", " | ")[:180])

    # -- 5. systemd-inhibit --------------------------------------------------
    def _inhibitors(self) -> None:
        rc, out, _ = run_command(
            ["systemd-inhibit", "--list", "--no-pager", "--no-legend"]
        )
        if rc != 0 or not out:
            return
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) < 5:
                parts = re.split(r"\s{2,}", line)
            if len(parts) >= 5:
                who = parts[0].strip()
                what = parts[4].strip() if len(parts) > 4 else ""
                why = parts[5].strip() if len(parts) > 5 else ""
                mode = parts[6].strip() if len(parts) > 6 else ""
                self.add("systemd-inhibit", f"{who} blockiert {what}",
                         f"{why} [{mode}]"[:160])
            else:
                self.add("systemd-inhibit", "Eintrag", line[:160])

    # -- 6. systemd-Timer ----------------------------------------------------
    def _timers(self) -> None:
        rc, out, _ = run_command(
            ["systemctl", "list-timers", "--all", "--no-pager", "--no-legend"]
        )
        if rc != 0 or not out:
            return
        for line in out.splitlines():
            low = line.lower()
            if any(w in low for w in ("suspend", "hibernate", "poweroff",
                                       "shutdown", "sleep")):
                self.add("systemd-timer", "Timer", line[:160])

    # -- 7. acpid ------------------------------------------------------------
    def _acpid(self) -> None:
        rc, out, _ = run_command(["systemctl", "is-active", "acpid"])
        if rc != 0 or out != "active":
            return
        handler = Path("/etc/acpi/handler.sh")
        if handler.exists():
            self.add("acpid", "handler.sh",
                     "ACPI-Ereignisse über /etc/acpi/handler.sh")
        evdir = Path("/etc/acpi/events")
        if evdir.is_dir():
            for f in sorted(evdir.iterdir()):
                if not f.is_file():
                    continue
                content = read_file(f) or ""
                self.add(f"acpid/events/{f.name}", "Regel",
                         content.replace("\n", " | ")[:160])

    # -- 8. pm-utils ---------------------------------------------------------
    def _pm_utils(self) -> None:
        hookdir = Path("/etc/pm/sleep.d")
        if hookdir.is_dir():
            hooks = [x for x in hookdir.iterdir() if x.is_file()]
            if hooks:
                self.add("pm-utils", "sleep.d", f"{len(hooks)} Hook(s) aktiv")

    # -- 9. cron -------------------------------------------------------------
    def _cron(self) -> None:
        kw = ("sleep", "shutdown", "poweroff", "suspend", "hibernate")
        for d in (Path("/etc/cron.d"), Path("/etc/cron.daily"),
                  Path("/etc/cron.hourly")):
            if not d.is_dir():
                continue
            for f in sorted(d.iterdir()):
                if not f.is_file():
                    continue
                content = read_file(f) or ""
                if any(k in content.lower() for k in kw):
                    self.add(f"cron {f}", "Potenzielle Regel",
                             content.replace("\n", " | ")[:160])
        rc, out, _ = run_as_user(["crontab", "-l"])
        if rc == 0 and out:
            for line in out.splitlines():
                if line.strip().startswith("#"):
                    continue
                if any(k in line.lower() for k in kw):
                    self.add("cron (Benutzer)", "Potenzielle Regel", line[:160])

    # -- 10. at --------------------------------------------------------------
    def _at(self) -> None:
        rc, out, _ = run_command(["atq"])
        if rc == 0 and out:
            self.add("at", "Geplante Jobs", out.replace("\n", " | ")[:160])

    # -- 11. Autostart ------------------------------------------------------
    def _autostart(self) -> None:
        kw = ("sleep", "suspend", "poweroff", "shutdown", "hibernate")
        for d in (_real_home() / ".config/autostart", Path("/etc/xdg/autostart")):
            if not d.is_dir():
                continue
            for f in sorted(d.glob("*.desktop")):
                content = read_file(f) or ""
                if any(k in content.lower() for k in kw):
                    self.add(f"autostart {f.name}", "Potenzielle Regel",
                             content.replace("\n", " | ")[:160])

    # -- 12. Geplante Shutdowns ---------------------------------------------
    def _scheduled_shutdowns(self) -> None:
        p = Path("/run/systemd/shutdown/scheduled")
        if p.exists():
            content = read_file(p) or ""
            if content:
                self.add("systemd/shutdown/scheduled", "Geplant",
                         content.replace("\n", " | ")[:160])

    # -- 13. X11 DPMS --------------------------------------------------------
    def _x11_dpms(self) -> None:
        if not os.environ.get("DISPLAY") and not _is_sudo():
            return
        if not shutil.which("xset"):
            return
        # xset braucht Zugriff auf das X-Display — als echter User ausführen
        rc, out, _ = run_as_user(["xset", "q"])
        if rc == 0 and out:
            for line in out.splitlines():
                if any(w in line for w in ("Standby", "Suspend", "Off",
                                           "DPMS", "Monitor")):
                    self.add("X11 DPMS", "xset q", line.strip()[:160])


# ============================================================================
# Tabellen-Ausgabe
# ============================================================================

def print_table(rules: List[Dict[str, Any]]) -> None:
    if not rules:
        print("  (keine Regeln gefunden)")
        return
    w1 = min(max(len(r["source"]) for r in rules) + 2, 40)
    w2 = min(max(len(r["key"]) for r in rules) + 2, 50)
    w3 = 50
    print(f"{'Quelle':<{w1}} {'Schlüssel':<{w2}} {'Wert':<{w3}}")
    print("-" * (w1 + w2 + w3 + 2))
    for r in rules:
        src = r["source"][:w1 - 1]
        key = r["key"][:w2 - 1]
        val = r["value"]
        if len(val) > w3:
            val = val[:w3 - 3] + "..."
        print(f"{src:<{w1}} {key:<{w2}} {val:<{w3}}")


# ============================================================================
# Menü
# ============================================================================

class PowerMenu:
    def __init__(self, collector: RuleCollector):
        self.collector = collector

    def run(self) -> None:
        while True:
            self._show()
            choice = input("\nAuswahl (1-8): ").strip()
            if choice == "1":
                print_table(self.collector.rules)
            elif choice == "2":
                self._set_timeout()
            elif choice == "3":
                self._set_lid()
            elif choice == "4":
                self._set_power_button()
            elif choice == "5":
                self._set_all_off()
            elif choice == "6":
                self._resolve_conflicts()
            elif choice == "7":
                self._edit_individual()
            elif choice == "8":
                print("Beendet.")
                return
            else:
                print("Ungültige Auswahl.")

    def _show(self) -> None:
        print("\n" + "=" * 62)
        print("  🔋  GLOBALES POWER-MENÜ  🔋")
        print("=" * 62)
        print("1. Alle aktuellen Regeln anzeigen")
        print("2. Sleep-Timeout (AC / Akku) setzen")
        print("3. Verhalten beim Deckel-Schließen setzen (logind)")
        print("4. Verhalten bei Power-Taste setzen (GNOME + logind)")
        print("5. ALLES AUS — keine Sleep-/Deckel-/Power-Aktion")
        print("6. Widersprüche prüfen & bereinigen")
        print("7. Einzelne Regel bearbeiten (Advanced)")
        print("8. Beenden")
        print("-" * 62)

    # -- Aktionen ------------------------------------------------------------

    def _set_timeout(self) -> None:
        print("\n--- Sleep-Timeout setzen ---")
        print("Modus: ac | battery")
        mode = input("Modus: ").strip().lower()
        if mode not in ("ac", "battery"):
            print("Ungültig.")
            return
        try:
            seconds = int(input("Timeout in Sekunden (0 = nie): ").strip())
        except ValueError:
            print("Ungültige Zahl.")
            return
        action = input("Aktion (suspend|hibernate|blank|nothing): ").strip().lower()
        if action not in ("suspend", "hibernate", "blank", "nothing"):
            print("Ungültige Aktion.")
            return

        schema = "org.gnome.settings-daemon.plugins.power"
        tkey = f"sleep-inactive-{mode}-timeout"
        akey = f"sleep-inactive-{mode}-type"
        rc1, _, e1 = run_as_user(["gsettings", "set", schema, tkey, str(seconds)])
        rc2, _, e2 = run_as_user(["gsettings", "set", schema, akey, action])
        if rc1 == 0 and rc2 == 0:
            print(f"✅ {mode}: Timeout={seconds}s, Aktion={action}")
        else:
            print(f"❌ Fehler: {e1 or e2}")

    def _set_lid(self) -> None:
        if not _can_write_system():
            print("⚠️  Diese Aktion schreibt /etc/systemd/logind.conf — bitte mit 'sudo' starten.")
            return
        print("\n--- Deckel-Aktion (logind) ---")
        print("Optionen: ignore | poweroff | reboot | suspend | hibernate | lock")
        action = input("Aktion: ").strip().lower()
        if action not in ("ignore", "poweroff", "reboot", "suspend",
                          "hibernate", "lock"):
            print("Ungültig.")
            return
        path = Path("/etc/systemd/logind.conf")
        ok = True
        for k in ("HandleLidSwitch", "HandleLidSwitchExternalPower",
                  "HandleLidSwitchDocked"):
            ok = update_ini_key(path, "Login", k, action) and ok
        run_command(["systemctl", "restart", "systemd-logind"])
        print("✅ Deckel-Aktion gesetzt." if ok else "❌ Fehler beim Schreiben.")

    def _set_power_button(self) -> None:
        print("\n--- Power-Taste ---")
        print("GNOME-Aktion: nothing | suspend | hibernate | interactive")
        action = input("Aktion: ").strip().lower()
        if action not in ("nothing", "suspend", "hibernate", "interactive"):
            print("Ungültig.")
            return
        rc, _, err = run_as_user([
            "gsettings", "set",
            "org.gnome.settings-daemon.plugins.power",
            "power-button-action", action,
        ])
        print("✅ GNOME gesetzt." if rc == 0 else f"❌ GNOME-Fehler: {err}")

        if _can_write_system():
            mapping = {
                "nothing": "ignore", "suspend": "suspend",
                "hibernate": "hibernate", "interactive": "ignore",
            }
            update_ini_key(Path("/etc/systemd/logind.conf"),
                           "Login", "HandlePowerKey", mapping[action])
            run_command(["systemctl", "restart", "systemd-logind"])
            print("✅ logind gesetzt.")
        else:
            print("ℹ️  logind nicht geändert (kein root).")

    def _set_all_off(self) -> None:
        print("\n--- ALLES AUS ---")
        print("Deaktiviert: GNOME-Timeouts, GNOME-Idle, Deckel-Aktion, Power-Taste.")
        if input("Wirklich? (j/n): ").strip().lower() != "j":
            return
        schema = "org.gnome.settings-daemon.plugins.power"
        cmds = [
            (schema, "sleep-inactive-ac-timeout", "0"),
            (schema, "sleep-inactive-ac-type", "nothing"),
            (schema, "sleep-inactive-battery-timeout", "0"),
            (schema, "sleep-inactive-battery-type", "nothing"),
            (schema, "power-button-action", "nothing"),
            ("org.gnome.desktop.session", "idle-delay", "0"),
        ]
        for s, k, v in cmds:
            run_as_user(["gsettings", "set", s, k, v])

        if _can_write_system():
            path = Path("/etc/systemd/logind.conf")
            for k in ("HandleLidSwitch", "HandleLidSwitchExternalPower",
                      "HandleLidSwitchDocked", "HandlePowerKey",
                      "HandleSuspendKey", "HandleHibernateKey"):
                update_ini_key(path, "Login", k, "ignore")
            update_ini_key(path, "Login", "IdleAction", "ignore")
            run_command(["systemctl", "restart", "systemd-logind"])
            print("✅ GNOME + logind auf 'nichts tun' gesetzt.")
        else:
            print("✅ GNOME auf 'nichts tun' gesetzt.")
            print("ℹ️  logind nicht geändert (kein root).")

    def _resolve_conflicts(self) -> None:
        print("\n--- Widersprüche prüfen ---")
        conflicts = self._find_conflicts()
        if not conflicts:
            print("Keine Widersprüche gefunden.")
            return
        for c in conflicts:
            print(f"⚠️  {c}")
        if input("Bereinigen? (j/n): ").strip().lower() != "j":
            return
        self._cleanup_conflicts()
        print("✅ Bereinigt.")

    def _find_conflicts(self) -> List[str]:
        conflicts: List[str] = []
        schema = "org.gnome.settings-daemon.plugins.power"
        _, t_out, _ = run_as_user(["gsettings", "get", schema,
                                   "sleep-inactive-ac-timeout"])
        _, ty_out, _ = run_as_user(["gsettings", "get", schema,
                                    "sleep-inactive-ac-type"])
        timeout = clean_gsettings_value(t_out)
        stype = clean_gsettings_value(ty_out)
        lid = parse_ini_section(Path("/etc/systemd/logind.conf"), "Login").get(
            "HandleLidSwitch"
        )
        if timeout not in ("", "0") and stype not in ("nothing", ""):
            if lid == "ignore":
                conflicts.append(
                    "GNOME hat aktiven Sleep-Timeout, aber logind ignoriert "
                    "Deckel-Schließen — evtl. inkonsistent."
                )
        return conflicts

    def _cleanup_conflicts(self) -> None:
        schema = "org.gnome.settings-daemon.plugins.power"
        run_as_user(["gsettings", "set", schema,
                     "sleep-inactive-ac-timeout", "0"])
        run_as_user(["gsettings", "set", schema,
                     "sleep-inactive-ac-type", "nothing"])

    def _edit_individual(self) -> None:
        editable = [
            r for r in self.collector.rules
            if r["source"] == "gsettings (Benutzer)"
            or "logind.conf" in r["source"]
        ]
        if not editable:
            print("Keine direkt bearbeitbaren Regeln gefunden.")
            return
        print("\n--- Einzelne Regel bearbeiten ---")
        for i, r in enumerate(editable, 1):
            print(f"{i:>2}. [{r['source']}] {r['key']} = {r['value']}")
        try:
            idx = int(input("\nNummer (0=Abbrechen): ").strip())
        except ValueError:
            return
        if idx == 0 or idx > len(editable):
            return
        rule = editable[idx - 1]
        new_val = input(f"Neuer Wert (aktuell '{rule['value']}'): ").strip()
        if not new_val:
            return
        self._apply_edit(rule, new_val)

    def _apply_edit(self, rule: Dict[str, Any], new_val: str) -> None:
        if rule["source"] == "gsettings (Benutzer)":
            parts = rule["key"].split(None, 1)
            if len(parts) != 2:
                print("❌ Schema/Key nicht extrahierbar.")
                return
            schema, key = parts
            rc, _, err = run_as_user(["gsettings", "set", schema, key, new_val])
            print("✅ Gesetzt." if rc == 0 else f"❌ {err}")
        elif "logind.conf" in rule["source"]:
            if not _can_write_system():
                print("⚠️  Root-Rechte erforderlich.")
                return
            ok = update_ini_key(Path("/etc/systemd/logind.conf"),
                                "Login", rule["key"], new_val)
            if ok:
                run_command(["systemctl", "restart", "systemd-logind"])
                print("✅ Gesetzt.")
            else:
                print("❌ Schreiben fehlgeschlagen.")
        else:
            print("Diese Regel kann nicht direkt bearbeitet werden.")


# ============================================================================
# Main
# ============================================================================

def main() -> int:
    print("🔋 Power-Manager für Debian + GNOME")
    if _is_sudo():
        print(f"ℹ️  sudo erkannt — Benutzerabfragen laufen als '{_real_username()}'.")
    if not _can_write_system():
        print("ℹ️  Lesezugriff. Für Schreib-Aktionen (logind.conf) mit 'sudo' starten.")
    print("Sammle aktive Regeln ...")

    collector = RuleCollector()
    collector.collect_all()

    print(f"\n{len(collector.rules)} Regel(n) gefunden:\n")
    print_table(collector.rules)

    try:
        PowerMenu(collector).run()
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
