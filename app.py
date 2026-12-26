"""SAASS (SAASS As A Stupid Service): check Docker containers for newer images and update them.

Talks to the Docker Engine API over the mounted socket for checks, and runs
`docker compose` in each container's own project directory for updates, so
the compose files stay the source of truth.
"""
import http.client
import json
import os
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

VERSION = "1.0.0"
SOCKET = "/var/run/docker.sock"
PORT = int(os.environ.get("PORT", "8099"))
CHECK_HOURS = float(os.environ.get("CHECK_HOURS", "6"))
IGNORE = {n.strip() for n in os.environ.get("IGNORE", "").split(",") if n.strip()}
ALLOWED_HOSTS = {h.strip() for h in os.environ.get(
    "ALLOWED_HOSTS", f"localhost:{PORT},127.0.0.1:{PORT}").split(",")}
HERE = Path(__file__).parent
INDEX = (HERE / "index.html").read_bytes()
FONTS = {f.name: f.read_bytes() for f in (HERE / "fonts").glob("*.ttf")}
SELF_ID = socket.gethostname()
API_ERRORS = (RuntimeError, OSError, http.client.HTTPException)

CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"

state = {"containers": [], "checked_at": None, "checking": False}
job = {"running": False, "title": "", "log": "", "ok": None}
lock = threading.Lock()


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
        "status": "",
        "detail": "",
    }
    if name in IGNORE or c["Id"].startswith(SELF_ID):
        row["status"] = "ignored"
        return row
    if ref.startswith("sha256:"):
        row["status"], row["detail"] = "local", "untagged image"
        return row
    try:
        local = api(f"/images/{quote(ref, safe='')}/json")
    except API_ERRORS:
        row["status"], row["detail"] = "local", "couldn't read the local image"
        return row
    try:
        remote = api(f"/distribution/{quote(ref, safe='')}/json")["Descriptor"]["digest"]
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


def run_update(names):
    rows = {r["name"]: r for r in state["containers"]}
    stacks = {}
    for n in names:
        r = rows.get(n)
        if not r or r["status"] != "update" or not r["project"]:
            log(f"skip {n}: not an updatable compose container\n")
            continue
        stacks.setdefault((r["project"], r["workdir"], r["files"], r["env_files"]), []).append(r["service"])
    ok = True
    for (project, workdir, files, env_files), services in stacks.items():
        log(f"\n== {project}: {', '.join(services)}\n")
        if not Path(workdir).is_dir():
            log(f"!! {workdir} is not mounted into this container\n")
            ok = False
            continue
        base = ["docker", "compose", "-p", project, "--project-directory", workdir]
        for f in filter(None, files.split(",")):
            base += ["-f", f]
        for f in filter(None, env_files.split(",")):
            base += ["--env-file", f]
        ok &= (sh(base + ["pull", "-q", "--ignore-buildable", *services], workdir)
               and sh(base + ["up", "-d", "--no-deps", *services], workdir))
    log("\n== double-checking my own work, as one does\n")
    run_check()
    return ok


def run_prune():
    return sh(["docker", "image", "prune", "-f"], "/")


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


def scheduler():
    while True:
        try:
            run_check()
        except Exception as e:
            print("check failed:", e, flush=True)
        time.sleep(CHECK_HOURS * 3600)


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
        name = self.path.removeprefix("/fonts/")
        if name in FONTS:
            return self.send(200, FONTS[name], "font/ttf")
        if self.path == "/api/state":
            return self.send(200, {**state, "job": job, "ignore": sorted(IGNORE), "version": VERSION})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # Custom header + same-origin check blocks cross-site form posts (CSRF).
        origin = self.headers.get("Origin", "")
        if (not self.host_ok() or self.headers.get("X-Requested-With") != "saass"
                or (origin and origin.split("://", 1)[-1] not in ALLOWED_HOSTS)):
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
        if self.path == "/api/update":
            names = body.get("names")
            if not isinstance(names, list):
                return self.send(400, {"error": "names must be a list"})
            names = [n for n in names if isinstance(n, str)]
            started = start_job(f"Dragging {len(names)} container(s) into the present", run_update, names)
        elif self.path == "/api/prune":
            started = start_job("Hauling old images to the curb", run_prune)
        else:
            return self.send(404, {"error": "not found"})
        self.send(202 if started else 409, {"started": started})


if __name__ == "__main__":
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"saass {VERSION} on :{PORT}, ignoring {sorted(IGNORE)}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
