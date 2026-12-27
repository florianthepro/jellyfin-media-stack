#!/usr/bin/env python3
"""
power-manager.py — Power-Management für Debian + GNOME.

Start:
  chmod +x power-manager.py
  ./power-manager.py            (oder Doppelklick)
  python3 power-manager.py

Root-Rechte werden bei Bedarf automatisch per pkexec (Polkit-Dialog) angefordert.

GUI:
  - Bildschirm (idle-delay, lock-enabled)
  - Ruhezustand (Netz, Akku, Auto-Poweroff bei Akku)
  - Tasten & Deckel (Power-Taste, Deckel)
  - Sperrbildschirm (GDM): eigener Haken + separate Regeln
    * aus  -> GDM schläft nie (5-Minuten-Suspend-Bug dauerhaft weg)
    * an   -> eigene Bildschirm-/Sleep-Werte für den Sperrbildschirm
  - Erweitert: alle Regeln aus 13 Quellen, gsettings/logind/GDM editierbar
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
# Benutzer-/Privilegien-Kontext (SUDO_USER + PKEXEC_UID)
# ============================================================================

def _is_root() -> bool:
    return os.geteuid() == 0


def _is_sudo() -> bool:
    return bool(os.environ.get("SUDO_USER"))


def _real_uid() -> Optional[int]:
    """Ermittelt die UID des echten Desktop-Benutzers (sudo oder pkexec)."""
    su = os.environ.get("SUDO_USER")
    if su:
        try:
            return pwd.getpwnam(su).pw_uid
        except Exception:
            pass
    pk = os.environ.get("PKEXEC_UID")
    if pk:
        try:
            return int(pk)
        except ValueError:
            pass
    return None


def _real_username() -> str:
    uid = _real_uid()
    if uid is not None:
        try:
            return pwd.getpwuid(uid).pw_name
        except Exception:
            pass
    return os.environ.get("USER", "root")


def _real_home() -> Path:
    uid = _real_uid()
    if uid is not None:
        try:
            return Path(pwd.getpwuid(uid).pw_dir)
        except Exception:
            pass
    return Path.home()


def _can_write_system() -> bool:
    return _is_root()


def _elevate_if_needed() -> None:
    """Startet das Skript per pkexec neu, wenn nicht als root."""
    if _is_root():
        return
    if not shutil.which("pkexec"):
        print("⚠️  pkexec nicht gefunden — starte ohne Root-Rechte.")
        return

    env_keys = (
        "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
        "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
        "LANG", "LC_ALL", "USER", "LOGNAME", "HOME",
    )
    env_pairs = [f"{k}={os.environ[k]}" for k in env_keys if k in os.environ]
    cmd = [
        "pkexec", "env", *env_pairs,
        sys.executable, os.path.abspath(__file__),
    ]
    try:
        os.execvp("pkexec", cmd)
    except Exception as e:
        print(f"⚠️  pkexec fehlgeschlagen: {e}")


# ============================================================================
# Prozess-Helfer
# ============================================================================

def run_command(cmd: List[str], timeout: int = 10) -> Tuple[int, str, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)


def run_as_user(cmd: List[str], timeout: int = 10,
                input_text: Optional[str] = None) -> Tuple[int, str, str]:
    """Führt Befehl als echten Desktop-Benutzer aus (auch unter sudo/pkexec)."""
    if not _is_root():
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout, input=input_text)
            return r.returncode, r.stdout.strip(), r.stderr.strip()
        except FileNotFoundError:
            return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
        except subprocess.TimeoutExpired:
            return 124, "", "Timeout"
        except Exception as e:
            return 1, "", str(e)

    uid = _real_uid()
    if uid is None:
        return run_command(cmd, timeout)

    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return run_command(cmd, timeout)

    env = os.environ.copy()
    env["HOME"] = pw.pw_dir
    env["USER"] = pw.pw_name
    env["LOGNAME"] = pw.pw_name
    env["XDG_RUNTIME_DIR"] = f"/run/user/{pw.pw_uid}"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{pw.pw_uid}/bus"

    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=env,
            input=input_text, user=pw.pw_uid, group=pw.pw_gid,
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"Befehl nicht gefunden: {' '.join(cmd)}"
    except subprocess.TimeoutExpired:
        return 124, "", "Timeout"
    except Exception as e:
        return 1, "", str(e)


# ============================================================================
# Datei-/INI-Helfer
# ============================================================================

def read_file(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def parse_ini_section(path: Path, section: str) -> Dict[str, str]:
    content = read_file(path)
    if not content:
        return {}
    cfg = configparser.ConfigParser(strict=False, interpolation=None)
    cfg.optionxform = str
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
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (path.read_text(encoding="utf-8", errors="replace")
                   if path.exists() else "")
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
    except Exception:
        return False


def clean_gsettings_value(value: str) -> str:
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
# GDM-dconf-Override (Sperrbildschirm)
# ============================================================================

GDM_DCONF_FILE = Path("/etc/dconf/db/gdm.d/01-power-manager")


def read_gdm_power() -> Dict[str, Any]:
    """Liest die GDM-Power-Werte aus 01-power-manager (oder Defaults)."""
    result: Dict[str, Any] = {
        "idle-delay": 300,
        "sleep-inactive-ac-timeout": 0,
        "sleep-inactive-ac-type": "nothing",
        "sleep-inactive-battery-timeout": 0,
        "sleep-inactive-battery-type": "nothing",
    }
    if not GDM_DCONF_FILE.exists():
        return result
    content = read_file(GDM_DCONF_FILE) or ""
    cfg = configparser.ConfigParser(strict=False, interpolation=None)
    cfg.optionxform = str
    try:
        cfg.read_string(content)
    except Exception:
        return result

    def _get(section: str, key: str) -> Optional[str]:
        if cfg.has_section(section) and cfg.has_option(section, key):
            return cfg.get(section, key).strip()
        return None

    val = _get("org/gnome/desktop/session", "idle-delay")
    if val is not None:
        v = val.replace("uint32", "").replace("int32", "").strip()
        try:
            result["idle-delay"] = int(v)
        except ValueError:
            pass

    for key in (
        "sleep-inactive-ac-timeout",
        "sleep-inactive-battery-timeout",
    ):
        val = _get("org/gnome/settings-daemon/plugins/power", key)
        if val is not None:
            v = val.replace("uint32", "").replace("int32", "").strip()
            try:
                result[key] = int(v)
            except ValueError:
                pass

    for key in (
        "sleep-inactive-ac-type",
        "sleep-inactive-battery-type",
    ):
        val = _get("org/gnome/settings-daemon/plugins/power", key)
        if val is not None:
            result[key] = val.strip("'\"")
    return result


def write_gdm_power(config: Dict[str, Any]) -> bool:
    """Schreibt die GDM-dconf-Regel im korrekten GVariant-Format."""
    idle = int(config.get("idle-delay", 300))
    ac_t = int(config.get("sleep-inactive-ac-timeout", 0))
    ac_ty = str(config.get("sleep-inactive-ac-type", "nothing"))
    bat_t = int(config.get("sleep-inactive-battery-timeout", 0))
    bat_ty = str(config.get("sleep-inactive-battery-type", "nothing"))
    content = (
        "[org/gnome/settings-daemon/plugins/power]\n"
        f"sleep-inactive-ac-type='{ac_ty}'\n"
        f"sleep-inactive-ac-timeout={ac_t}\n"
        f"sleep-inactive-battery-type='{bat_ty}'\n"
        f"sleep-inactive-battery-timeout={bat_t}\n"
        "[org/gnome/desktop/session]\n"
        f"idle-delay=uint32 {idle}\n"
    )
    try:
        GDM_DCONF_FILE.parent.mkdir(parents=True, exist_ok=True)
        GDM_DCONF_FILE.write_text(content, encoding="utf-8")
        rc, _, err = run_command(["dconf", "update"])
        if rc != 0:
            print(f"  dconf update Warnung: {err}")
            return False
        return True
    except Exception as e:
        print(f"  Fehler beim Schreiben der GDM-dconf: {e}")
        return False


# ============================================================================
# Cron-Management (AC-Poweroff)
# ============================================================================

def detect_ac_path() -> str:
    base = Path("/sys/class/power_supply")
    if base.is_dir():
        for d in base.iterdir():
            if not (d / "online").exists():
                continue
            name = d.name.upper()
            if name.startswith(("AC", "ADP")):
                return f"/sys/class/power_supply/{d.name}/online"
    return "/sys/class/power_supply/AC/online"


def build_cron_poweroff_line() -> str:
    ac = detect_ac_path()
    return f'*/5 * * * * [ "$(cat {ac})" -eq 0 ] && /usr/bin/systemctl poweroff'


def is_battery_poweroff_line(line: str) -> bool:
    low = line.strip().lower()
    if not low or low.startswith("#"):
        return False
    has_poweroff = (
        "systemctl poweroff" in low
        or "/sbin/poweroff" in low
        or low.endswith("poweroff")
    )
    has_battery = "power_supply" in low
    return has_poweroff and has_battery


def get_user_crontab() -> str:
    rc, out, _ = run_as_user(["crontab", "-l"])
    return out if rc == 0 else ""


def set_user_crontab(content: str) -> bool:
    rc, _, _ = run_as_user(["crontab", "-"], input_text=content + "\n")
    return rc == 0


def has_cron_poweroff() -> bool:
    return any(is_battery_poweroff_line(l)
               for l in get_user_crontab().splitlines())


def enable_cron_poweroff() -> bool:
    lines = get_user_crontab().splitlines()
    kept: List[str] = []
    existing: Optional[str] = None
    for l in lines:
        if is_battery_poweroff_line(l):
            if existing is None:
                existing = l
        else:
            kept.append(l)
    kept.append(existing if existing else build_cron_poweroff_line())
    return set_user_crontab("\n".join(kept))


def disable_cron_poweroff() -> bool:
    content = get_user_crontab()
    if not content.strip():
        return True
    lines = content.splitlines()
    kept = [l for l in lines if not is_battery_poweroff_line(l)]
    return set_user_crontab("\n".join(kept))


# ============================================================================
# RuleCollector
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
        self._gdm_power()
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

    def _systemd_sleep(self) -> None:
        for k, v in parse_ini_section(
            Path("/etc/systemd/sleep.conf"), "Sleep").items():
            self.add("systemd/sleep.conf", k, v)
        dropdir = Path("/etc/systemd/sleep.conf.d")
        if dropdir.is_dir():
            for f in sorted(dropdir.glob("*.conf")):
                for k, v in parse_ini_section(f, "Sleep").items():
                    self.add(f"systemd/sleep.conf.d/{f.name}", k, v)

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

    def _gdm_power(self) -> None:
        vals = read_gdm_power()
        for key in (
            "idle-delay",
            "sleep-inactive-ac-timeout",
            "sleep-inactive-ac-type",
            "sleep-inactive-battery-timeout",
            "sleep-inactive-battery-type",
        ):
            self.add("GDM (Sperrbildschirm)", key, str(vals.get(key, "")))

    def _dconf_systemwide(self) -> None:
        for base in (Path("/etc/dconf/db/gdm.d"),
                     Path("/etc/dconf/db/local.d")):
            if not base.is_dir():
                continue
            for f in sorted(base.iterdir()):
                if not f.is_file():
                    continue
                if f.name == "01-power-manager":
                    continue  # bereits strukturiert in _gdm_power
                content = read_file(f) or ""
                if any(w in content.lower()
                       for w in ("power", "sleep", "suspend", "idle")):
                    tag = "GDM" if "gdm" in base.name else "systemweit"
                    self.add(f"dconf ({tag}) {f.name}", "Inhalt",
                             content.replace("\n", " | ")[:180])

    def _inhibitors(self) -> None:
        rc, out, _ = run_command(
            ["systemd-inhibit", "--list", "--no-pager", "--no-legend"])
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

    def _timers(self) -> None:
        rc, out, _ = run_command(
            ["systemctl", "list-timers", "--all", "--no-pager", "--no-legend"])
        if rc != 0 or not out:
            return
        for line in out.splitlines():
            low = line.lower()
            if any(w in low for w in ("suspend", "hibernate", "poweroff",
                                       "shutdown", "sleep")):
                self.add("systemd-timer", "Timer", line[:160])

    def _acpid(self) -> None:
        rc, out, _ = run_command(["systemctl", "is-active", "acpid"])
        if rc != 0 or out != "active":
            return
        if Path("/etc/acpi/handler.sh").exists():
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

    def _pm_utils(self) -> None:
        hookdir = Path("/etc/pm/sleep.d")
        if hookdir.is_dir():
            hooks = [x for x in hookdir.iterdir() if x.is_file()]
            if hooks:
                self.add("pm-utils", "sleep.d", f"{len(hooks)} Hook(s) aktiv")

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
        for line in get_user_crontab().splitlines():
            if line.strip().startswith("#"):
                continue
            if any(k in line.lower() for k in kw):
                self.add("cron (Benutzer)", "Potenzielle Regel", line[:160])

    def _at(self) -> None:
        rc, out, _ = run_command(["atq"])
        if rc == 0 and out:
            self.add("at", "Geplante Jobs", out.replace("\n", " | ")[:160])

    def _autostart(self) -> None:
        kw = ("sleep", "suspend", "poweroff", "shutdown", "hibernate")
        for d in (_real_home() / ".config/autostart",
                  Path("/etc/xdg/autostart")):
            if not d.is_dir():
                continue
            for f in sorted(d.glob("*.desktop")):
                content = read_file(f) or ""
                if any(k in content.lower() for k in kw):
                    self.add(f"autostart {f.name}", "Potenzielle Regel",
                             content.replace("\n", " | ")[:160])

    def _scheduled_shutdowns(self) -> None:
        p = Path("/run/systemd/shutdown/scheduled")
        if p.exists():
            content = read_file(p) or ""
            if content:
                self.add("systemd/shutdown/scheduled", "Geplant",
                         content.replace("\n", " | ")[:160])

    def _x11_dpms(self) -> None:
        if not os.environ.get("DISPLAY") and not _is_sudo() and not _is_root():
            return
        if not shutil.which("xset"):
            return
        rc, out, _ = run_as_user(["xset", "q"])
        if rc == 0 and out:
            for line in out.splitlines():
                if any(w in line for w in ("Standby", "Suspend", "Off",
                                           "DPMS", "Monitor")):
                    self.add("X11 DPMS", "xset q", line.strip()[:160])


# ============================================================================
# PowerState
# ============================================================================

class PowerState:
    SCREEN_TIMEOUTS = [
        ("Nie", 0), ("1 Minute", 60), ("5 Minuten", 300),
        ("10 Minuten", 600), ("15 Minuten", 900), ("30 Minuten", 1800),
    ]
    SLEEP_TIMEOUTS = [
        ("Nie", 0), ("5 Minuten", 300), ("10 Minuten", 600),
        ("15 Minuten", 900), ("30 Minuten", 1800), ("1 Stunde", 3600),
    ]
    LID_OPTIONS = [
        ("Nichts tun", "ignore"), ("Bildschirm sperren", "lock"),
        ("Ruhezustand (Suspend)", "suspend"),
        ("Tiefschlaf (Hibernate)", "hibernate"),
        ("Herunterfahren", "poweroff"),
    ]
    POWER_BUTTON_OPTIONS = [
        ("Nichts tun", "nothing"), ("Ruhezustand (Suspend)", "suspend"),
        ("Tiefschlaf (Hibernate)", "hibernate"),
        ("Nachfragen (Interaktiv)", "interactive"),
    ]
    POWER_KEY_MAP = {
        "nothing": "ignore", "suspend": "suspend",
        "hibernate": "hibernate", "interactive": "ignore",
    }
    LID_KEYS = ("HandleLidSwitch", "HandleLidSwitchExternalPower",
                "HandleLidSwitchDocked")

    def __init__(self):
        self.screen_timeout: int = 300
        self.lock_enabled: bool = True
        self.sleep_ac_timeout: int = 0
        self.sleep_battery_timeout: int = 0
        self.lid_action: str = "suspend"
        self.power_button: str = "suspend"
        self.ac_poweroff_enabled: bool = False
        # GDM / Sperrbildschirm
        self.gdm_custom: bool = False
        self.gdm_idle_delay: int = 300
        self.gdm_sleep_ac: int = 0
        self.gdm_sleep_bat: int = 0

    def load(self) -> None:
        schema_power = "org.gnome.settings-daemon.plugins.power"
        schema_session = "org.gnome.desktop.session"
        schema_saver = "org.gnome.desktop.screensaver"

        rc, out, _ = run_as_user(
            ["gsettings", "get", schema_session, "idle-delay"])
        if rc == 0:
            try:
                self.screen_timeout = int(
                    clean_gsettings_value(out) or "300")
            except ValueError:
                self.screen_timeout = 300

        rc, out, _ = run_as_user(
            ["gsettings", "get", schema_saver, "lock-enabled"])
        if rc == 0:
            self.lock_enabled = clean_gsettings_value(out).lower() == "true"

        rc, out, _ = run_as_user(
            ["gsettings", "get", schema_power, "sleep-inactive-ac-timeout"])
        if rc == 0:
            try:
                self.sleep_ac_timeout = int(
                    clean_gsettings_value(out) or "0")
            except ValueError:
                self.sleep_ac_timeout = 0

        rc, out, _ = run_as_user(
            ["gsettings", "get", schema_power,
             "sleep-inactive-battery-timeout"])
        if rc == 0:
            try:
                self.sleep_battery_timeout = int(
                    clean_gsettings_value(out) or "0")
            except ValueError:
                self.sleep_battery_timeout = 0

        logind = parse_ini_section(Path("/etc/systemd/logind.conf"), "Login")
        self.lid_action = logind.get("HandleLidSwitch", "suspend")

        rc, out, _ = run_as_user(
            ["gsettings", "get", schema_power, "power-button-action"])
        if rc == 0:
            self.power_button = clean_gsettings_value(out) or "suspend"

        self.ac_poweroff_enabled = has_cron_poweroff()

        # GDM-Werte laden
        gdm = read_gdm_power()
        self.gdm_idle_delay = int(gdm.get("idle-delay", 300))
        self.gdm_sleep_ac = int(gdm.get("sleep-inactive-ac-timeout", 0))
        self.gdm_sleep_bat = int(
            gdm.get("sleep-inactive-battery-timeout", 0))
        # Custom nur, wenn Datei existiert und von Defaults abweicht
        self.gdm_custom = (
            GDM_DCONF_FILE.exists()
            and (
                self.gdm_sleep_ac > 0
                or self.gdm_sleep_bat > 0
                or self.gdm_idle_delay != 300
            )
        )

    def save(self) -> Tuple[bool, List[str]]:
        errors: List[str] = []
        schema_power = "org.gnome.settings-daemon.plugins.power"
        schema_session = "org.gnome.desktop.session"
        schema_saver = "org.gnome.desktop.screensaver"

        # Bildschirm
        rc, _, e = run_as_user(
            ["gsettings", "set", schema_session, "idle-delay",
             str(self.screen_timeout)])
        if rc != 0:
            errors.append(f"idle-delay: {e}")

        rc, _, e = run_as_user(
            ["gsettings", "set", schema_saver, "lock-enabled",
             "true" if self.lock_enabled else "false"])
        if rc != 0:
            errors.append(f"lock-enabled: {e}")

        # Sleep AC
        ac_type = "suspend" if self.sleep_ac_timeout > 0 else "nothing"
        for key, val in (
            ("sleep-inactive-ac-timeout", str(self.sleep_ac_timeout)),
            ("sleep-inactive-ac-type", ac_type),
        ):
            rc, _, e = run_as_user(["gsettings", "set", schema_power, key, val])
            if rc != 0:
                errors.append(f"{key}: {e}")

        # Sleep Akku
        bat_type = "suspend" if self.sleep_battery_timeout > 0 else "nothing"
        for key, val in (
            ("sleep-inactive-battery-timeout",
             str(self.sleep_battery_timeout)),
            ("sleep-inactive-battery-type", bat_type),
        ):
            rc, _, e = run_as_user(["gsettings", "set", schema_power, key, val])
            if rc != 0:
                errors.append(f"{key}: {e}")

        # Power-Taste
        rc, _, e = run_as_user(
            ["gsettings", "set", schema_power, "power-button-action",
             self.power_button])
        if rc != 0:
            errors.append(f"power-button-action: {e}")
        if _can_write_system():
            cur_pk = parse_ini_section(
                Path("/etc/systemd/logind.conf"), "Login"
            ).get("HandlePowerKey", "")
            tgt_pk = self.POWER_KEY_MAP.get(self.power_button, "ignore")
            if cur_pk != tgt_pk:
                if update_ini_key(Path("/etc/systemd/logind.conf"),
                                  "Login", "HandlePowerKey", tgt_pk):
                    run_command(["systemctl", "restart", "systemd-logind"])

        # Deckel
        logind = parse_ini_section(Path("/etc/systemd/logind.conf"), "Login")
        needs_change = any(
            logind.get(k) != self.lid_action for k in self.LID_KEYS)
        if needs_change:
            if _can_write_system():
                ok_all = True
                for k in self.LID_KEYS:
                    if not update_ini_key(
                        Path("/etc/systemd/logind.conf"),
                        "Login", k, self.lid_action
                    ):
                        ok_all = False
                if ok_all:
                    run_command(["systemctl", "restart", "systemd-logind"])
                else:
                    errors.append("logind.conf: Schreiben fehlgeschlagen")
            else:
                errors.append("Deckel-Aktion benötigt Root-Rechte")

        # Cron AC-Poweroff
        try:
            if self.ac_poweroff_enabled:
                if not enable_cron_poweroff():
                    errors.append("cron: konnte nicht aktiviert werden")
            else:
                if not disable_cron_poweroff():
                    errors.append("cron: konnte nicht deaktiviert werden")
        except Exception as e:
            errors.append(f"cron: {e}")

        # GDM / Sperrbildschirm
        if _can_write_system():
            if self.gdm_custom:
                gdm_cfg = {
                    "idle-delay": self.gdm_idle_delay,
                    "sleep-inactive-ac-timeout": self.gdm_sleep_ac,
                    "sleep-inactive-ac-type": (
                        "suspend" if self.gdm_sleep_ac > 0 else "nothing"),
                    "sleep-inactive-battery-timeout": self.gdm_sleep_bat,
                    "sleep-inactive-battery-type": (
                        "suspend" if self.gdm_sleep_bat > 0 else "nothing"),
                }
            else:
                # Sicherer Default: GDM schläft nie, Bildschirm aus nach 5 Min
                gdm_cfg = {
                    "idle-delay": 300,
                    "sleep-inactive-ac-timeout": 0,
                    "sleep-inactive-ac-type": "nothing",
                    "sleep-inactive-battery-timeout": 0,
                    "sleep-inactive-battery-type": "nothing",
                }
            if not write_gdm_power(gdm_cfg):
                errors.append("GDM-Sperrbildschirm: dconf-Update fehlgeschlagen")
        else:
            errors.append("GDM-Sperrbildschirm benötigt Root-Rechte")

        return (len(errors) == 0, errors)


# ============================================================================
# GTK GUI
# ============================================================================

def run_gui() -> int:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print("Keine grafische Anzeige verfügbar — Terminal-Menü wird genutzt.")
        return run_cli()

    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
    except Exception as e:
        print(f"GTK nicht verfügbar ({e}) — Terminal-Menü wird genutzt.")
        return run_cli()

    state = PowerState()
    state.load()

    class MainWindow(Gtk.Window):
        def __init__(self, st: PowerState):
            super().__init__(title="Power-Verwaltung")
            self.state = st
            self.set_border_width(14)
            self.set_default_size(560, 720)

            grid = Gtk.Grid()
            grid.set_row_spacing(6)
            grid.set_column_spacing(14)
            self.add(grid)

            row = 0
            header = Gtk.Label()
            header.set_markup("<b>Power-Verwaltung</b>")
            header.set_halign(Gtk.Align.START)
            header.set_margin_bottom(4)
            grid.attach(header, 0, row, 2, 1)
            row += 1

            # --- Bildschirm ---
            grid.attach(self._section("Bildschirm"), 0, row, 2, 1)
            row += 1
            grid.attach(self._lbl("Ausschalten nach:"), 0, row, 1, 1)
            self.combo_screen = self._timeout_combo(
                PowerState.SCREEN_TIMEOUTS, st.screen_timeout)
            grid.attach(self.combo_screen, 1, row, 1, 1)
            row += 1
            self.check_lock = Gtk.CheckButton(
                label="Bildschirm nach Leerlauf sperren")
            self.check_lock.set_active(st.lock_enabled)
            grid.attach(self.check_lock, 0, row, 2, 1)
            row += 1

            # --- Ruhezustand ---
            grid.attach(self._section("Ruhezustand"), 0, row, 2, 1)
            row += 1
            grid.attach(self._lbl("Bei Netzbetrieb:"), 0, row, 1, 1)
            self.combo_ac = self._timeout_combo(
                PowerState.SLEEP_TIMEOUTS, st.sleep_ac_timeout)
            grid.attach(self.combo_ac, 1, row, 1, 1)
            row += 1
            grid.attach(self._lbl("Bei Akku:"), 0, row, 1, 1)
            self.combo_bat = self._timeout_combo(
                PowerState.SLEEP_TIMEOUTS, st.sleep_battery_timeout)
            grid.attach(self.combo_bat, 1, row, 1, 1)
            row += 1
            self.check_acoff = Gtk.CheckButton(
                label="Bei Akku automatisch herunterfahren "
                      "(alle 5 Min prüfen)")
            self.check_acoff.set_active(st.ac_poweroff_enabled)
            grid.attach(self.check_acoff, 0, row, 2, 1)
            row += 1

            # --- Tasten & Deckel ---
            grid.attach(self._section("Tasten & Deckel"), 0, row, 2, 1)
            row += 1
            grid.attach(self._lbl("Power-Taste:"), 0, row, 1, 1)
            self.combo_pwr = self._option_combo(
                PowerState.POWER_BUTTON_OPTIONS, st.power_button)
            grid.attach(self.combo_pwr, 1, row, 1, 1)
            row += 1
            grid.attach(self._lbl("Deckel schließen:"), 0, row, 1, 1)
            self.combo_lid = self._option_combo(
                PowerState.LID_OPTIONS, st.lid_action)
            grid.attach(self.combo_lid, 1, row, 1, 1)
            row += 1

            # --- Sperrbildschirm (GDM) ---
            grid.attach(self._section("Sperrbildschirm (GDM)"), 0, row, 2, 1)
            row += 1
            self.check_gdm = Gtk.CheckButton(
                label="Eigene Regeln für Sperrbildschirm verwenden")
            self.check_gdm.set_active(st.gdm_custom)
            self.check_gdm.connect("toggled", self.on_gdm_toggled)
            grid.attach(self.check_gdm, 0, row, 2, 1)
            row += 1

            gdm_grid = Gtk.Grid()
            gdm_grid.set_row_spacing(4)
            gdm_grid.set_column_spacing(14)
            gdm_grid.set_margin_start(20)

            gdm_grid.attach(self._lbl("Bildschirm aus nach:"), 0, 0, 1, 1)
            self.combo_gdm_idle = self._timeout_combo(
                PowerState.SCREEN_TIMEOUTS, st.gdm_idle_delay)
            gdm_grid.attach(self.combo_gdm_idle, 1, 0, 1, 1)

            gdm_grid.attach(self._lbl("Ruhezustand Netzbetrieb:"), 0, 1, 1, 1)
            self.combo_gdm_ac = self._timeout_combo(
                PowerState.SLEEP_TIMEOUTS, st.gdm_sleep_ac)
            gdm_grid.attach(self.combo_gdm_ac, 1, 1, 1, 1)

            gdm_grid.attach(self._lbl("Ruhezustand Akku:"), 0, 2, 1, 1)
            self.combo_gdm_bat = self._timeout_combo(
                PowerState.SLEEP_TIMEOUTS, st.gdm_sleep_bat)
            gdm_grid.attach(self.combo_gdm_bat, 1, 2, 1, 1)

            grid.attach(gdm_grid, 0, row, 2, 1)
            row += 1
            self.gdm_grid = gdm_grid
            self._update_gdm_sensitivity(st.gdm_custom)

            # --- Buttons ---
            btn_box = Gtk.Box(spacing=6)
            btn_box.set_halign(Gtk.Align.END)
            btn_refresh = Gtk.Button(label="Aktualisieren")
            btn_refresh.connect("clicked", self.on_refresh)
            btn_adv = Gtk.Button(label="Erweitert")
            btn_adv.connect("clicked", self.on_advanced)
            btn_save = Gtk.Button(label="Speichern")
            btn_save.connect("clicked", self.on_save)
            btn_box.add(btn_refresh)
            btn_box.add(btn_adv)
            btn_box.add(btn_save)
            grid.attach(btn_box, 0, row, 2, 1)
            row += 1

            self.status_label = Gtk.Label()
            self.status_label.set_halign(Gtk.Align.START)
            self.status_label.set_line_wrap(True)
            grid.attach(self.status_label, 0, row, 2, 1)

        def _section(self, text: str) -> Gtk.Label:
            lbl = Gtk.Label()
            lbl.set_markup(f"<b>{text}</b>")
            lbl.set_halign(Gtk.Align.START)
            lbl.set_margin_top(8)
            return lbl

        def _lbl(self, text: str) -> Gtk.Label:
            lbl = Gtk.Label(label=text)
            lbl.set_halign(Gtk.Align.START)
            lbl.set_margin_start(10)
            return lbl

        def _timeout_combo(self, options: List[Tuple[str, int]],
                          current: int) -> Gtk.ComboBoxText:
            combo = Gtk.ComboBoxText()
            active_idx = 0
            found = False
            for i, (label, sec) in enumerate(options):
                combo.append(str(sec), label)
                if sec == current:
                    active_idx = i
                    found = True
            if not found:
                combo.append(str(current), f"Benutzerdefiniert ({current}s)")
                active_idx = len(options)
            combo.set_active(active_idx)
            return combo

        def _option_combo(self, options: List[Tuple[str, str]],
                          current: str) -> Gtk.ComboBoxText:
            combo = Gtk.ComboBoxText()
            active_idx = 0
            found = False
            for i, (label, val) in enumerate(options):
                combo.append(val, label)
                if val == current:
                    active_idx = i
                    found = True
            if not found and current:
                combo.append(current, f"Benutzerdefiniert ({current})")
                active_idx = len(options)
            combo.set_active(active_idx)
            return combo

        def _update_gdm_sensitivity(self, custom: bool) -> None:
            for w in (self.combo_gdm_idle, self.combo_gdm_ac,
                      self.combo_gdm_bat):
                w.set_sensitive(custom)

        def on_gdm_toggled(self, check: Gtk.CheckButton) -> None:
            self._update_gdm_sensitivity(check.get_active())

        def _read_widgets(self) -> PowerState:
            ns = PowerState()
            ns.screen_timeout = int(
                self.combo_screen.get_active_id() or "300")
            ns.lock_enabled = self.check_lock.get_active()
            ns.sleep_ac_timeout = int(
                self.combo_ac.get_active_id() or "0")
            ns.sleep_battery_timeout = int(
                self.combo_bat.get_active_id() or "0")
            ns.lid_action = self.combo_lid.get_active_id() or "suspend"
            ns.power_button = self.combo_pwr.get_active_id() or "suspend"
            ns.ac_poweroff_enabled = self.check_acoff.get_active()
            ns.gdm_custom = self.check_gdm.get_active()
            ns.gdm_idle_delay = int(
                self.combo_gdm_idle.get_active_id() or "300")
            ns.gdm_sleep_ac = int(
                self.combo_gdm_ac.get_active_id() or "0")
            ns.gdm_sleep_bat = int(
                self.combo_gdm_bat.get_active_id() or "0")
            return ns

        def on_save(self, _btn) -> None:
            ns = self._read_widgets()
            ok, errors = ns.save()
            if ok:
                self.state = ns
                self.status_label.set_text("✅ Gespeichert.")
            else:
                self.status_label.set_text(
                    "❌ Fehler:\n" + "\n".join(f"  - {e}" for e in errors))

        def on_refresh(self, _btn) -> None:
            self.state.load()
            self.combo_screen.set_active_id(str(self.state.screen_timeout))
            self.check_lock.set_active(self.state.lock_enabled)
            self.combo_ac.set_active_id(str(self.state.sleep_ac_timeout))
            self.combo_bat.set_active_id(
                str(self.state.sleep_battery_timeout))
            self.combo_lid.set_active_id(self.state.lid_action)
            self.combo_pwr.set_active_id(self.state.power_button)
            self.check_acoff.set_active(self.state.ac_poweroff_enabled)
            self.check_gdm.set_active(self.state.gdm_custom)
            self.combo_gdm_idle.set_active_id(str(self.state.gdm_idle_delay))
            self.combo_gdm_ac.set_active_id(str(self.state.gdm_sleep_ac))
            self.combo_gdm_bat.set_active_id(str(self.state.gdm_sleep_bat))
            self._update_gdm_sensitivity(self.state.gdm_custom)
            self.status_label.set_text("🔄 Aktualisiert.")

        def on_advanced(self, _btn) -> None:
            AdvancedWindow(self).show_all()

    class AdvancedWindow(Gtk.Window):
        def __init__(self, parent: Gtk.Window):
            super().__init__(title="Erweitert — alle Regeln")
            self.parent_win = parent
            self.set_border_width(12)
            self.set_default_size(950, 600)

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.add(vbox)

            self.collector = RuleCollector()
            self.collector.collect_all()

            self.header = Gtk.Label()
            self.header.set_halign(Gtk.Align.START)
            vbox.pack_start(self.header, False, False, 0)

            self.store = Gtk.ListStore(str, str, str)
            for r in self.collector.rules:
                self.store.append([r["source"], r["key"], r["value"]])

            self.tree = Gtk.TreeView(model=self.store)
            for i, title in enumerate(["Quelle", "Schlüssel", "Wert"]):
                renderer = Gtk.CellRendererText()
                col = Gtk.TreeViewColumn(title, renderer, text=i)
                col.set_resizable(True)
                self.tree.append_column(col)

            scroll = Gtk.ScrolledWindow()
            scroll.set_vexpand(True)
            scroll.add(self.tree)
            vbox.pack_start(scroll, True, True, 0)

            hint = Gtk.Label()
            hint.set_markup(
                "<small>Direkt editierbar: gsettings, logind.conf und "
                "GDM (Sperrbildschirm). Zeile wählen → Bearbeiten.</small>")
            hint.set_halign(Gtk.Align.START)
            vbox.pack_start(hint, False, False, 0)

            btn_box = Gtk.Box(spacing=6)
            btn_box.set_halign(Gtk.Align.END)
            btn_reload = Gtk.Button(label="Neu laden")
            btn_reload.connect("clicked", self.on_reload)
            btn_edit = Gtk.Button(label="Bearbeiten")
            btn_edit.connect("clicked", self.on_edit)
            btn_close = Gtk.Button(label="Schließen")
            btn_close.connect("clicked", lambda _: self.destroy())
            btn_box.add(btn_reload)
            btn_box.add(btn_edit)
            btn_box.add(btn_close)
            vbox.pack_start(btn_box, False, False, 0)

            self._refresh_header()

        def _refresh_header(self) -> None:
            self.header.set_markup(
                f"<b>{len(self.collector.rules)} Regel(n) gefunden</b>")

        def on_reload(self, _btn) -> None:
            self.collector = RuleCollector()
            self.collector.collect_all()
            self.store.clear()
            for r in self.collector.rules:
                self.store.append([r["source"], r["key"], r["value"]])
            self._refresh_header()

        def on_edit(self, _btn) -> None:
            selection = self.tree.get_selection()
            model, it = selection.get_selected()
            if it is None:
                return
            source, key, value = model[it][0], model[it][1], model[it][2]

            editable_gs = source == "gsettings (Benutzer)"
            editable_ini = "logind.conf" in source
            editable_gdm = source == "GDM (Sperrbildschirm)"
            if not (editable_gs or editable_ini or editable_gdm):
                self._msg("Diese Regel kann nicht direkt bearbeitet werden.\n"
                          f"Quelle: {source}")
                return

            dlg = Gtk.Dialog(
                title="Wert bearbeiten", transient_for=self, modal=True,
                buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                         Gtk.STOCK_OK, Gtk.ResponseType.OK))
            box = dlg.get_content_area()
            box.set_spacing(8)
            box.set_border_width(10)
            box.add(Gtk.Label(label=f"Quelle: {source}\nSchlüssel: {key}"))
            entry = Gtk.Entry()
            entry.set_text(value)
            box.add(entry)
            dlg.show_all()
            resp = dlg.run()
            new_val = entry.get_text().strip()
            dlg.destroy()
            if resp != Gtk.ResponseType.OK or not new_val:
                return

            if editable_gs:
                parts = key.split(None, 1)
                if len(parts) != 2:
                    self._msg("Schema/Key nicht extrahierbar.")
                    return
                schema, gkey = parts
                rc, _, err = run_as_user(
                    ["gsettings", "set", schema, gkey, new_val])
                if rc == 0:
                    self._msg("✅ Gespeichert.")
                    self.on_reload(None)
                else:
                    self._msg(f"❌ Fehler: {err}")
            elif editable_ini:
                if not _can_write_system():
                    self._msg("⚠️  Root-Rechte erforderlich.")
                    return
                ok = update_ini_key(Path("/etc/systemd/logind.conf"),
                                    "Login", key, new_val)
                if ok:
                    run_command(["systemctl", "restart", "systemd-logind"])
                    self._msg("✅ Gespeichert.")
                    self.on_reload(None)
                else:
                    self._msg("❌ Schreiben fehlgeschlagen.")
            elif editable_gdm:
                if not _can_write_system():
                    self._msg("⚠️  Root-Rechte erforderlich.")
                    return
                gdm_cfg = read_gdm_power()
                if key in ("idle-delay", "sleep-inactive-ac-timeout",
                           "sleep-inactive-battery-timeout"):
                    try:
                        gdm_cfg[key] = int(new_val)
                    except ValueError:
                        self._msg("❌ Bitte eine ganze Zahl eingeben.")
                        return
                elif key in ("sleep-inactive-ac-type",
                             "sleep-inactive-battery-type"):
                    gdm_cfg[key] = new_val.strip("'\"")
                else:
                    self._msg("❌ Unbekannter GDM-Schlüssel.")
                    return
                if write_gdm_power(gdm_cfg):
                    self._msg("✅ Gespeichert.")
                    self.on_reload(None)
                else:
                    self._msg("❌ Schreiben fehlgeschlagen.")

        def _msg(self, text: str) -> None:
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK, text=text)
            dlg.run()
            dlg.destroy()

    win = MainWindow(state)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()
    return 0


# ============================================================================
# CLI-Fallback
# ============================================================================

def run_cli() -> int:
    state = PowerState()
    state.load()
    collector = RuleCollector()
    collector.collect_all()

    while True:
        print("\n" + "=" * 62)
        print("  🔋  POWER-VERWALTUNG (Terminal)  🔋")
        print("=" * 62)
        print("Bildschirm")
        print(f"  1. Ausschalten nach:        {state.screen_timeout}s")
        print(f"  2. Nach Leerlauf sperren:   "
              f"{'an' if state.lock_enabled else 'aus'}")
        print("Ruhezustand")
        print(f"  3. Bei Netzbetrieb:         {state.sleep_ac_timeout}s")
        print(f"  4. Bei Akku:                "
              f"{state.sleep_battery_timeout}s")
        print(f"  5. Bei Akku herunterfahren: "
              f"{'AN' if state.ac_poweroff_enabled else 'AUS'}")
        print("Tasten & Deckel")
        print(f"  6. Power-Taste:             {state.power_button}")
        print(f"  7. Deckel schließen:        {state.lid_action}")
        print("Sperrbildschirm (GDM)")
        print(f"  8. Eigene GDM-Regeln:       "
              f"{'AN' if state.gdm_custom else 'AUS (Standard: kein Sleep)'}")
        print(f"     Bildschirm aus:          {state.gdm_idle_delay}s")
        print(f"     Sleep Netzbetrieb:       {state.gdm_sleep_ac}s")
        print(f"     Sleep Akku:              {state.gdm_sleep_bat}s")
        print("-" * 62)
        print("s. Speichern   a. Erweitert   r. Aktualisieren   q. Beenden")
        choice = input("\nAuswahl: ").strip().lower()

        if choice == "1":
            state.screen_timeout = _pick_timeout(
                PowerState.SCREEN_TIMEOUTS, state.screen_timeout)
        elif choice == "2":
            state.lock_enabled = not state.lock_enabled
        elif choice == "3":
            state.sleep_ac_timeout = _pick_timeout(
                PowerState.SLEEP_TIMEOUTS, state.sleep_ac_timeout)
        elif choice == "4":
            state.sleep_battery_timeout = _pick_timeout(
                PowerState.SLEEP_TIMEOUTS, state.sleep_battery_timeout)
        elif choice == "5":
            state.ac_poweroff_enabled = not state.ac_poweroff_enabled
        elif choice == "6":
            state.power_button = _pick_option(
                PowerState.POWER_BUTTON_OPTIONS, state.power_button)
        elif choice == "7":
            state.lid_action = _pick_option(
                PowerState.LID_OPTIONS, state.lid_action)
        elif choice == "8":
            state.gdm_custom = not state.gdm_custom
            if state.gdm_custom:
                state.gdm_idle_delay = _pick_timeout(
                    PowerState.SCREEN_TIMEOUTS, state.gdm_idle_delay)
                state.gdm_sleep_ac = _pick_timeout(
                    PowerState.SLEEP_TIMEOUTS, state.gdm_sleep_ac)
                state.gdm_sleep_bat = _pick_timeout(
                    PowerState.SLEEP_TIMEOUTS, state.gdm_sleep_bat)
        elif choice == "s":
            ok, errs = state.save()
            if ok:
                print("✅ Gespeichert.")
            else:
                print("❌ Fehler:")
                for e in errs:
                    print(f"  - {e}")
        elif choice == "a":
            _cli_advanced(collector)
        elif choice == "r":
            state.load()
            collector = RuleCollector()
            collector.collect_all()
            print("🔄 Aktualisiert.")
        elif choice == "q":
            return 0


def _pick_timeout(options: List[Tuple[str, int]], current: int) -> int:
    print("Timeout:")
    matched = False
    for i, (label, sec) in enumerate(options, 1):
        mark = " [aktuell]" if sec == current else ""
        print(f"  {i}. {label} ({sec}s){mark}")
        if sec == current:
            matched = True
    if not matched:
        print(f"     (aktuell: {current}s — benutzerdefiniert)")
    try:
        idx = int(input("Nummer: ").strip()) - 1
        if 0 <= idx < len(options):
            return options[idx][1]
    except ValueError:
        pass
    return current


def _pick_option(options: List[Tuple[str, str]], current: str) -> str:
    matched = False
    for i, (label, val) in enumerate(options, 1):
        mark = " [aktuell]" if val == current else ""
        print(f"  {i}. {label} ({val}){mark}")
        if val == current:
            matched = True
    if not matched:
        print(f"     (aktuell: {current} — benutzerdefiniert)")
    try:
        idx = int(input("Nummer: ").strip()) - 1
        if 0 <= idx < len(options):
            return options[idx][1]
    except ValueError:
        pass
    return current


def _cli_advanced(collector: RuleCollector) -> None:
    if not collector.rules:
        print("Keine Regeln gefunden.")
        return
    w1 = min(max(len(r["source"]) for r in collector.rules) + 2, 40)
    w2 = min(max(len(r["key"]) for r in collector.rules) + 2, 50)
    w3 = 50
    print(f"\n{'Quelle':<{w1}} {'Schlüssel':<{w2}} {'Wert':<{w3}}")
    print("-" * (w1 + w2 + w3 + 2))
    for r in collector.rules:
        src = r["source"][:w1 - 1]
        key = r["key"][:w2 - 1]
        val = r["value"][:w3 - 3] + "..." if len(r["value"]) > w3 else r["value"]
        print(f"{src:<{w1}} {key:<{w2}} {val:<{w3}}")


# ============================================================================
# Main
# ============================================================================

def main() -> int:
    _elevate_if_needed()
    print("🔋 Power-Manager für Debian + GNOME")
    if _is_root():
        print(f"ℹ️  Root aktiv — Benutzerkontext: '{_real_username()}'.")
    else:
        print("ℹ️  Keine Root-Rechte — nur Lesezugriff / Benutzereinstellungen.")
    try:
        return run_gui()
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
