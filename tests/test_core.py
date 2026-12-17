"""Core logic tests — stdlib only, no telethon/fastapi required.

Run: python3 -m unittest discover -s tests -v   (or pytest)
"""

import json
import sqlite3
import sys
import tempfile
import threading
import pathlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pulse.auth import WebConfig, hash_password, verify_password
from pulse.commands import classify_url, extract_url, parse_message
from pulse.config import Settings, parse_channel_ids, read_env_file, write_env_file
from pulse.format import bar, card, eta_str, human_size, md_escape
from pulse.jobs import JobStore, job_identity
from pulse.rename import rename_media_files, safe_join, smart_rename


class TestSmartRename(unittest.TestCase):
    def test_movie_with_year_and_noise(self):
        self.assertEqual(
            smart_rename("Movie.Name.2024.1080p.WEB-DL.x265.mkv"),
            "Movie Name (2024).mkv",
        )

    def test_episode_sxxexx(self):
        self.assertEqual(smart_rename("Show.S02E03.720p.mkv"), "Show - S02E03.mkv")
        self.assertEqual(smart_rename("Show 1x05 HDTV.mp4"), "Show - S01E05.mp4")

    def test_episode_only(self):
        self.assertEqual(smart_rename("Anime EP 7.mkv"), "Anime - S01E07.mkv")

    def test_path_traversal_stripped(self):
        result = smart_rename("../../etc/passwd.mkv")
        self.assertNotIn("/", result)
        self.assertNotIn("..", result)
        self.assertEqual(smart_rename("C:\\evil\\Movie.2020.mkv"), "Movie (2020).mkv")

    def test_empty_and_noise_only(self):
        self.assertTrue(smart_rename("").startswith("download_"))
        self.assertTrue(smart_rename(None).startswith("download_"))

    def test_keeps_title_casing_and_extension_lower(self):
        self.assertEqual(smart_rename("MyMovie.MKV"), "MyMovie.mkv")
        self.assertEqual(
            smart_rename("[SubsPlease] Frieren - 07 [1080p][A1B2C3D4].mkv"),
            "Frieren - S01E07.mkv")
        self.assertEqual(
            smart_rename("www.tamilmv.com - Leo.2023.1080p.HQ.WEB-DL.Tamil.mkv"),
            "Leo (2023).mkv")
        self.assertEqual(smart_rename("Show.S01E01E02.720p.mkv"),
                         "Show - S01E01-E02.mkv")
        self.assertEqual(
            smart_rename("www.1TamilMV.de - Spectre (2015) BluRay - 1080p"
                         " - x264 - Original Audios [Tamil + Telugu].mkv"),
            "Spectre (2015).mkv")
        self.assertEqual(
            smart_rename("Obsession.2025.1080p.WEBRip.x264.AAC5.1"
                         "-[YTS.GG - YTS.BZ].mp4"),
            "Obsession (2025).mp4")


class TestSafeJoinAndRenameFiles(unittest.TestCase):
    def test_safe_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(safe_join(tmp, "a/b.mkv").parent, Path(tmp).resolve())
            self.assertEqual(safe_join(tmp, "../x.mkv").name, "x.mkv")

    def test_rename_media_files_collision_and_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Show.S01E01.720p.mkv").write_bytes(b"x")
            season = root / "Show" / "Season 01"
            season.mkdir(parents=True)
            (season / "Show - S01E01.mkv").write_bytes(b"y")
            (root / "notes.txt").write_bytes(b"z")
            renamed = rename_media_files(
                [root / "Show.S01E01.720p.mkv", root / "notes.txt",
                 Path("/etc/hostname")],
                root,
            )
            self.assertEqual(renamed, ["Show - S01E01 (2).mkv"])
            self.assertTrue((season / "Show - S01E01 (2).mkv").exists())
            self.assertTrue((root / "notes.txt").exists())


class TestCommands(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_message("help").kind, "help")
        self.assertEqual(parse_message("/help").kind, "help")
        self.assertEqual(parse_message("status").kind, "status")
        self.assertEqual(parse_message("cancel 3").job_id, 3)
        self.assertEqual(parse_message("cancel").kind, "control")
        self.assertEqual(parse_message("cancel").target, "latest")
        self.assertEqual(parse_message("pause all").target, "all")
        self.assertEqual(parse_message("resume").action, "resume")
        self.assertEqual(parse_message("menu").kind, "menu")
        self.assertEqual(parse_message("hello there").kind, "ignore")

    def test_folder_alone_sets_default(self):
        parsed = parse_message("/anime")
        self.assertEqual((parsed.kind, parsed.folder), ("set_folder", "anime"))

    def test_folder_caption_on_document_downloads(self):
        parsed = parse_message("/anime", has_document=True)
        self.assertEqual((parsed.kind, parsed.folder), ("download", "anime"))

    def test_priority_and_folder_prefix(self):
        parsed = parse_message("/p /series https://example.com/ep.mkv")
        self.assertTrue(parsed.priority)
        self.assertEqual(parsed.folder, "series")
        self.assertEqual(parsed.url, "https://example.com/ep.mkv")
        parsed = parse_message("/priority magnet:?xt=urn:btih:abc")
        self.assertTrue(parsed.priority)
        self.assertEqual(parsed.url, "magnet:?xt=urn:btih:abc")

    def test_url_extraction_from_text(self):
        parsed = parse_message("/movies check this https://example.com/a.mkv please")
        self.assertEqual(parsed.url, "https://example.com/a.mkv")
        self.assertEqual(extract_url("no link"), None)

    def test_classify(self):
        self.assertEqual(classify_url("magnet:?xt=1"), "magnet")
        self.assertEqual(
            classify_url("https://drive.google.com/file/d/x"), "gdrive")
        self.assertEqual(classify_url("https://example.com/a"), "http")
        self.assertIsNone(classify_url("ftp://example.com/a"))
        self.assertIsNone(classify_url("drive.google.com/file"))


class TestAuthAndWebConfig(unittest.TestCase):
    def test_password_roundtrip(self):
        stored = hash_password("correct horse")
        self.assertIn("$", stored)
        self.assertTrue(verify_password("correct horse", stored))
        self.assertFalse(verify_password("wrong", stored))
        self.assertFalse(verify_password("x", ""))
        self.assertFalse(verify_password("x", "not-a-hash"))
        self.assertFalse(verify_password("x", "zz$yy"))

    def test_web_config_compat_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web.json"
            # Simulate an original-format web.json
            path.write_text(json.dumps({
                "secret": "ab" * 32, "user": "kamal",
                "password": hash_password("hunter2"),
                "smb": {"enabled": True, "share": "library",
                        "username": "pulse", "password": "smbpw"},
                "future_key": 123,
            }))
            cfg = WebConfig(path).load()
            self.assertEqual(cfg["user"], "kamal")
            self.assertTrue(verify_password("hunter2", cfg["password"]))
            self.assertEqual(cfg["future_key"], 123)
            WebConfig(path).save(cfg)
            self.assertEqual(oct(path.stat().st_mode)[-3:], "600")

    def test_web_config_defaults_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web.json"
            cfg = WebConfig(path).load()
            self.assertTrue(cfg["secret"])
            self.assertIsNone(cfg["user"])
            self.assertFalse(cfg["smb"]["enabled"])


class TestJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "jobs.db"
        self.store = JobStore(self.db_path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_schema_compatible_with_original(self):
        con = sqlite3.connect(str(self.db_path))
        cols = [r[1] for r in con.execute("PRAGMA table_info(jobs)")]
        con.close()
        self.assertEqual(cols, ["id", "type", "state", "dest", "meta"])

    def test_enqueue_dedupe_and_transitions(self):
        meta = {"type": "magnet", "url": "magnet:?xt=1", "chat_id": 1, "msg_id": 2}
        job_id = self.store.enqueue(meta, "/library/movies")
        self.assertIsNotNone(job_id)
        # Same magnet from another message is a duplicate while active
        dup = dict(meta, msg_id=99)
        self.assertIsNone(self.store.enqueue(dup, "/library/movies"))
        self.store.set_state(job_id, "running", meta)
        self.store.patch_meta(job_id, progress=42.0, name="Movie")
        recent = self.store.recent()
        self.assertEqual(recent[0]["progress"], 42.0)
        self.assertEqual(recent[0]["name"], "Movie")
        self.store.set_state(job_id, "done")
        self.assertEqual(self.store.done_count(), 1)
        # After completion the same magnet may be queued again
        self.assertIsNotNone(self.store.enqueue(meta, "/library/movies"))

    def test_enqueue_deduplicates_across_connections(self):
        stores = [JobStore(self.db_path) for _ in range(8)]
        barrier = threading.Barrier(len(stores))
        meta = {"type": "http", "url": "https://example.com/same"}

        def enqueue(store):
            barrier.wait()
            return store.enqueue(meta, "/library/movies")

        try:
            with ThreadPoolExecutor(max_workers=len(stores)) as executor:
                results = list(executor.map(enqueue, stores))
            self.assertEqual(sum(job_id is not None for job_id in results), 1)
        finally:
            for store in stores:
                store.close()

    def test_recovery_and_pending_order(self):
        a = self.store.enqueue({"type": "http", "url": "https://x/a"}, "/library/movies")
        b = self.store.enqueue({"type": "http", "url": "https://x/b"}, "/library/movies")
        self.store.set_state(a, "running")
        self.assertEqual(self.store.recover_running(), 1)
        self.assertEqual([j["id"] for j in self.store.pending()], [a, b])

    def test_recovery_finalizes_requested_cancellation(self):
        job_id = self.store.enqueue(
            {"type": "magnet", "url": "magnet:?xt=cancel"},
            "/library/movies",
        )
        self.store.set_state(job_id, "running")
        self.assertIsNotNone(self.store.request_cancel(job_id))
        self.assertEqual(self.store.recover_running(), 1)
        self.assertEqual(self.store.get_state(job_id), "cancelled")
        self.assertEqual(self.store.pending(), [])

    def test_pending_cancel_is_terminal_and_cannot_be_claimed(self):
        job_id = self.store.enqueue(
            {"type": "http", "url": "https://example.com/pending"},
            "/library/movies",
        )
        self.assertIsNotNone(self.store.request_cancel(job_id))
        self.assertEqual(self.store.get_state(job_id), "cancelled")
        self.assertFalse(self.store.start_pending(job_id, {"type": "http"}))

    def test_orphaned_cancel_requests_are_finalized(self):
        job_id = self.store.enqueue(
            {"type": "http", "url": "https://example.com/orphan"},
            "/library/movies",
        )
        self.store.set_state(job_id, "running")
        self.store.request_cancel(job_id)
        self.assertEqual(self.store.finalize_cancel_requests({job_id}), 0)
        self.assertEqual(self.store.get_state(job_id), "cancel-requested")
        self.assertEqual(self.store.finalize_cancel_requests(), 1)
        self.assertEqual(self.store.get_state(job_id), "cancelled")

    def test_request_cancel(self):
        job_id = self.store.enqueue(
            {"type": "magnet", "url": "magnet:?xt=9", "gid": "abc"}, "/library/movies")
        self.store.set_state(job_id, "running")
        meta = self.store.request_cancel(job_id)
        self.assertEqual(meta["gid"], "abc")
        self.assertEqual(self.store.get_state(job_id), "cancel-requested")
        self.store.set_state(job_id, "cancelled")
        self.assertIsNone(self.store.request_cancel(job_id))
        self.assertIsNone(self.store.request_cancel(99999))

    def test_identity(self):
        self.assertEqual(
            job_identity({"type": "file", "chat_id": 1, "msg_id": 2}), "file:1:2")
        self.assertEqual(
            job_identity({"type": "http", "url": "u", "msg_id": 5}), "http:u")


class TestConfig(unittest.TestCase):
    def test_parse_channel_ids(self):
        self.assertEqual(parse_channel_ids("-1001, -1002; -1003"), [-1001, -1002, -1003])
        self.assertEqual(parse_channel_ids(""), [])
        self.assertEqual(parse_channel_ids(None), [])
        with self.assertRaises(ValueError):
            parse_channel_ids("abc")

    def test_env_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            write_env_file(path, {"TG_API_ID": "123", "CUSTOM": "x"})
            values = read_env_file(path)
            self.assertEqual(values["TG_API_ID"], "123")
            self.assertEqual(values["CUSTOM"], "x")
            self.assertEqual(oct(path.stat().st_mode)[-3:], "600")

    def test_folder_whitelist(self):
        settings = Settings(data_dir=Path("/tmp"), library_root=Path("/library"))
        self.assertEqual(settings.folder_path("anime"), Path("/library/anime"))
        with self.assertRaises(ValueError):
            settings.folder_path("../etc")


class TestFormat(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(len(bar(50)), 20)
        self.assertEqual(bar(150), "▰" * 20)
        self.assertEqual(human_size(0), "0.00 B")
        self.assertIn("GB", human_size(2 * 1024**3))
        self.assertEqual(eta_str(45), "45s")
        self.assertEqual(eta_str(125), "2m 5s")
        self.assertEqual(eta_str(3725), "1h 2m")
        self.assertIn("#7", card("✅", "Done", 7, ["row"]))
        self.assertEqual(md_escape("a`b*c"), "a'b·c")


class TestParallelSegments(unittest.TestCase):
    def test_plan_covers_all_chunks_no_overlap(self):
        from pulse.downloaders import TG_CHUNK_SIZE, chunk_count, segment_plan
        for total in (1, TG_CHUNK_SIZE, TG_CHUNK_SIZE * 10 + 5, 3 * 1024**3):
            plan = segment_plan(total, 4)
            flat = [i for a, b in plan for i in range(a, b)]
            self.assertEqual(flat, list(range(chunk_count(total))))
    def test_chunk_bytes_last_partial(self):
        from pulse.downloaders import TG_CHUNK_SIZE, chunk_bytes
        total = TG_CHUNK_SIZE * 2 + 7
        self.assertEqual(chunk_bytes(2, total), 7)
        self.assertEqual(chunk_bytes(0, total), TG_CHUNK_SIZE)
    def test_http_options_scale(self):
        from pulse.aria2_client import Aria2
        self.assertEqual(Aria2.http_options_for_size(1024)["split"], "4")
        self.assertEqual(Aria2.http_options_for_size(50 * 1024**2)["split"], "8")
        self.assertEqual(Aria2.http_options_for_size(None)["split"], "16")
    def test_panel_settings_validation(self):
        import json, tempfile
        from pulse.config import load_panel_settings
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "web.json").write_text(json.dumps(
                {"settings": {"workers": 99, "tg_parallel": 0}}))
            v = load_panel_settings(pathlib.Path(d))
            self.assertEqual(v["workers"], 8)
            self.assertEqual(v["tg_parallel"], 1)


if __name__ == "__main__":
    unittest.main()


class TestNetguardAndUpdates(unittest.TestCase):
    def test_ip_allowed(self):
        import os

        from pulse.netguard import ip_allowed

        for key in ("PULSE_ALLOW_PUBLIC", "PULSE_ALLOW_TAILSCALE"):
            os.environ.pop(key, None)
        self.assertTrue(ip_allowed("192.168.1.50"))
        self.assertTrue(ip_allowed("10.0.0.5"))
        self.assertTrue(ip_allowed("172.16.3.4"))
        self.assertTrue(ip_allowed("127.0.0.1"))
        self.assertTrue(ip_allowed("fd42:7d3a:11ab:17::5"))
        self.assertFalse(ip_allowed("8.8.8.8"))
        self.assertFalse(ip_allowed("2401:4900::1"))
        self.assertFalse(ip_allowed("100.100.1.1"))  # tailscale off by default
        self.assertFalse(ip_allowed(None))
        self.assertFalse(ip_allowed("not-an-ip"))
        os.environ["PULSE_ALLOW_TAILSCALE"] = "true"
        try:
            self.assertTrue(ip_allowed("100.100.1.1"))
        finally:
            del os.environ["PULSE_ALLOW_TAILSCALE"]

    def test_update_check_unconfigured(self):
        import os

        from pulse.updates import check_for_update

        os.environ.pop("PULSE_GITHUB_REPO", None)
        result = check_for_update()
        self.assertFalse(result["update_available"])
        self.assertIn("not configured", result["detail"])

    def test_update_check_private_repo_token_and_404(self):
        import io
        import json
        import os
        import urllib.error
        from unittest import mock

        import pulse.updates as updates

        updates._CACHE.update(at=0.0, repo=None, result=None)
        seen = {}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_open(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            return Resp(json.dumps({"tag_name": "v99.0.0", "html_url": "x"}).encode())

        with mock.patch.dict(
            os.environ,
            {"PULSE_GITHUB_REPO": "owner/pulse", "PULSE_GITHUB_TOKEN": "test-token"},
        ), mock.patch.object(updates.urllib.request, "urlopen", fake_open):
            result = updates.check_for_update(force=True)
        self.assertEqual(seen["auth"], "Bearer test-token")
        self.assertTrue(seen["url"].startswith("https://api.github.com/"))
        self.assertTrue(result["update_available"])
        self.assertNotIn("test-token", json.dumps(result))

        updates._CACHE.update(at=0.0, repo=None, result=None)

        def not_found(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", None, None)

        with mock.patch.dict(
            os.environ, {"PULSE_GITHUB_REPO": "owner/pulse"}, clear=False
        ), mock.patch.object(updates.urllib.request, "urlopen", not_found):
            os.environ.pop("PULSE_GITHUB_TOKEN", None)
            result = updates.check_for_update(force=True)
        self.assertFalse(result["update_available"])
        self.assertIn("private", result["detail"])


class TestJobContextDeleteLater(unittest.TestCase):
    """Regression: 2.3.0 passed delete_later= into JobContext, which had
    no such field — every job died with TypeError before starting."""

    def _ctx(self, **extra):
        from pulse.downloaders import JobContext

        async def reply(*a, **k):
            return None

        async def edit(*a, **k):
            return None

        return JobContext(
            job_id=1, event=None, dest="/tmp", meta={}, settings=None,
            store=None, aria=None, tg=None, active={}, reply=reply,
            edit=edit, **extra)

    def test_accepts_injected_delete_later(self):
        seen = []
        ctx = self._ctx(delete_later=lambda msg, delay: seen.append((msg, delay)))
        ctx.delete_later("card", 10)
        self.assertEqual(seen, [("card", 10)])

    def test_default_delete_later_is_noop(self):
        self._ctx().delete_later("card", 30)  # must not raise
