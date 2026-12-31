"""SAASS (SAASS As A Stupid Service): check Docker containers for newer images and update them.

Talks to the Docker Engine API over the mounted socket for checks, and runs
`docker compose` in each container's own project directory for updates, so
the compose files stay the source of truth.
"""
import http.client
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from datetime import time as clock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

VERSION = "1.2.5"
SOCKET = "/var/run/docker.sock"
PORT = int(os.environ.get("PORT", "8099"))
CHECK_HOURS = float(os.environ.get("CHECK_HOURS", "6"))
IGNORE = {n.strip() for n in os.environ.get("IGNORE", "").split(",") if n.strip()}
ALLOWED_HOSTS = {h.strip() for h in os.environ.get(
    "ALLOWED_HOSTS", f"localhost:{PORT},127.0.0.1:{PORT}").split(",")}
NTFY_URL = os.environ.get("NTFY_URL", "")
SETTINGS_FILE = Path(os.environ.get("DATA_DIR", "/data")) / "settings.json"
UPGRADE_FILE = SETTINGS_FILE.with_name("upgrade.json")  # exists while SAASS replaces itself
WAIT_SECONDS = "180"
HERE = Path(__file__).parent
INDEX = (HERE / "index.html").read_bytes()
FONTS = {f.name: f.read_bytes() for f in (HERE / "fonts").glob("*.ttf")}
SELF_ID = socket.gethostname()
API_ERRORS = (RuntimeError, OSError, http.client.HTTPException)

CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"

state = {"containers": [], "checked_at": None, "checking": False}
job = {"running": False, "title": "", "log": "", "ok": None}
lock = threading.RLock()
settings = {
    "check_hours": CHECK_HOURS,
    "enabled": False,
    "days": [0, 1, 2, 3, 4, 5, 6],  # Monday is 0
    "time": "04:00",
    "prune": False,
    "manual": [],  # container names the schedule leaves alone
}
# `handled` is the moment up to which scheduled slots are dealt with.
history = {"handled": 0, "last_run": 0, "last_result": ""}


def clean_settings(new):
    """Merge a partial change into the current settings. Raises ValueError on anything odd."""
    s = {k: new.get(k, v) for k, v in settings.items()}
    hours = s["check_hours"]
    if type(hours) not in (int, float) or not math.isfinite(hours) or not 0 < hours <= 168:
        raise ValueError("check_hours must be more than 0 and at most 168")
    if type(s["enabled"]) is not bool or type(s["prune"]) is not bool:
        raise ValueError("enabled and prune must be true or false")
    days = s["days"]
    if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
        raise ValueError("pick at least one day")
    try:
        s["time"] = datetime.strptime(s["time"], "%H:%M").strftime("%H:%M")
    except (TypeError, ValueError):
        raise ValueError("time must be HH:MM") from None
    if not isinstance(s["manual"], list) or any(not isinstance(n, str) for n in s["manual"]):
        raise ValueError("manual must be a list of names")
    s["days"], s["manual"] = sorted(set(days)), sorted(set(s["manual"]))
    return s


def store(new_settings, new_history):
    """Write to disk first, so memory never claims something a restart would lose."""
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({**new_settings, **new_history}))
    tmp.replace(SETTINGS_FILE)
    settings.update(new_settings)
    history.update(new_history)


def change_settings(new):
    with lock:
        s = clean_settings(new)
        # A new schedule starts from now: a slot that already passed must not fire at once.
        moved = any(s[k] != settings[k] for k in ("enabled", "days", "time"))
        store(s, {**history, "handled": time.time()} if moved else history)


def record(**changes):
    with lock:
        new_history = {**history, **changes}
        try:
            store(settings, new_history)
        except OSError as e:
            print("could not save history:", e, flush=True)
            history.update(new_history)


def load_settings():
    if not SETTINGS_FILE.exists():
        return
    try:
        saved = json.loads(SETTINGS_FILE.read_text())
        if not isinstance(saved, dict):
            raise ValueError("settings file must be a JSON object")
        settings.update(clean_settings(saved))
        for k in ("handled", "last_run"):
            v = saved.get(k)
            if type(v) in (int, float) and math.isfinite(v):
                history[k] = v
        if isinstance(saved.get("last_result"), str):
            history["last_result"] = saved["last_result"]
    except (OSError, ValueError, TypeError) as e:
        print("ignoring corrupt settings:", e, flush=True)


def slot(now, step):
    """The scheduled time nearest to `now`: step 1 looks ahead, step -1 looks back."""
    at = clock.fromisoformat(settings["time"])
    now_ts = now.timestamp()
    for i in range(8):
        t = datetime.combine(now.date() + timedelta(days=i * step), at)
        ts = t.timestamp()
        if t.weekday() in settings["days"] and (ts > now_ts) == (step > 0):
            return ts


class UnixConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=60)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(60)
        self.sock.connect(SOCKET)


def api(path, method="GET"):
    conn = UnixConnection()
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status >= 400:
            raise RuntimeError(f"{resp.status}: {body[:200].decode(errors='replace').strip()}")
        return json.loads(body) if body else None
    finally:
        conn.close()


def registry_digest(ref):
    """Registries turn requests away at random when busy (429), so ask a few times."""
    for wait in (1, 2, 4, 8, 0):
        try:
            return api(f"/distribution/{quote(ref, safe='')}/json")["Descriptor"]["digest"]
        except RuntimeError as e:
            if not wait or not str(e).startswith("429"):
                raise
            time.sleep(wait)


def check_container(c):
    labels = c["Labels"]
    name = c["Names"][0].lstrip("/")
    ref = c["Image"]
    row = {
        "name": name,
        "image": ref,
        "state": c["State"],
        "project": labels.get("com.docker.compose.project", ""),
        "service": labels.get("com.docker.compose.service", ""),
        "workdir": labels.get("com.docker.compose.project.working_dir", ""),
        "files": labels.get("com.docker.compose.project.config_files", ""),
        "env_files": labels.get("com.docker.compose.project.environment_file", ""),
        "image_id": c["ImageID"],
        "self": c["Id"].startswith(SELF_ID),
        "status": "",
        "detail": "",
    }
    if name in IGNORE:
        row["status"] = "ignored"
        return row
    if ref.startswith("sha256:"):
        # Docker lists the bare ID once the tag has moved to a newer image: ask what the container was made from.
        try:
            ref = row["image"] = api(f"/containers/{c['Id']}/json")["Config"]["Image"]
        except API_ERRORS:
            pass
    if ref.startswith("sha256:"):
        row["status"], row["detail"] = "local", "untagged image"
        return row
    try:
        local = api(f"/images/{quote(ref, safe='')}/json")
    except API_ERRORS:
        row["status"], row["detail"] = "local", "couldn't read the local image"
        return row
    try:
        remote = registry_digest(ref)
    except (*API_ERRORS, KeyError, TypeError):
        row["status"], row["detail"] = "local", "built locally or registry unreachable"
        return row
    repo_digests = [d.split("@", 1)[1] for d in local.get("RepoDigests") or []]
    if remote not in repo_digests:
        row["status"], row["detail"] = "update", remote[:19]
    elif c["ImageID"] != local["Id"]:
        row["status"], row["detail"] = "update", "newer image pulled, container not recreated"
    else:
        row["status"] = "current"
    if row["status"] == "update" and not row["project"]:
        row["detail"] += " (not a compose container: update by hand)"
    return row


def run_check():
    with lock:
        if state["checking"]:
            return
        state["checking"] = True
    try:
        containers = api("/containers/json?all=1")
        with ThreadPoolExecutor(6) as pool:
            rows = list(pool.map(check_container, containers))
        rows.sort(key=lambda r: (r["status"] != "update", r["project"], r["name"]))
        state["containers"], state["checked_at"] = rows, time.time()
    finally:
        state["checking"] = False


def log(text):
    job["log"] += text


def sh(cmd, cwd):
    log(f"\n$ {' '.join(cmd)}\n")
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    for line in proc.stdout:
        log(line)
    return proc.wait() == 0


def compose(r):
    cmd = ["docker", "compose", "-p", r["project"], "--project-directory", r["workdir"]]
    for f in filter(None, r["files"].split(",")):
        cmd += ["-f", f]
    for f in filter(None, r["env_files"].split(",")):
        cmd += ["--env-file", f]
    return cmd


def run_update(names):
    rows = {r["name"]: r for r in state["containers"]}
    stacks = {}
    for n in names:
        r = rows.get(n)
        if not r or r["status"] != "update" or not r["project"]:
            log(f"skip {n}: not an updatable compose container\n")
            continue
        stacks.setdefault((r["project"], r["workdir"], r["files"], r["env_files"]), []).append(r)
    ok = True
    for (project, workdir, *_), members in stacks.items():
        services = [r["service"] for r in members]
        log(f"\n== {project}: {', '.join(services)}\n")
        if not Path(workdir).is_dir():
            log(f"!! {workdir} is not mounted into this container\n")
            ok = False
            continue
        base = compose(members[0])
        # Wait for health, except when starting stopped containers: one-shot jobs exit by design.
        wait = ["--wait", "--wait-timeout", WAIT_SECONDS] if all(r["state"] == "running" for r in members) else []
        ok &= (sh(base + ["pull", "-q", "--ignore-buildable", *services], workdir)
               and sh(base + ["up", "-d", "--no-deps", *wait, *services], workdir))
    log("\n== double-checking my own work, as one does\n")
    run_check()
    return ok


def split_self(names):
    """Separate SAASS's own container: it has to go last, because replacing it ends this process."""
    me = next((r for r in state["containers"] if r.get("self") and r["name"] in names
               and r["status"] == "update" and r["project"]), None)
    return [n for n in names if not me or n != me["name"]], me


def upgrade_self(r):
    """A container cannot recreate itself, so a helper running the current image does it."""
    log("\n== replacing myself. hold my clipboard\n")
    if not sh(["docker", "pull", "-q", r["image"]], "/"):
        return False
    paths = [f for f in f"{r['files']},{r['env_files']}".split(",") if f]
    mounts = []
    for d in sorted({r["workdir"], *(str(Path(f).parent) for f in paths)}):
        mounts += ["--mount", f"type=bind,src={d},dst={d},readonly"]
    UPGRADE_FILE.parent.mkdir(parents=True, exist_ok=True)
    UPGRADE_FILE.write_text("{}")
    if not sh(["docker", "run", "-d", "--rm", "--name", "saass-upgrade", "--network", "none", "--no-healthcheck",
               "--security-opt", "label=disable", "--volumes-from", SELF_ID, *mounts,
               "-e", f"DATA_DIR={UPGRADE_FILE.parent}", r["image_id"],
               "python", "-u", "app.py", "upgrade", json.dumps(r)], "/"):
        UPGRADE_FILE.unlink()
        return False
    return finish_upgrade()


def upgrade_helper(r):
    """Runs in the helper container: swap SAASS, and put the old image back if the new one is not healthy."""
    ok = False
    try:
        up = [*compose(r), "up", "-d", "--no-deps", "--pull", "never", "--wait", "--wait-timeout", WAIT_SECONDS, r["service"]]
        ok = sh(up, r["workdir"])
        if not ok:
            log("\n!! the new me is no good. putting the old me back\n")
            sh(["docker", "tag", r["image_id"], r["image"]], "/")
            sh(up, r["workdir"])
    except Exception as e:
        log(f"\n!! {e}\n")
    finally:
        tmp = UPGRADE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ok": ok, "log": job["log"]}))
        tmp.replace(UPGRADE_FILE)


def finish_upgrade():
    """Wait for the helper's verdict. Normally the replacement container gets to read it."""
    deadline = time.monotonic() + 600
    result = {}
    while "ok" not in result and time.monotonic() < deadline:
        time.sleep(1)
        result = json.loads(UPGRADE_FILE.read_text())
    UPGRADE_FILE.unlink()
    ok = result.get("ok", False)
    log(result.get("log", "\n!! the helper never reported back\n"))
    if ok:
        log(f"\n== hi, I'm v{VERSION}. the last guy left me his clipboard and a list of your mistakes\n")
    notify(f"upgraded myself, now v{VERSION}" if ok else f"FAILED to upgrade myself, still v{VERSION}")
    return ok


def run_manual(names):
    names, me = split_self(names)
    ok = run_update(names) if names or not me else True
    return (upgrade_self(me) and ok) if me else ok


def run_prune():
    return sh(["docker", "image", "prune", "-f"], "/")


def notify(text):
    if not NTFY_URL.startswith(("http://", "https://")):
        return
    try:
        req = urllib.request.Request(NTFY_URL, data=text.encode(), headers={"Title": "SAASS"})  # noqa: S310
        urllib.request.urlopen(req, timeout=15).close()  # noqa: S310
    except Exception as e:
        log(f"\n!! ntfy: {e}\n")


def run_scheduled(names):
    names, me = split_self(names)
    ok = False
    try:
        ok = run_update(names) if names else True
        if settings["prune"]:
            ok &= run_prune()
    finally:
        result = f"{'updated' if ok else 'FAILED, read the log'}: {', '.join(names)}" if names else "only myself to upgrade"
        notify(result)
        record(last_result=result)
    return (upgrade_self(me) and ok) if me else ok


def start_job(title, fn, *args):
    with lock:
        if job["running"]:
            return False
        job.update(running=True, title=title, log="", ok=None)

    def work():
        try:
            job["ok"] = fn(*args)
        except Exception as e:
            log(f"\n!! {e}\n")
            job["ok"] = False
        finally:
            job["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def tick():
    now = time.time()
    due = settings["enabled"] and history["handled"] < slot(datetime.fromtimestamp(now), -1)
    if not due and now - (state["checked_at"] or 0) < settings["check_hours"] * 3600:
        return
    if due and job["running"]:
        return
    run_check()
    rows = state["containers"]
    # Offline (just booted or woken up) every image looks local: leave the slot open and retry.
    if not due or (state["checked_at"] or 0) < now or not any(r["status"] in ("current", "update") for r in rows):
        return
    with lock:
        if not (settings["enabled"] and history["handled"] < slot(datetime.fromtimestamp(now), -1)):
            return
        # Stopped containers stay stopped: `up` would start them.
        names = [r["name"] for r in rows if r["status"] == "update" and r["project"]
                 and r["state"] == "running" and r["name"] not in settings["manual"]]
        if not names:
            record(handled=now, last_run=now, last_result="nothing to update")
        elif start_job(f"Scheduled: dragging {len(names)} container(s) into the present", run_scheduled, names):
            record(handled=now, last_run=now, last_result="")


def scheduler():
    while True:
        try:
            tick()
        except Exception as e:
            print("scheduled work failed:", e, flush=True)
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        # Blocks DNS rebinding: only the configured host names may reach the API.
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, {"error": "host not allowed"})
        if self.path == "/":
            return self.send(200, INDEX, "text/html; charset=utf-8")
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        name = self.path.removeprefix("/fonts/")
        if name in FONTS:
            return self.send(200, FONTS[name], "font/ttf")
        if self.path == "/api/state":
            return self.send(200, {
                **state, "job": job, "ignore": sorted(IGNORE), "version": VERSION, "settings": settings, **history,
                "next_run": slot(datetime.now(), 1) if settings["enabled"] else None})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # Custom header + same-origin check blocks cross-site form posts (CSRF).
        origin = self.headers.get("Origin", "")
        if (not self.host_ok() or self.headers.get("X-Requested-With") != "saass"
                or (origin and (not origin.startswith(("http://", "https://"))
                                or origin.split("://", 1)[-1] not in ALLOWED_HOSTS))):
            return self.send(403, {"error": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= 65536:
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send(400, {"error": "bad request"})
        if self.path == "/api/check":
            threading.Thread(target=run_check, daemon=True).start()
            return self.send(202, {"started": True})
        if self.path == "/api/settings":
            try:
                change_settings(body)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except OSError as e:
                return self.send(507, {"error": f"could not save: {e}"})
            return self.send(200, settings)
        if self.path == "/api/update":
            names = body.get("names")
            if not isinstance(names, list):
                return self.send(400, {"error": "names must be a list"})
            names = [n for n in names if isinstance(n, str)]
            started = start_job(f"Dragging {len(names)} container(s) into the present", run_manual, names)
        elif self.path == "/api/prune":
            started = start_job("Hauling old images to the curb", run_prune)
        else:
            return self.send(404, {"error": "not found"})
        self.send(202 if started else 409, {"started": started})


if __name__ == "__main__":
    if sys.argv[1:2] == ["upgrade"]:
        sys.exit(upgrade_helper(json.loads(sys.argv[2])))
    load_settings()
    if UPGRADE_FILE.exists():
        start_job("Replacing myself with a newer me", finish_upgrade)
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"saass {VERSION} on :{PORT}, ignoring {sorted(IGNORE)}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
