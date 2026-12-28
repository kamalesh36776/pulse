"""Web panel tests — skipped automatically when fastapi is not installed."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from fastapi.testclient import TestClient
    HAVE_FASTAPI = True
except ImportError:
    HAVE_FASTAPI = False


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestWebPanel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["BOT_BASE_DIR"] = str(root / "data")
        os.environ["LIBRARY_ROOT"] = str(root / "library")
        from pulse.config import Settings
        from pulse.web import create_app

        settings = Settings(data_dir=root / "data", library_root=root / "library")
        # TestClient has no real source IP; guard logic is unit-tested in test_core
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        self.client = TestClient(create_app(settings), headers={"X-Pulse-CSRF": "1"})

    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()

    def test_healthz_and_auth_gate(self):
        self.assertEqual(self.client.get("/healthz").json(), {"ok": True})
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        self.assertEqual(self.client.post("/api/bot/start").status_code, 401)
        me = self.client.get("/api/me").json()
        self.assertFalse(me["has_admin"])

    def test_setup_login_state_logout(self):
        resp = self.client.post(
            "/api/setup-admin", data={"user": "kamal", "password": "secret1"})
        self.assertEqual(resp.status_code, 200)
        # Second setup is refused
        resp = self.client.post(
            "/api/setup-admin", data={"user": "x", "password": "secret1"})
        self.assertEqual(resp.status_code, 400)
        state = self.client.get("/api/state")
        self.assertEqual(state.status_code, 200)
        self.assertIn("jobs", state.json())
        self.client.post("/api/logout")
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        resp = self.client.post(
            "/api/login", data={"user": "kamal", "password": "wrong"})
        self.assertEqual(resp.status_code, 401)
        resp = self.client.post(
            "/api/login", data={"user": "kamal", "password": "secret1"})
        self.assertEqual(resp.status_code, 200)

    def test_setup_requires_username(self):
        resp = self.client.post(
            "/api/setup-admin", data={"user": "  ", "password": "secret1"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "Username is required")

    def test_add_validates_folder_and_url(self):
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})
        resp = self.client.post("/api/add", data={
            "url": "https://example.com/a.mkv", "folder": "../etc"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/add", data={
            "url": "ftp://example.com/a", "folder": "movies"})
        self.assertEqual(resp.status_code, 400)

    def test_add_queues_job_in_store(self):
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})
        resp = self.client.post("/api/add", data={
            "url": "https://example.com/a.mkv", "folder": "movies"})
        self.assertEqual(resp.status_code, 200)
        job_id = resp.json()["job_id"]
        state = self.client.get("/api/state").json()
        self.assertTrue(any(job["id"] == job_id for job in state["jobs"]))
        duplicate = self.client.post("/api/add", data={
            "url": "https://example.com/a.mkv", "folder": "movies"})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("already active", duplicate.json()["error"])

    def test_cancel_pending_job_finalizes_immediately(self):
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})
        added = self.client.post("/api/add", data={
            "url": "https://example.com/cancel.mkv", "folder": "movies"})
        job_id = added.json()["job_id"]
        cancelled = self.client.post(f"/api/job/{job_id}/cancel")
        self.assertEqual(cancelled.status_code, 200)
        jobs = self.client.get("/api/state").json()["jobs"]
        job = next(item for item in jobs if item["id"] == job_id)
        self.assertEqual(job["state"], "cancelled")

    def test_cancel_missing_job_404(self):
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})
        self.assertEqual(
            self.client.post("/api/job/9999/cancel").status_code, 404)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestPanel240(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        from pulse.config import Settings
        from pulse.web import create_app
        self.settings = Settings(data_dir=root / "data",
                                 library_root=root / "library")
        self.settings.ensure_dirs()
        (self.settings.library_root / "movies" / "Film (2024).mkv").write_bytes(b"x" * 10)
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        self.client = TestClient(create_app(self.settings),
                                 raise_server_exceptions=False,
                                 headers={"X-Pulse-CSRF": "1"})
        self.client.post("/api/setup-admin", data={"user": "k", "password": "secret1"})
    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()
    def test_library_and_traversal_blocked(self):
        d = self.client.get("/api/library", params={"path": "movies"}).json()
        self.assertTrue(any(e["name"].startswith("Film") for e in d["entries"]))
        bad = self.client.get("/api/library", params={"path": "../data"})
        self.assertEqual(bad.status_code, 400)
    def test_settings_roundtrip_and_history(self):
        r = self.client.post("/api/settings", data={
            "workers": 5, "speed_limit_kbps": 0, "cleanup_complete_secs": 45,
            "cleanup_transient_secs": 5, "tg_parallel": 6})
        self.assertEqual(r.json()["settings"]["workers"], 5)
        self.assertEqual(self.client.get("/api/settings").json()["settings"]["tg_parallel"], 6)
        self.client.get("/api/state")
        self.assertIn("samples", self.client.get("/api/history").json())

    def test_settings_surfaces_aria2_error(self):
        # 2.4.1: a failed speed-limit RPC must show the real error,
        # not a misleading "applies when aria2 is up".
        from unittest import mock

        class Boom:
            def __init__(self, *a, **k):
                pass

            def set_speed_limit_kbps(self, kbps):
                raise RuntimeError("rpc exploded")

        with mock.patch("pulse.web.Aria2", Boom):
            r = self.client.post("/api/settings", data={
                "workers": 3, "speed_limit_kbps": 500,
                "cleanup_complete_secs": 30, "cleanup_transient_secs": 10,
                "tg_parallel": 4})
        self.assertEqual(r.json()["settings"]["speed_limit_kbps"], 500)
        self.assertIn("NOT applied: rpc exploded", r.json()["detail"])

    def test_saved_speed_limit_reapplied_at_startup(self):
        from unittest import mock

        from pulse.web import create_app

        applied = []

        class FakeAria:
            def __init__(self, *a, **k):
                pass

            def set_speed_limit_kbps(self, kbps):
                applied.append(kbps)

        with mock.patch("pulse.web.Aria2", FakeAria):
            self.client.post("/api/settings", data={
                "workers": 3, "speed_limit_kbps": 123,
                "cleanup_complete_secs": 30, "cleanup_transient_secs": 10,
                "tg_parallel": 4})
            applied.clear()
            with TestClient(create_app(self.settings), headers={"X-Pulse-CSRF": "1"},
                            raise_server_exceptions=False):
                pass  # entering the client runs the lifespan
        self.assertEqual(applied, [123])

    def test_panel_cancel_captures_paths_and_deletes_partials(self):
        # 2.4.2: panel cancel used to aria.remove(gid) first, after
        # which nobody could learn the file paths — partials survived.
        from types import SimpleNamespace
        from unittest import mock

        from pulse.jobs import JobStore

        dest = self.settings.library_root / "movies"
        partial = dest / "Movie.2024.mkv"
        partial.write_bytes(b"x" * 100)
        Path(str(partial) + ".aria2").write_bytes(b"ctrl")
        store = JobStore(self.settings.jobs_db)
        job_id = store.enqueue(
            {"type": "magnet", "url": "magnet:?x", "gid": "abc",
             "files": [str(partial)]}, str(dest))
        store.set_state(job_id, "running")
        store.close()
        calls = []

        class FakeAria:
            def __init__(self, *a, **k):
                pass

            def get(self, gid):
                calls.append(("get", gid))
                return SimpleNamespace(
                    files=[SimpleNamespace(path=str(partial))])

            def remove(self, gid, files=False):
                calls.append(("remove", gid, files, partial.exists()))

        with mock.patch("pulse.web.Aria2", FakeAria):
            resp = self.client.post(f"/api/job/{job_id}/cancel")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(calls[0], ("get", "abc"))  # paths before removal
        self.assertEqual(calls[1], ("remove", "abc", True, True))
        self.assertFalse(partial.exists())
        self.assertFalse(Path(str(partial) + ".aria2").exists())


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class Test250Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["BOT_BASE_DIR"] = str(root / "data")
        os.environ["LIBRARY_ROOT"] = str(root / "library")
        from pulse.config import Settings
        from pulse.web import create_app
        self.settings = Settings(data_dir=root / "data",
                                 library_root=root / "library")
        self.settings.ensure_dirs()
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        self.client = TestClient(create_app(self.settings), headers={"X-Pulse-CSRF": "1"},
                                 raise_server_exceptions=False)

    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()

    def _login(self):
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})

    def test_home_and_poster_require_auth(self):
        self.assertEqual(self.client.get("/api/home").status_code, 401)
        self.assertEqual(
            self.client.get("/api/poster/" + "a" * 32).status_code, 401)
        self.assertEqual(
            self.client.post("/api/job/1/pause").status_code, 401)

    def test_home_degrades_when_jellyfin_unconfigured(self):
        self._login()
        # Point at a dead port: configured but unreachable.
        self.settings.update_env(
            {"JELLYFIN_URL": "http://127.0.0.1:9", "JELLYFIN_KEY": "sekret"})
        d = self.client.get("/api/home").json()
        self.assertTrue(d["ok"])          # panel itself fine
        self.assertFalse(d["jellyfin_ok"])
        self.assertFalse(d["configured"] is False and d["items"])
        self.assertEqual(d["items"], [])
        self.assertNotIn("sekret", str(d))  # key never leaks

    def test_poster_proxy_validates_id_and_caches(self):
        from unittest import mock
        self._login()
        self.settings.update_env(
            {"JELLYFIN_URL": "http://jf.local:8096", "JELLYFIN_KEY": "sekret"})
        # Traversal / junk ids never reach Jellyfin.
        with mock.patch("pulse.web.jellyfin_mod.fetch_poster",
                        return_value=None) as fp:
            r = self.client.get("/api/poster/..%2F..%2Fetc")
            self.assertIn(r.status_code, (404, 422))
        with mock.patch("pulse.web.jellyfin_mod.fetch_poster",
                        return_value=(b"\xff\xd8jpeg", "image/jpeg")):
            r = self.client.get("/api/poster/" + "a" * 32)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-type"], "image/jpeg")
            self.assertIn("max-age=86400", r.headers["cache-control"])
            self.assertIn("sandbox",
                          r.headers["content-security-policy"])
            self.assertNotIn(b"sekret", r.content)

    def test_job_pause_resume_roundtrip_and_cancel_still_works(self):
        self._login()
        added = self.client.post("/api/add", data={
            "url": "https://example.com/home.mkv", "folder": "movies"})
        job_id = added.json()["job_id"]
        r = self.client.post(f"/api/job/{job_id}/pause")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["paused"])
        jobs = self.client.get("/api/state").json()["jobs"]
        self.assertTrue(next(j for j in jobs
                             if j["id"] == job_id)["paused"])
        r = self.client.post(f"/api/job/{job_id}/resume")
        self.assertFalse(r.json()["paused"])
        self.assertEqual(
            self.client.post(f"/api/job/{job_id}/explode").status_code, 400)
        self.assertEqual(
            self.client.post("/api/job/9999/pause").status_code, 404)
        # Literal cancel route still wins over {action}.
        self.assertEqual(
            self.client.post(f"/api/job/{job_id}/cancel").status_code, 200)




@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class Test260QBitSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        from pulse.config import Settings
        from pulse.web import create_app
        self.settings = Settings(data_dir=root / "data",
                                 library_root=root / "library")
        self.client = TestClient(create_app(self.settings), headers={"X-Pulse-CSRF": "1"},
                                 raise_server_exceptions=False)

    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()

    def test_qbittorrent_settings_auth_and_no_password_leak(self):
        resp = self.client.post("/api/qbittorrent", data={
            "url": "http://127.0.0.1:9", "username": "u",
            "password": "hunter2", "engine": "qbittorrent"})
        self.assertEqual(resp.status_code, 401)
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})
        resp = self.client.post("/api/qbittorrent", data={
            "url": "http://127.0.0.1:9", "username": "u",
            "password": "hunter2", "engine": "qbittorrent"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])  # unreachable, but saved
        self.assertNotIn("hunter2", resp.text)
        state = self.client.get("/api/state").json()
        self.assertEqual(state["env"]["TORRENT_ENGINE"], "qbittorrent")
        self.assertTrue(state["env"]["QBIT_PASSWORD_SET"])
        self.assertNotIn("hunter2", str(state))
        env = self.settings.env_values()
        self.assertEqual(env["QBIT_PASSWORD"], "hunter2")


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class Test273GeminiWeb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["BOT_BASE_DIR"] = str(root / "data")
        os.environ["LIBRARY_ROOT"] = str(root / "library")
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        from pulse.config import Settings
        from pulse.web import create_app
        self.settings = Settings(data_dir=root / "data",
                                 library_root=root / "library")
        self.client = TestClient(create_app(self.settings), headers={"X-Pulse-CSRF": "1"})
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})

    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()

    def test_state_never_leaks_secrets(self):
        self.settings.update_env({"TG_API_HASH": "hashsecret",
                                  "JELLYFIN_KEY": "jfsecret"})
        env = self.client.get("/api/state").json()["env"]
        self.assertNotIn("TG_API_HASH", env)
        self.assertNotIn("JELLYFIN_KEY", env)
        self.assertTrue(env["TG_API_HASH_SET"])
        self.assertTrue(env["JELLYFIN_KEY_SET"])

    def test_save_jellyfin_blank_key_keeps_saved(self):
        self.settings.update_env({"JELLYFIN_KEY": "keepme"})
        self.client.post("/api/jellyfin", data={
            "url": "http://127.0.0.1:9", "key": ""})
        self.assertEqual(
            self.settings.env_values().get("JELLYFIN_KEY"), "keepme")

    def test_add_gdrive_link_queues_as_gdrive(self):
        resp = self.client.post("/api/add", data={
            "url": "https://drive.google.com/file/d/abc/view",
            "folder": "movies"})
        self.assertEqual(resp.status_code, 200)
        jobs = self.client.get("/api/state").json()["jobs"]
        self.assertTrue(any(j["type"] == "gdrive" for j in jobs))


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class Test280Panel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["PULSE_ALLOW_PUBLIC"] = "true"
        from pulse.config import Settings
        from pulse.web import create_app
        self.settings = Settings(data_dir=root / "data",
                                 library_root=root / "library")
        self.settings.ensure_dirs()
        self.client = TestClient(create_app(self.settings),
                                 headers={"X-Pulse-CSRF": "1"})
        self.client.post("/api/setup-admin",
                         data={"user": "k", "password": "secret1"})

    def tearDown(self):
        os.environ.pop("PULSE_ALLOW_PUBLIC", None)
        self.tmp.cleanup()

    def test_csrf_header_required_for_mutations(self):
        from fastapi.testclient import TestClient as TC

        from pulse.web import create_app
        bare = TC(create_app(self.settings))
        # No header -> 403 even with the session cookie copied over.
        bare.cookies.update(self.client.cookies)
        self.assertEqual(bare.post("/api/logout").status_code, 403)
        self.assertEqual(
            bare.post("/api/logout",
                      headers={"X-Pulse-CSRF": "1"}).status_code, 200)
        # GETs are unaffected.
        self.assertEqual(bare.get("/healthz").status_code, 200)

    def test_retry_and_clear_finished_routes(self):
        added = self.client.post("/api/add", data={
            "url": "https://example.com/retry.mkv", "folder": "movies"})
        job_id = added.json()["job_id"]
        # Pending cannot retry; cancelled can.
        self.assertEqual(
            self.client.post(f"/api/job/{job_id}/retry").status_code, 400)
        self.client.post(f"/api/job/{job_id}/cancel")
        r = self.client.post(f"/api/job/{job_id}/retry")
        self.assertEqual(r.status_code, 200)
        jobs = self.client.get("/api/state").json()["jobs"]
        job = next(j for j in jobs if j["id"] == job_id)
        self.assertEqual(job["state"], "pending")
        self.assertFalse(job["paused"])
        # Clear only removes finished rows, not the pending retry.
        r = self.client.post("/api/jobs/clear")
        self.assertEqual(r.json()["removed"], 0)
        self.client.post(f"/api/job/{job_id}/cancel")
        r = self.client.post("/api/jobs/clear")
        self.assertEqual(r.json()["removed"], 1)

    def test_state_includes_qbit_list(self):
        state = self.client.get("/api/state").json()
        self.assertIn("qbit", state)
        self.assertEqual(state["qbit"], [])  # unconfigured -> empty

    def test_library_browse_hides_dot_staging(self):
        (self.settings.library_root / ".pulse-staging").mkdir(exist_ok=True)
        (self.settings.library_root / "movies").mkdir(exist_ok=True)
        names = [e["name"] for e in
                 self.client.get("/api/library").json()["entries"]]
        self.assertNotIn(".pulse-staging", names)
        self.assertIn("movies", names)
        # Direct dot-path browse is rejected, and library_info
        # folders (via /api/state) hide dot entries too.
        bad = self.client.get("/api/library",
                              params={"path": ".pulse-staging"})
        self.assertEqual(bad.status_code, 400)
        folders = self.client.get("/api/state").json()["library"]["folders"]
        self.assertNotIn(".pulse-staging", folders)


if __name__ == "__main__":
    unittest.main()
