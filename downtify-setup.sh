#!/usr/bin/env bash
# Vaultune: Jellyfin-Login -> eigenes Downtify je Nutzer -> Picard -> private Jellyfin-Playlist
#sudo BASE=/mnt/media/vaultune bash install.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Mit sudo ausführen" >&2; exit 1; }
BASE=${BASE:-$(dirname "$(readlink -f "$0")")}
[[ $BASE =~ ^/[A-Za-z0-9_./-]+$ ]] || { echo "Pfad ohne Leer-/Sonderzeichen nötig: $BASE" >&2; exit 1; }
BIND=${BIND:-127.0.0.1}; PORT=${PORT:-8099}
IMAGE=ghcr.io/henriquesebastiao/downtify:3.14.0
STATE=/var/lib/jfimport; ETC=/etc/jfimport

had_nginx=0; command -v nginx >/dev/null && had_nginx=1
apt-get update
apt-get install -y python3 picard ffmpeg libchromaprint-tools python3-mutagen nginx acl curl openssl
command -v docker >/dev/null || apt-get install -y docker.io
systemctl enable --now docker
(( had_nginx )) || systemctl disable --now nginx
for s in jfimport-web jfimport-worker.timer jfimport-provision.path jfimport-proxy; do systemctl disable --now "$s" 2>/dev/null || true; done

groupadd -rf jfimport
for u in jfweb jfwork; do id "$u" &>/dev/null || useradd -r -g jfimport -d "$STATE" -s /usr/sbin/nologin "$u"; done
install -d -m 755 "$STATE" "$STATE/downtify" /opt/jfimport "$ETC"
install -d -o jfweb -g jfimport -m 2750 "$STATE/users"
install -d -o jfwork -g jfimport -m 750 "$STATE/state" "$STATE/picard"
for d in "$BASE/downloads" "$BASE/music"; do
  [[ -d $d ]] || install -d -m 755 "$d"
  setfacl -m u:jfwork:rwx "$d"
done
d=$BASE
while [[ $d != / ]]; do runuser -u jfwork -- test -x "$d" || setfacl -m u:jfwork:x "$d"; d=$(dirname "$d"); done

# Zugangsdaten
JF_URL=${JF_URL:-http://127.0.0.1:8096}
[[ -n ${JF_API_KEY:-} ]] || JF_API_KEY=$(sed -n 's/^JF_API_KEY=//p' "$ETC/worker.env" 2>/dev/null || true)
[[ -n $JF_API_KEY ]] || { read -rsp "Jellyfin API-Schlüssel (Dashboard > API-Schlüssel): " JF_API_KEY; echo; }
[[ $JF_API_KEY =~ ^[A-Za-z0-9]+$ ]] || { echo "Ungültiger Schlüssel" >&2; exit 1; }
curl -fsS -o /dev/null -H @<(printf 'Authorization: MediaBrowser Token="%s"' "$JF_API_KEY") "$JF_URL/System/Info" \
  || { echo "Jellyfin unter $JF_URL nicht erreichbar oder Schlüssel falsch (JF_URL=... setzen)" >&2; exit 1; }
printf 'JF_URL=%s\nBASE=%s\nIMAGE=%s\n' "$JF_URL" "$BASE" "$IMAGE" >"$ETC/common.env"
(umask 077; printf 'JF_API_KEY=%s\n' "$JF_API_KEY" >"$ETC/worker.env")

cat >/opt/jfimport/app.py <<'PYEOF'
#!/usr/bin/env python3
import fcntl, json, os, re, secrets, shutil, socket, subprocess, sys, threading, time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode
from urllib.request import Request, urlopen

E = os.environ
STATE, BASE = Path("/var/lib/jfimport"), Path(E["BASE"])
USERS, DL, MUSIC = STATE / "users", BASE / "downloads", BASE / "music"
EXT = {".flac", ".mp3", ".m4a", ".ogg", ".opus"}
NAME = re.compile(r"[\w@-][\w .@-]*")

def api(method, path, token="", params=None, body=None):
    auth = f'MediaBrowser Client="vaultune", Device="server", DeviceId="{secrets.token_hex(8)}", Version="1"'
    if token:
        auth += f', Token="{token}"'
    url = E["JF_URL"].rstrip("/") + path + ("?" + urlencode(params) if params else "")
    data = None if body is None else json.dumps(body).encode()
    with urlopen(Request(url, data, {"Authorization": auth, "Content-Type": "application/json"}, method=method), timeout=60) as r:
        raw = r.read()
    return json.loads(raw) if raw else None

def write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)

def clean(s):
    return re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", str(s)).strip(" .")[:120] or "Unbekannt"

def files(d):
    return sorted(p for p in d.rglob("*") if p.is_file() and not p.is_symlink()) if d.is_dir() else []

def audio(d):
    return [p for p in files(d) if p.suffix.lower() in EXT]

# ---------- Login ----------
SESSIONS, FAILS, LOCK = {}, {}, threading.Lock()

def register(uid, name):
    if not re.fullmatch(r"[0-9a-f]{32}", uid):
        raise ValueError("uid")
    with LOCK:
        f = USERS / f"{uid}.json"
        if f.exists():
            u = json.loads(f.read_text())
        else:
            safe = re.sub(r"[^\w .@-]", "_", name).strip(" .")
            if safe != name or not safe:
                safe = f"{safe or 'user'}-{uid[:8]}"
            used = {json.loads(p.read_text())["port"] for p in USERS.glob("*.json")}
            u = {"uid": uid, "name": safe, "port": next(p for p in range(18000, 18999) if p not in used)}
        write(f, u)  # löst jfimport-provision aus
    return u

class Web(BaseHTTPRequestHandler):
    timeout = 90

    def sid(self):
        c = SimpleCookie(self.headers.get("Cookie", "")).get("jfsid")
        return c.value if c else ""

    def send(self, code, body="", headers=()):
        data = body.encode()
        self.send_response(code)
        for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                     ("Cache-Control", "no-store"), *headers):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def page(self, code, msg=""):
        self.send(code, '<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
                  '<title>Vaultune Anmeldung</title><style>:root{color-scheme:light dark}body{font:16px system-ui;max-width:20rem;margin:15vh auto;padding:0 1rem}'
                  'input,button{font:inherit;box-sizing:border-box;width:100%;padding:.6rem;margin:.3rem 0}</style><h1>Vaultune</h1>'
                  f'<p>{msg}</p><form method=post action=/_jf/login><input name=user placeholder="Jellyfin-Benutzer" required autocomplete=username>'
                  '<input name=pw type=password placeholder=Passwort autocomplete=current-password><button>Anmelden</button></form>')

    def do_GET(self):
        s = SESSIONS.get(self.sid())
        if self.path == "/_auth":
            if s and s["exp"] > time.time():
                return self.send(204, headers=[("X-Port", str(s["port"]))])
            return self.send(401)
        if self.path == "/_jf/logout":
            SESSIONS.pop(self.sid(), None)
        self.page(200)

    def do_POST(self):
        n = self.headers.get("Content-Length", "")
        if self.path != "/_jf/login" or not n.isdigit() or int(n) > 4096:
            return self.send(400)
        f = {k: v[0] for k, v in parse_qs(self.rfile.read(int(n)).decode(errors="replace")).items()}
        ip = self.headers.get("X-Real-IP", "?")
        recent = [t for t in FAILS.get(ip, []) if t > time.time() - 300]
        if len(recent) >= 5:
            return self.page(429, "Zu viele Versuche, 5 Minuten warten.")
        try:
            r = api("POST", "/Users/AuthenticateByName", body={"Username": f.get("user", ""), "Pw": f.get("pw", "")})
            api("POST", "/Sessions/Logout", r["AccessToken"])  # Token wird nicht gespeichert
        except Exception:
            FAILS[ip] = recent + [time.time()]
            return self.page(401, "Anmeldung fehlgeschlagen.")
        u = register(r["User"]["Id"], r["User"]["Name"])
        for _ in range(60):
            try:
                urlopen(f"http://127.0.0.1:{u['port']}/", timeout=2).close()
                break
            except OSError:
                time.sleep(1)
        else:
            return self.page(503, "Downtify startet noch. Erneut anmelden.")
        sid = secrets.token_urlsafe(32)
        SESSIONS[sid] = {"port": u["port"], "exp": time.time() + 43200}
        secure = "; Secure" if self.headers.get("X-Scheme") == "https" else ""
        self.send(303, headers=[("Location", "/"), ("Set-Cookie", f"jfsid={sid}; HttpOnly; SameSite=Strict; Path=/{secure}")])

# ---------- Container je Nutzer (läuft als root, Eingaben strikt prüfen) ----------
def provision():
    import grp, pwd
    ids = f"{pwd.getpwnam('jfwork').pw_uid}:{grp.getgrnam('jfimport').gr_gid}"
    for f in USERS.glob("*.json"):
        u = json.loads(f.read_text())
        uid, name, port = u["uid"], u["name"], u["port"]
        if not (re.fullmatch(r"[0-9a-f]{32}", uid) and uid == f.stem and NAME.fullmatch(name)
                and type(port) is int and 18000 <= port <= 18999):
            continue
        dl, data = DL / name, STATE / "downtify" / uid
        if dl.is_symlink():
            continue
        for d in (dl, data):
            d.mkdir(exist_ok=True)
            shutil.chown(d, "jfwork", "jfimport")
        c = f"downtify-{uid[:12]}"
        if subprocess.run(["docker", "start", c], capture_output=True).returncode:
            subprocess.run(["docker", "run", "-d", "--name", c, "--restart", "unless-stopped", "--user", ids,
                            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "-e", "HOME=/data",
                            "-p", f"127.0.0.1:{port}:8000", "-v", f"{dl}:/downloads", "-v", f"{data}:/data",
                            E["IMAGE"]], check=True)

# ---------- Sortieren und Playlisten (jfwork) ----------
def ahash(f):
    """MD5 der Audiopakete: unabhängig von Tags und Dateiname."""
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"],
                          capture_output=True, text=True, check=True, timeout=600).stdout.strip()

def picard(src, out, n):
    home = STATE / "picard"
    opts = {"rename_files": "true", "move_files": "true", "move_files_to": f'"{out}"', "delete_empty_dirs": "false",
            "selected_file_naming_script_id": "Preset 2", "enable_tag_saving": "true", "acoustid_fpcalc": "/usr/bin/fpcalc",
            "check_for_updates": "false", "check_for_plugin_updates": "false",
            "cluster_lookup_threshold": "0.8", "file_lookup_threshold": "0.8"}
    (home / "picard.ini").write_text("[setting]\n" + "".join(f"{k}={v}\n" for k, v in opts.items()))
    wait = str(20 + 3 * n)
    argv = ["picard", "-s", "-M", "-N", "-P", "-c", str(home / "picard.ini")]
    for c in (["LOAD", str(src)], ["CLUSTER"], ["LOOKUP", "CLUSTERED"], ["PAUSE", wait], ["SCAN"], ["PAUSE", wait],
              ["SAVE_MATCHED"], ["PAUSE", "10"], ["QUIT", "FORCE"]):
        argv += ["-e", *c]
    subprocess.run(argv, check=True, timeout=14400, env={**E, "QT_QPA_PLATFORM": "offscreen", "HOME": str(home), "JF_API_KEY": ""})

def place(f, dest):
    h, i, t = ahash(f), 0, dest
    while t.exists() and ahash(t) != h:
        i += 1
        t = dest.with_name(f"{dest.stem} ({i}){dest.suffix}")
    if not t.exists():
        t.parent.mkdir(parents=True, exist_ok=True)
        tmp = t.with_name(f".{t.name}.part")
        shutil.copyfile(f, tmp)
        os.replace(tmp, t)
    return h, str(t.relative_to(MUSIC))

def by_tags(f, name):
    """Rückfall ohne MusicBrainz-Treffer: vorhandene Downtify-Tags, Schema wie Preset 2."""
    import mutagen
    m = mutagen.File(f, easy=True) or {}
    tag = lambda k, d: (m.get(k) or [d])[0]
    nr = str(tag("tracknumber", "0")).split("/")[0]
    title = clean(tag("title", f.stem))
    return (MUSIC / name / clean(tag("albumartist", tag("artist", "Unbekannt"))) / clean(tag("album", "Unbekannt"))
            / f"{nr.zfill(2)}. {title}{f.suffix.lower()}")

def sort_user(u, st, save):
    name, root, out = u["name"], DL / u["name"], DL / ".work" / u["uid"]
    new = audio(root)
    everything = files(root) + files(out)
    if not everything or time.time() - max(p.stat().st_mtime for p in everything) < int(E.get("QUIET", "600")):
        return
    here = {str(p.relative_to(root)): ahash(p) for p in new}
    st["seen"].update(here)
    for m in root.rglob("*.m3u*"):
        pl = st["pl"].setdefault(m.stem, [])
        for line in m.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            p = root / line[11:] if line.startswith("/downloads/") else Path(os.path.normpath(m.parent / line))
            h = st["seen"].get(str(p.relative_to(root))) if p.is_relative_to(root) else None
            if h and h not in pl:
                pl.append(h)
                st["dirty"] = True
    save()
    if new:
        out.mkdir(parents=True, exist_ok=True)
        try:
            picard(root, out, len(new))
        except (subprocess.SubprocessError, OSError) as e:
            print("Picard:", e, file=sys.stderr)
    for f, dest in ([(f, MUSIC / name / f.relative_to(out)) for f in audio(out)] + [(f, None) for f in audio(root)]):
        h, rel = place(f, dest or by_tags(f, name))
        st["lib"][h] = rel
        st["dirty"] = True
        save()
        f.unlink()
    shutil.rmtree(out, ignore_errors=True)

def sync(u, st):
    key, q = E["JF_API_KEY"], {"userId": u["uid"], "recursive": "true"}
    wanted = {st["lib"][h] for hs in st["pl"].values() for h in hs if h in st["lib"]}
    api("POST", "/Library/Refresh", key)
    end = time.time() + 1800
    while True:
        time.sleep(15)
        idle = all(t["State"] == "Idle" for t in api("GET", "/ScheduledTasks", key) if t.get("Key") == "RefreshLibrary")
        names = {}
        for i in api("GET", "/Items", key, {**q, "includeItemTypes": "Audio", "fields": "Path"})["Items"]:
            p = i.get("Path") or ""
            names.setdefault(p.rsplit("/", 1)[-1], []).append((p, i["Id"]))
        ids = {}
        for rel in wanted:  # Pfad-Suffix: unabhängig vom Mountpunkt in Jellyfin
            for p, iid in names.get(rel.rsplit("/", 1)[-1], []):
                if p.endswith("/" + rel):
                    ids[rel] = iid
        if idle and len(ids) == len(wanted):
            break
        if time.time() > end:
            raise TimeoutError(f"{len(wanted) - len(ids)} Titel fehlen in Jellyfin (Bibliothek prüfen)")
    found = {i["Id"] for i in api("GET", "/Items", key, {**q, "includeItemTypes": "Playlist"})["Items"]}
    for title, hashes in st["pl"].items():
        want = list(dict.fromkeys(ids[st["lib"][h]] for h in hashes if st["lib"].get(h) in ids))
        if not want:
            continue
        pid = st["pid"].get(title)
        if pid not in found:
            st["pid"][title] = api("POST", "/Playlists", key, body={"Name": title, "Ids": want, "UserId": u["uid"],
                                   "MediaType": "Audio", "IsPublic": False})["Id"]
            continue
        have = {i["Id"] for i in api("GET", f"/Playlists/{pid}/Items", key, {"userId": u["uid"]})["Items"]}
        add = [x for x in want if x not in have]
        for n in range(0, len(add), 100):
            api("POST", f"/Playlists/{pid}/Items", key, {"ids": ",".join(add[n:n + 100]), "userId": u["uid"]})

def worker():
    with open(STATE / "state" / "lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        bad = False
        for f in USERS.glob("*.json"):
            try:
                u, sf = json.loads(f.read_text()), STATE / "state" / f.name
                st = json.loads(sf.read_text()) if sf.exists() else {"seen": {}, "lib": {}, "pl": {}, "pid": {}, "dirty": False}
                save = lambda: write(sf, st)
                sort_user(u, st, save)
                if st["dirty"]:
                    sync(u, st)
                    st["dirty"] = False
                    save()
            except Exception as e:
                bad = True
                print(f.stem, type(e).__name__, e, file=sys.stderr)
        sys.exit(1 if bad else 0)

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "web":
        ThreadingHTTPServer(("127.0.0.1", 8098), Web).serve_forever()
    else:
        {"provision": provision, "worker": worker}[mode]()
PYEOF
chmod 644 /opt/jfimport/app.py

# Proxy: eigene nginx-Instanz, vorhandene Konfiguration bleibt unberührt
TLS=""; SCHEME=http
if [[ $BIND != 127.0.0.1 ]]; then
  [[ -f $ETC/tls.key ]] || (umask 077; openssl req -x509 -newkey rsa:3072 -nodes -days 825 -subj "/CN=$(hostname)" \
    -keyout "$ETC/tls.key" -out "$ETC/tls.crt" 2>/dev/null)
  TLS="ssl; ssl_certificate $ETC/tls.crt; ssl_certificate_key $ETC/tls.key"; SCHEME=https
fi
cat >"$ETC/nginx.conf" <<'EOF'
user www-data;
pid /run/jfimport-nginx.pid;
error_log stderr;
events {}
http {
  access_log off;
  map $http_upgrade $conn { default upgrade; '' close; }
  server {
    listen @LISTEN@;
    absolute_redirect off;
    client_max_body_size 20m;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Scheme $scheme;
    location /_jf/ { proxy_read_timeout 90s; proxy_pass http://127.0.0.1:8098; }
    location = /_auth { internal; proxy_pass http://127.0.0.1:8098; proxy_pass_request_body off; proxy_set_header Content-Length ""; }
    location @login { return 302 /_jf/login; }
    location / {
      auth_request /_auth;
      auth_request_set $port $upstream_http_x_port;
      error_page 401 = @login;
      proxy_pass http://127.0.0.1:$port;
      proxy_http_version 1.1;
      proxy_set_header Host $http_host;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection $conn;
      proxy_read_timeout 3600s;
    }
  }
}
EOF
sed -i "s|@LISTEN@;|$BIND:$PORT $TLS;|" "$ETC/nginx.conf"

unit() { printf '%s\n' "${@:2}" >"/etc/systemd/system/$1"; }
PY="/usr/bin/python3 /opt/jfimport/app.py"
HARD=$'NoNewPrivileges=yes\nProtectSystem=strict\nProtectHome=yes\nPrivateTmp=yes'
unit jfimport-web.service "[Service]" User=jfweb Group=jfimport UMask=0027 "EnvironmentFile=$ETC/common.env" \
  "ExecStart=$PY web" Restart=on-failure "$HARD" "ReadWritePaths=$STATE/users" "[Install]" WantedBy=multi-user.target
unit jfimport-provision.service "[Unit]" After=docker.service Requires=docker.service "[Service]" Type=oneshot \
  "EnvironmentFile=$ETC/common.env" "ExecStart=$PY provision"
unit jfimport-provision.path "[Path]" "PathChanged=$STATE/users" "[Install]" WantedBy=multi-user.target
unit jfimport-worker.service "[Service]" Type=oneshot User=jfwork Group=jfimport UMask=0022 "EnvironmentFile=$ETC/common.env" \
  "EnvironmentFile=$ETC/worker.env" "ExecStart=$PY worker" TimeoutStartSec=infinity "$HARD" "ReadWritePaths=$STATE $BASE"
unit jfimport-worker.timer "[Timer]" OnBootSec=2min OnUnitInactiveSec=5min "[Install]" WantedBy=timers.target
unit jfimport-proxy.service "[Unit]" After=network-online.target Wants=network-online.target "[Service]" \
  "ExecStart=/usr/sbin/nginx -c $ETC/nginx.conf -g 'daemon off;'" Restart=on-failure "[Install]" WantedBy=multi-user.target
docker pull "$IMAGE"
systemctl daemon-reload
systemctl enable --now jfimport-web.service jfimport-provision.path jfimport-worker.timer jfimport-proxy.service

# ---------- Kurztest ----------
echo; echo "== Test =="; FAIL=0
check() { if "${@:2}" >/dev/null 2>&1; then echo "OK    $1"; else echo "FEHLER $1"; FAIL=1; fi; }
URL=$SCHEME://$([[ $BIND == 0.0.0.0 ]] && echo 127.0.0.1 || echo "$BIND"):$PORT
status() { [[ $(curl -ks -o /dev/null -w '%{http_code}' "$URL$1") == "$2" ]]; }
sleep 3
check "Login-Seite (200)" status /_jf/login 200
check "Downtify ohne Login gesperrt (302)" status / 302
T=00000000000000000000000000000000
if [[ ! -e $STATE/users/$T.json && ! -e $BASE/downloads/_selftest ]]; then
  echo "{\"uid\":\"$T\",\"name\":\"_selftest\",\"port\":18999}" >"$STATE/users/$T.json"
  chgrp jfimport "$STATE/users/$T.json"
  check "Downtify-Container startet und antwortet" curl -fs --retry 45 --retry-delay 2 --retry-all-errors http://127.0.0.1:18999/
  docker rm -f "downtify-${T:0:12}" >/dev/null 2>&1 || true
  rm -rf "$STATE/users/$T.json" "$STATE/downtify/$T" "$BASE/downloads/_selftest"
fi
check "Picard startet headless" runuser -u jfwork -- env QT_QPA_PLATFORM=offscreen HOME="$STATE/picard" \
  timeout 90 picard -s -M -N -P -e QUIT FORCE
check "Worker-Lauf" systemctl start jfimport-worker.service
for s in web.service proxy.service provision.path worker.timer; do check "Dienst jfimport-$s" systemctl is-active "jfimport-$s"; done
echo; echo "GUI: $URL   Logs: journalctl -u 'jfimport-*' -e"
exit $FAIL
