"""Tests for the checker and the HTTP guards. No Docker needed: the Engine API is faked."""
import http.client
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402

app.SETTINGS_FILE = Path(tempfile.mkdtemp()) / "settings.json"
app.UPGRADE_FILE = app.SETTINGS_FILE.with_name("upgrade.json")

HOST = f"localhost:{app.PORT}"


def container(name="web", image="nginx:latest", image_id="sha256:aaa", project="stack", state="running"):
    labels = {}
    if project:
        labels = {
            "com.docker.compose.project": project,
            "com.docker.compose.service": name,
            "com.docker.compose.project.working_dir": "/srv/stack",
            "com.docker.compose.project.config_files": "/srv/stack/compose.yml",
        }
    return {"Id": "f" * 64, "Names": [f"/{name}"], "Image": image, "ImageID": image_id, "State": state, "Labels": labels}


def fake_api(local_id="sha256:aaa", local_digest="sha256:111", remote_digest="sha256:111", registry=True):
    def api(path, method="GET"):
        if path.startswith("/images/"):
            return {"Id": local_id, "RepoDigests": [f"nginx@{local_digest}"]}
        if path.startswith("/distribution/"):
            if not registry:
                raise RuntimeError("401: unauthorized")
            return {"Descriptor": {"digest": remote_digest}}
        raise AssertionError(path)
    return api


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.real_api = app.api

    def tearDown(self):
        app.api = self.real_api

    def status(self, c, **kw):
        app.api = fake_api(**kw)
        return app.check_container(c)

    def test_current(self):
        self.assertEqual(self.status(container())["status"], "current")

    def test_one_odd_answer_does_not_stop_the_check(self):
        real = fake_api()

        def answers(**odd):
            app.api = lambda path, method="GET": odd.get(path.split("/")[1], real(path))
            return app.check_container(container())["status"]

        self.assertEqual(answers(images={"Id": "sha256:aaa", "RepoDigests": None}), "update")
        self.assertEqual(answers(distribution={}), "local")

    def test_unreadable_local_image_is_not_an_update(self):
        def api(path, method="GET"):
            if path.startswith("/images/"):
                raise TimeoutError
            return fake_api()(path)

        app.api = api
        self.assertEqual(app.check_container(container())["status"], "local")

    def test_registry_has_newer(self):
        row = self.status(container(), remote_digest="sha256:222")
        self.assertEqual(row["status"], "update")

    def test_pulled_but_not_recreated(self):
        row = self.status(container(image_id="sha256:old"))
        self.assertEqual(row["status"], "update")
        self.assertIn("not recreated", row["detail"])

    def test_tag_moved_to_a_newer_pull(self):
        def answers(made_from):
            def api(path, method="GET"):
                if path.startswith("/containers/"):
                    return {"Config": {"Image": made_from}}
                return fake_api(local_id="sha256:new")(path)
            app.api = api
            return app.check_container(container(image="sha256:aaa"))

        row = answers("nginx:latest")
        self.assertEqual((row["status"], row["image"]), ("update", "nginx:latest"))
        self.assertEqual(answers("sha256:aaa")["status"], "local")

    def test_busy_registry_is_asked_again(self):
        replies = [RuntimeError("429: toomanyrequests"), {"Descriptor": {"digest": "sha256:1"}}]
        with mock.patch.object(app.time, "sleep") as sleep:
            with mock.patch.object(app, "api", side_effect=replies):
                self.assertEqual(app.registry_digest("x"), "sha256:1")
            for error, tries in (("429: busy", 5), ("401: no", 1)):
                with mock.patch.object(app, "api", side_effect=RuntimeError(error)) as api:
                    self.assertRaises(RuntimeError, app.registry_digest, "x")
                self.assertEqual(api.call_count, tries)
        self.assertEqual(sleep.call_count, 5)

    def test_local_image(self):
        self.assertEqual(self.status(container(), registry=False)["status"], "local")

    def test_slow_registry_does_not_stop_the_check(self):
        answer = fake_api()

        def api(path, method="GET"):
            if path.startswith("/containers/"):
                return [container("slow", image="slow/app"), container("web")]
            if path == "/distribution/slow%2Fapp/json":
                raise TimeoutError("timed out")
            return answer(path)
        app.api = api
        real_state = dict(app.state)
        try:
            app.run_check()
            self.assertEqual({r["name"]: r["status"] for r in app.state["containers"]},
                             {"slow": "local", "web": "current"})
        finally:
            app.state.update(real_state)

    def test_update_keeps_the_stacks_env_file(self):
        c = container()
        c["Labels"]["com.docker.compose.project.working_dir"] = "/"
        c["Labels"]["com.docker.compose.project.environment_file"] = "/srv/prod.env"
        real = app.sh, app.run_check, app.state["containers"]
        ran = []
        app.state["containers"] = [self.status(c, remote_digest="sha256:222")]
        app.sh, app.run_check = lambda cmd, cwd: ran.append(cmd) or True, lambda: None
        try:
            self.assertTrue(app.run_update(["web"]))
        finally:
            app.sh, app.run_check, app.state["containers"] = real
        self.assertEqual(len(ran), 2)
        for cmd in ran:
            self.assertEqual(cmd[cmd.index("--env-file") + 1], "/srv/prod.env")

    def test_ignored(self):
        app.IGNORE.add("vm")
        try:
            self.assertEqual(self.status(container(name="vm"))["status"], "ignored")
        finally:
            app.IGNORE.discard("vm")

    def test_not_compose_flagged(self):
        row = self.status(container(project=""), remote_digest="sha256:222")
        self.assertEqual(row["status"], "update")
        self.assertIn("by hand", row["detail"])

    def test_update_skips_unknown_names(self):
        app.state["containers"] = []
        app.job["log"] = ""
        real_check = app.run_check
        app.run_check = lambda: None
        try:
            self.assertTrue(app.run_update(["nope", "../../etc"]))
        finally:
            app.run_check = real_check
        self.assertIn("skip nope", app.job["log"])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        app.run_check = lambda: None  # no Docker here
        app.start_job = lambda *a: False

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        data = body if isinstance(body, bytes) else (body or "").encode()
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status

    def test_page_and_state(self):
        self.assertEqual(self.request("GET", "/", {"Host": HOST}), 200)
        self.assertEqual(self.request("GET", "/favicon.ico", {"Host": HOST}), 204)
        self.assertEqual(self.request("GET", "/api/state", {"Host": HOST}), 200)
        self.assertEqual(self.request("GET", "/fonts/ReenieBeanie.ttf", {"Host": HOST}), 200)

    def test_rebinding_host_refused(self):
        self.assertEqual(self.request("GET", "/api/state", {"Host": "evil.example:8099"}), 403)

    def test_post_needs_header(self):
        self.assertEqual(self.request("POST", "/api/check", {"Host": HOST}), 403)

    def test_post_cross_origin_refused(self):
        h = {"Host": HOST, "X-Requested-With": "saass", "Origin": "http://evil.example"}
        self.assertEqual(self.request("POST", "/api/check", h), 403)
        h_ftp = {"Host": HOST, "X-Requested-With": "saass", "Origin": f"ftp://{HOST}"}
        self.assertEqual(self.request("POST", "/api/settings", h_ftp, "{}"), 403)

    def test_post_same_origin_ok(self):
        h = {"Host": HOST, "X-Requested-With": "saass", "Origin": f"http://{HOST}"}
        self.assertEqual(self.request("POST", "/api/check", h), 202)

    def test_bad_content_length(self):
        h = {"Host": HOST, "X-Requested-With": "saass"}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        for value in ("-5", "abc", "99999999"):
            conn.putrequest("POST", "/api/update", skip_host=True)
            for k, v in {**h, "Content-Length": value}.items():
                conn.putheader(k, v)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400, value)
            conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def test_no_path_traversal(self):
        for p in ("/fonts/../app.py", "/fonts/%2e%2e/app.py", "/fonts/", "/index.html"):
            self.assertEqual(self.request("GET", p, {"Host": HOST}), 404, p)

    def test_fuzz(self):
        """Random paths, headers and bodies: never a 5xx, server stays up."""
        seed = int(os.environ.get("FUZZ_SEED", random.randrange(1 << 30)))
        rounds = int(os.environ.get("FUZZ_ROUNDS", "300"))
        rng = random.Random(seed)
        paths = ["/", "/api/state", "/api/check", "/api/update", "/api/prune", "/api/settings",
                 "/fonts/x.ttf", "/%00", "/api/update?x=1"]
        printable = "".join(chr(c) for c in range(32, 127))

        def junk(n):
            return "".join(rng.choice(printable) for _ in range(rng.randrange(n)))

        for i in range(rounds):
            method = rng.choice(["GET", "POST"])
            path = rng.choice(paths) if rng.random() < .7 else "/" + junk(40).replace(" ", "")
            headers = {"Host": rng.choice([HOST, junk(20), "localhost"])}
            if rng.random() < .6:
                headers["X-Requested-With"] = rng.choice(["saass", junk(10)])
            if rng.random() < .3:
                headers["Origin"] = rng.choice([f"http://{HOST}", junk(30)])
            body = rng.choice([
                b"", b"{", b"[]", b"null", b'{"names": 5}', b'{"names": [1, {}, "x"]}',
                json.dumps({rng.choice(list(app.settings)): rng.choice(
                    [None, True, -1, 5, 1e400, "", "99:99", "03:00", [], [9], [1, 1], [{}], {}, junk(9)])}).encode(),
                json.dumps({"names": [junk(20) for _ in range(rng.randrange(5))]}).encode(),
                bytes(rng.randrange(256) for _ in range(rng.randrange(200))),
            ])
            case = f"seed={seed} round={i} {method} {path!r} {headers} {body!r}"
            try:
                code = self.request(method, path, headers, body)
            except (http.client.HTTPException, OSError) as e:
                self.fail(f"{e!r}: {case}")
            self.assertLess(code, 500, case)
        self.assertEqual(self.request("GET", "/api/state", {"Host": HOST}), 200)


class ScheduleTests(unittest.TestCase):
    MONDAY_NOON = datetime(2026, 1, 5, 12, 0)

    def setUp(self):
        self.jobs = []
        self.rows = [self.row("web")]

        def check():
            app.state.update(containers=self.rows, checked_at=app.time.time())

        def start(title, fn, *args):
            self.jobs.append(args)
            return True

        for p in (
            mock.patch.dict(app.settings, enabled=True, days=[0], time="04:00", manual=[], prune=False, check_hours=6),
            mock.patch.dict(app.history, handled=0, last_run=0, last_result=""),
            mock.patch.dict(app.state, containers=[], checked_at=None),
            mock.patch.dict(app.job, running=False),
            mock.patch.object(app, "run_check", check),
            mock.patch.object(app, "start_job", start),
            mock.patch.object(app.time, "time", lambda: self.MONDAY_NOON.timestamp()),
        ):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def row(name, status="update", state="running", project="stack"):
        return {"name": name, "status": status, "state": state, "project": project}

    def test_slots(self):
        self.assertEqual(app.slot(self.MONDAY_NOON, -1), datetime(2026, 1, 5, 4).timestamp())
        self.assertEqual(app.slot(self.MONDAY_NOON, 1), datetime(2026, 1, 12, 4).timestamp())

    def test_due_runs_once(self):
        app.tick()
        app.tick()
        self.assertEqual(self.jobs, [(["web"],)])

    def test_disabled_only_checks(self):
        app.settings["enabled"] = False
        app.tick()
        self.assertEqual(self.jobs, [])
        self.assertIsNotNone(app.state["checked_at"])

    def test_skips_manual_stopped_and_non_compose(self):
        app.settings["manual"] = ["db"]
        self.rows += [self.row("db"), self.row("off", state="exited"), self.row("loose", project=""),
                      self.row("ok", status="current")]
        app.tick()
        self.assertEqual(self.jobs, [(["web"],)])

    def test_offline_keeps_slot_open(self):
        self.rows = [self.row("web", status="local")]
        app.tick()
        self.assertEqual((self.jobs, app.history["handled"]), ([], 0))

    def test_busy_waits(self):
        app.job["running"] = True
        app.tick()
        self.assertEqual((self.jobs, app.history["handled"]), ([], 0))

    def test_new_schedule_does_not_fire_for_past_slot(self):
        app.change_settings({"time": "05:00"})
        app.tick()
        self.assertEqual((self.jobs, app.history["last_run"]), ([], 0))

    def test_settings_survive_restart(self):
        app.change_settings({"days": [6, 2], "manual": ["db"]})
        app.settings.update(days=[0], manual=[])
        app.load_settings()
        self.assertEqual((app.settings["days"], app.settings["manual"]), ([2, 6], ["db"]))

    def test_bad_settings_refused(self):
        for bad in ({"days": []}, {"days": [7]}, {"days": [True]}, {"time": "25:00"}, {"time": None}, {"enabled": 1},
                    {"check_hours": 0}, {"check_hours": float("nan")}, {"check_hours": "6"}, {"manual": [1]}):
            with self.assertRaises(ValueError, msg=bad):
                app.change_settings(bad)

    def test_failure_is_recorded_and_reported(self):
        with mock.patch.object(app, "run_update", side_effect=RuntimeError), mock.patch.object(app, "notify") as notify:
            with self.assertRaises(RuntimeError):
                app.run_scheduled(["web"])
        self.assertIn("FAILED", app.history["last_result"])
        notify.assert_called_once()

    def test_midnight_and_busy_then_runs(self):
        app.settings.update(days=[0], time="00:00")
        sun_late = datetime(2026, 1, 4, 23, 59)
        self.assertEqual(app.slot(sun_late, 1), datetime(2026, 1, 5, 0, 0).timestamp())
        self.assertEqual(app.slot(sun_late, -1), datetime(2025, 12, 29, 0, 0).timestamp())

        app.job["running"] = True
        app.tick()
        self.assertEqual(self.jobs, [])
        app.job["running"] = False
        app.tick()
        self.assertEqual(self.jobs, [(["web"],)])

    def test_dst_spring_forward_fires_once(self):
        old_tz = os.environ.get("TZ")
        self.addCleanup(lambda: (os.environ.__setitem__("TZ", old_tz) if old_tz is not None
                                 else os.environ.pop("TZ", None), time.tzset()))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        app.settings.update(days=[0, 1, 2, 3, 4, 5, 6], time="02:30")
        app.history["handled"] = datetime(2026, 3, 7, 2, 35).timestamp()
        for dt in (datetime(2026, 3, 8, 1, 50), datetime(2026, 3, 8, 3, 15), datetime(2026, 3, 8, 3, 35)):
            with mock.patch.object(app.time, "time", return_value=dt.timestamp()):
                app.tick()
        self.assertEqual(len(self.jobs), 1)

    def test_dst_fall_back_fold1_slot(self):
        old_tz = os.environ.get("TZ")
        self.addCleanup(lambda: (os.environ.__setitem__("TZ", old_tz) if old_tz is not None
                                 else os.environ.pop("TZ", None), time.tzset()))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        app.settings.update(days=[6], time="01:30")
        now_dt = datetime(2026, 11, 1, 1, 15, fold=1)
        edt_slot = datetime(2026, 11, 1, 1, 30, fold=0).timestamp()
        self.assertEqual(app.slot(now_dt, -1), edt_slot)
        self.assertEqual(app.slot(now_dt, 1), datetime(2026, 11, 8, 1, 30).timestamp())

    def test_corrupt_settings_and_history_ignored(self):
        for raw in ("", "{broken", "[]", json.dumps({"time": "99:99"}),
                    json.dumps({"enabled": True, "days": [0], "time": "04:00", "handled": "bad"})):
            app.SETTINGS_FILE.write_text(raw)
            app.settings.update(enabled=False, days=[0, 1, 2, 3, 4, 5, 6], time="04:00")
            app.history.update(handled=0, last_run=0, last_result="")
            app.load_settings()
            self.assertIsInstance(app.history["handled"], (int, float))
            _ = app.history["handled"] < 1.0

    def test_tick_respects_disable_during_check(self):
        now = self.MONDAY_NOON.timestamp()

        def disable_mid_check():
            with mock.patch.object(app.time, "time", return_value=now + 5):
                app.change_settings({"enabled": False})
            app.state.update(containers=self.rows, checked_at=now + 6)

        with mock.patch.object(app, "run_check", disable_mid_check):
            app.tick()
        self.assertEqual(self.jobs, [])
        self.assertGreater(app.history["handled"], now)

    def test_read_only_data_does_not_loop_tick(self):
        with mock.patch.object(app, "store", side_effect=PermissionError("ro")):
            app.tick()
            app.tick()
        self.assertEqual(len(self.jobs), 1)
        self.assertGreater(app.history["handled"], 0)
        with mock.patch.object(app, "store", side_effect=PermissionError("ro")):
            with self.assertRaises(PermissionError):
                app.change_settings({"enabled": False})

    def test_prune_and_unreachable_ntfy_mocked(self):
        app.settings["prune"] = True
        with mock.patch.object(app, "run_update", return_value=True), \
             mock.patch.object(app, "run_prune", return_value=True) as prune, \
             mock.patch.object(app, "NTFY_URL", "http://127.0.0.1:1/unreachable"), \
             mock.patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            app.job["log"] = ""
            ok = app.run_scheduled(["web"])
        self.assertTrue(ok)
        prune.assert_called_once()
        self.assertIn("ntfy:", app.job["log"])
        self.assertEqual(app.history["last_result"], "updated: web")


class SelfUpgradeTests(unittest.TestCase):
    ME = {"name": "saass", "image": "x/saass:latest", "image_id": "sha256:old", "project": "saass", "service": "saass",
          "workdir": "/srv/saass", "files": "/srv/saass/a.yml,/etc/b.yml", "env_files": "", "status": "update",
          "state": "running", "self": True}

    def setUp(self):
        self.ran = []
        self.fail = lambda cmd: False
        for p in (
            mock.patch.object(app, "sh", lambda cmd, cwd: self.ran.append(cmd) or not self.fail(cmd)),
            mock.patch.object(app.time, "sleep", lambda s: None),
            mock.patch.object(app, "notify"),
            mock.patch.dict(app.job, log=""),
            mock.patch.dict(app.state, containers=[self.ME, {**self.ME, "name": "web", "self": False}]),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(app.UPGRADE_FILE.unlink, missing_ok=True)

    def result(self):
        return json.loads(app.UPGRADE_FILE.read_text())

    def test_self_is_checked_and_marked(self):
        with mock.patch.object(app, "SELF_ID", "f" * 12), mock.patch.object(app, "api", fake_api(remote_digest="sha256:2")):
            row = app.check_container(container("saass"))
        self.assertEqual((row["self"], row["status"]), (True, "update"))

    def test_self_goes_last(self):
        order = []
        with (mock.patch.object(app, "run_update", lambda n: order.append(n) or True),
              mock.patch.object(app, "upgrade_self", lambda r: order.append(r["name"]) or True),
              mock.patch.object(app, "record", lambda **k: order.append("recorded"))):
            self.assertTrue(app.run_manual(["saass", "web"]))
            self.assertTrue(app.run_scheduled(["saass", "web"]))
        self.assertEqual(order, [["web"], "saass", ["web"], "recorded", "saass"])

    def test_helper_runs_old_image_and_sees_every_compose_dir(self):
        with mock.patch.object(app, "finish_upgrade", lambda: True):
            self.assertTrue(app.upgrade_self(self.ME))
        cmd = self.ran[-1]
        self.assertEqual(cmd[cmd.index("python") - 1], "sha256:old")
        self.assertEqual([a for a in cmd if a.startswith("type=bind")],
                         [f"type=bind,src={d},dst={d},readonly" for d in ("/etc", "/srv/saass")])

    def test_failed_pull_or_helper_leaves_nothing_behind(self):
        for word in ("pull", "run"):
            self.fail = lambda cmd, word=word: cmd[1] == word
            self.assertFalse(app.upgrade_self(self.ME))
            self.assertFalse(app.UPGRADE_FILE.exists())

    def test_healthy_upgrade(self):
        app.upgrade_helper(self.ME)
        self.assertTrue(self.result()["ok"])
        self.assertEqual(len(self.ran), 1)
        self.assertTrue(app.finish_upgrade())
        self.assertFalse(app.UPGRADE_FILE.exists())

    def test_unhealthy_upgrade_rolls_back(self):
        self.fail = lambda cmd: "up" in cmd
        app.upgrade_helper(self.ME)
        self.assertFalse(self.result()["ok"])
        self.assertEqual(self.ran[1], ["docker", "tag", "sha256:old", "x/saass:latest"])
        self.assertEqual(self.ran[2], self.ran[0])
        self.assertFalse(app.finish_upgrade())

    def test_silent_helper_times_out(self):
        app.UPGRADE_FILE.write_text("{}")
        with mock.patch.object(app.time, "monotonic", side_effect=[0, 1, 601]):
            self.assertFalse(app.finish_upgrade())
        self.assertFalse(app.UPGRADE_FILE.exists())


if __name__ == "__main__":
    unittest.main()
