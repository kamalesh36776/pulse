"""Core logic tests — stdlib only, no telethon/fastapi required.

Run: python3 -m unittest discover -s tests -v   (or pytest)
"""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import pathlib
import unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Test tmpfs is far smaller than the 5 GB production disk reserve;
# the size-aware guard itself is unit-tested with mocked usage.
os.environ.setdefault("MIN_FREE_GB", "0")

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

        class FakeOpener:
            def open(self, request, timeout=None):
                seen["url"] = request.full_url
                seen["auth"] = request.get_header("Authorization")
                return Resp(json.dumps(
                    {"tag_name": "v99.0.0", "html_url": "x"}).encode())

        with mock.patch.dict(
            os.environ,
            {"PULSE_GITHUB_REPO": "owner/pulse", "PULSE_GITHUB_TOKEN": "test-token"},
        ), mock.patch.object(updates.urllib.request, "build_opener",
                             lambda *a: FakeOpener()):
            result = updates.check_for_update(force=True)
        self.assertEqual(seen["auth"], "Bearer test-token")
        self.assertTrue(seen["url"].startswith("https://api.github.com/"))
        self.assertTrue(result["update_available"])
        self.assertNotIn("test-token", json.dumps(result))

        updates._CACHE.update(at=0.0, repo=None, result=None)

        class NotFoundOpener:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(
                    request.full_url, 404, "Not Found", None, None)

        with mock.patch.dict(
            os.environ, {"PULSE_GITHUB_REPO": "owner/pulse"}, clear=False
        ), mock.patch.object(updates.urllib.request, "build_opener",
                             lambda *a: NotFoundOpener()):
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


class Test241SegmentedDownload(unittest.IsolatedAsyncioTestCase):
    """2.4.1 regressions: segment orphans, untrusted sidecar, short
    chunk/write marked done. Uses a fake Telethon client; 8 MiB so
    the parallel path (4 workers x 4 chunks) is exercised."""

    def _harness(self, tmp, tg, total=None):
        from types import SimpleNamespace

        from pulse.downloaders import TG_CHUNK_SIZE, JobContext

        total = total if total is not None else TG_CHUNK_SIZE * 16
        dest = Path(tmp) / "movies"
        dest.mkdir(parents=True, exist_ok=True)
        document = SimpleNamespace(
            size=total, id=111, access_hash=222,
            attributes=[SimpleNamespace(file_name="Movie.2024.mkv")])
        event = SimpleNamespace(id=5, document=document)
        store = SimpleNamespace(
            get_state=lambda job_id: "running",
            patch_meta=lambda *a, **k: None,
            set_state=lambda *a, **k: None)

        async def reply(ev, text):
            return SimpleNamespace(id=99)

        async def edit(msg, text, force=False):
            return None

        ctx = JobContext(
            job_id=1, event=event, dest=str(dest), meta={},
            settings=SimpleNamespace(data_dir=Path(tmp), ui_secs=10**12),
            store=store, aria=None, tg=tg,
            active={1: {"paused": False}}, reply=reply, edit=edit)
        return ctx, dest

    @staticmethod
    def _data(total):
        from pulse.downloaders import TG_CHUNK_SIZE

        return b"".join(bytes([i % 251]) * TG_CHUNK_SIZE
                        for i in range(total // TG_CHUNK_SIZE))

    def _full_tg(self, data, calls=None):
        from types import SimpleNamespace

        from pulse.downloaders import TG_CHUNK_SIZE

        async def iter_download(document, offset=0, request_size=None,
                                limit=None):
            if calls is not None:
                calls.append(offset)
            sent = 0
            while limit is None or sent < limit:
                chunk = data[offset + sent * TG_CHUNK_SIZE:
                             offset + (sent + 1) * TG_CHUNK_SIZE]
                if not chunk:
                    return
                yield chunk
                sent += 1

        return SimpleNamespace(iter_download=iter_download)

    async def test_segment_error_cancels_siblings_before_return(self):
        import asyncio
        from types import SimpleNamespace

        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(total)
        cancelled = []

        async def iter_download(document, offset=0, request_size=None,
                                limit=None):
            if offset == 0:
                raise RuntimeError("segment boom")
            yield data[offset:offset + TG_CHUNK_SIZE]
            try:
                await asyncio.sleep(30)  # orphan would linger here
            except asyncio.CancelledError:
                cancelled.append(offset)
                raise
            yield data[offset + TG_CHUNK_SIZE:
                       offset + 2 * TG_CHUNK_SIZE]  # pragma: no cover

        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._harness(
                tmp, SimpleNamespace(iter_download=iter_download), total)
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(file_dl(ctx), timeout=5)
            # All three siblings were cancelled and awaited, not left
            # running against the closed fd.
            self.assertEqual(sorted(cancelled),
                             [TG_CHUNK_SIZE * 4, TG_CHUNK_SIZE * 8,
                              TG_CHUNK_SIZE * 12])
            self.assertEqual(
                [t for t in asyncio.all_tasks()
                 if t is not asyncio.current_task()], [])
            sidecar = ctx.staging_dir / "Movie (2024).mkv.part.json"
            saved = json.loads(sidecar.read_text())
            self.assertEqual(sum(saved["done"]), 3)  # one chunk each
            self.assertEqual(saved["doc_id"], "111")
            self.assertFalse((dest / "Movie (2024).mkv").exists())

    async def test_sidecar_without_part_is_not_trusted(self):
        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(total)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._harness(tmp, self._full_tg(data, calls), total)
            # Bitmap claims everything done, but there is no .part:
            # honouring it would yield a zero-holed "complete" file.
            (dest / "Movie (2024).mkv.part.json").write_text(json.dumps(
                {"total": total, "done": [True] * 16,
                 "doc_id": "111", "doc_access_hash": "222"}))
            await file_dl(ctx)
            self.assertTrue(calls)  # chunks really re-downloaded
            final = dest / "Movie (2024)" / "Movie (2024).mkv"
            self.assertEqual(final.read_bytes(), data)

    def test_load_sidecar_bitmap_validation(self):
        from pulse.downloaders import load_sidecar_bitmap, write_sidecar_atomic

        with tempfile.TemporaryDirectory() as tmp:
            part = Path(tmp) / "f.mkv.part"
            sidecar = Path(tmp) / "f.mkv.part.json"
            done = [True, False, True]
            write_sidecar_atomic(sidecar, 300, done, {"doc_id": "7"})
            self.assertFalse(Path(str(sidecar) + ".tmp").exists())
            # Missing .part, then wrong-size .part: not trusted.
            self.assertIsNone(load_sidecar_bitmap(
                part, sidecar, 300, 3, {"doc_id": "7"}))
            part.write_bytes(b"x" * 299)
            self.assertIsNone(load_sidecar_bitmap(
                part, sidecar, 300, 3, {"doc_id": "7"}))
            part.write_bytes(b"x" * 300)
            self.assertEqual(load_sidecar_bitmap(
                part, sidecar, 300, 3, {"doc_id": "7"}), done)
            # Wrong document identity: not trusted.
            self.assertIsNone(load_sidecar_bitmap(
                part, sidecar, 300, 3, {"doc_id": "8"}))
            # Legacy sidecar without identity still resumes.
            write_sidecar_atomic(sidecar, 300, done)
            self.assertEqual(load_sidecar_bitmap(
                part, sidecar, 300, 3, {"doc_id": "7"}), done)

    async def test_short_chunk_not_marked_done(self):
        from types import SimpleNamespace

        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16

        async def iter_download(document, offset=0, request_size=None,
                                limit=None):
            yield b"x" * (TG_CHUNK_SIZE - 1)  # one byte short

        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._harness(
                tmp, SimpleNamespace(iter_download=iter_download), total)
            with self.assertRaises(RuntimeError):
                await file_dl(ctx)
            saved = json.loads(
                (ctx.staging_dir / "Movie (2024).mkv.part.json").read_text())
            self.assertEqual(saved["done"], [False] * 16)
            self.assertFalse((dest / "Movie (2024).mkv").exists())

    async def test_short_pwrite_not_marked_done(self):
        from unittest import mock

        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(total)
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._harness(tmp, self._full_tg(data), total)
            with mock.patch("pulse.downloaders.os.pwrite",
                            side_effect=lambda fd, chunk, off: len(chunk) - 1):
                with self.assertRaises(RuntimeError):
                    await file_dl(ctx)
            saved = json.loads(
                (ctx.staging_dir / "Movie (2024).mkv.part.json").read_text())
            self.assertEqual(saved["done"], [False] * 16)


class Test241ButtonsSpeedLimitChart(unittest.IsolatedAsyncioTestCase):
    def _service(self):
        from pulse.bot import BotService

        svc = BotService.__new__(BotService)
        svc.bot_token = "token"
        svc.channel_ids = [-100]
        svc.owner_id = None
        svc.active = {7: {"paused": False}}
        svc._cards = {}
        from types import SimpleNamespace

        svc.store = SimpleNamespace(
            get=lambda job_id: {"meta": {}, "state": "running"},
            set_state=lambda *a, **k: None)
        svc.aria = SimpleNamespace(pause=lambda gid: None,
                                   resume=lambda gid: None)
        calls = []

        async def fake_bot_api(method, payload):
            calls.append((method, payload))
            return {}

        svc._bot_api = fake_bot_api
        return svc, calls

    async def test_pause_resume_flips_inline_button(self):
        from pulse.bot import _BotApiMessage

        svc, calls = self._service()
        svc._remember_card(_BotApiMessage(svc, -100, 42),
                           "⬇️ **Downloading** · `#7`")
        await svc._control_one(None, "pause", 7, quiet=True)
        method, payload = calls[-1]
        self.assertEqual(method, "editMessageReplyMarkup")
        toggle = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(toggle, {"text": "▶️ Resume",
                                  "callback_data": "pulse:resume:7"})
        await svc._control_one(None, "resume", 7, quiet=True)
        toggle = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(toggle["callback_data"], "pulse:pause:7")

    async def test_callback_seeds_card_after_restart(self):
        svc, calls = self._service()  # _cards empty, as after restart
        await svc._on_bot_callback({
            "id": "q1", "from": {"id": 1}, "data": "pulse:pause:7",
            "message": {"message_id": 42, "chat": {"id": -100},
                        "text": "Downloading #7"}})
        method, payload = calls[-1]
        self.assertEqual(method, "editMessageReplyMarkup")
        self.assertEqual(payload["message_id"], 42)
        toggle = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(toggle["callback_data"], "pulse:resume:7")

    def test_speed_limit_rpc_params_is_list(self):
        from types import SimpleNamespace

        from pulse.aria2_client import Aria2

        seen = []
        client = Aria2("localhost", 6800)
        client._api = SimpleNamespace(client=SimpleNamespace(
            call=lambda method, params: seen.append((method, params))))
        client.set_speed_limit_kbps(500)
        self.assertEqual(seen, [("aria2.changeGlobalOption",
                                 [{"max-overall-download-limit": "500K"}])])

    def test_chart_guarded_when_logged_out(self):
        js = (Path(__file__).resolve().parent.parent
              / "static" / "app.js").read_text()
        draw = js[js.index("async function drawChart"):]
        self.assertLess(draw.index('$("#app").classList.contains("hidden")'),
                        draw.index('api("/api/history")'))


class Test242RenameFixes(unittest.TestCase):
    def test_year_in_title_uses_release_year(self):
        self.assertEqual(smart_rename("1917.2019.1080p.WEB-DL.mkv"),
                         "1917 (2019).mkv")
        self.assertEqual(
            smart_rename("2001.A.Space.Odyssey.1968.1080p.mkv"),
            "2001 A Space Odyssey (1968).mkv")
        self.assertEqual(smart_rename("2012.2009.1080p.mkv"),
                         "2012 (2009).mkv")
        self.assertEqual(smart_rename("Movie.2024.1080p.mkv"),
                         "Movie (2024).mkv")
        # A lone year is the title, not a suffix on download_<ts>.
        self.assertEqual(smart_rename("1917.mkv"), "1917.mkv")

    def test_language_word_mid_title_kept_trailing_stripped(self):
        self.assertEqual(
            smart_rename("The.English.Patient.1996.1080p.mkv"),
            "The English Patient (1996).mkv")
        self.assertEqual(smart_rename("Movie.Tamil.2024.1080p.mkv"),
                         "Movie (2024).mkv")
        self.assertEqual(smart_rename("Movie English 1080p.mkv"),
                         "Movie.mkv")
        self.assertEqual(smart_rename("Dual.2022.1080p.mkv"),
                         "Dual (2022).mkv")

    def test_subtitle_glob_metachars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Show [1080p].S01E01.mkv").write_bytes(b"x")
            (root / "Show [1080p].S01E01.en.srt").write_text("subs")
            renamed = rename_media_files(
                [root / "Show [1080p].S01E01.mkv"], root)
            self.assertEqual(renamed, ["Show - S01E01.mkv"])
            self.assertTrue(
                (root / "Show" / "Season 01" / "Show - S01E01.en.srt").exists())

    def test_filename_byte_cap(self):
        out = smart_rename("VeryLongAnimeTitle " + "x" * 300 + " - 07 [1080p].mkv")
        self.assertLessEqual(len(out.encode()), 245)
        self.assertTrue(out.endswith(" - S01E07.mkv"))
        with tempfile.TemporaryDirectory() as tmp:
            # .part and .part.json must both fit in 255 bytes.
            (Path(tmp) / (out + ".part.json")).write_bytes(b"x")
        uni = smart_rename("é" * 200 + ".2024.mkv")
        self.assertLessEqual(len(uni.encode()), 245)
        self.assertTrue(uni.endswith(" (2024).mkv"))


class Test243RenameFixes(unittest.TestCase):
    def test_movie_release_number_is_not_an_episode(self):
        # Live case 2026-12-19: this landed as "... - S01E192.mkv".
        self.assertEqual(
            smart_rename(
                "Ramayana.2026.Tamil.HQ.WEB-DL.DD+5.1.-.192.mkv"),
            "Ramayana (2026).mkv")
        self.assertEqual(
            smart_rename("Movie.2024.Hindi.DDP5.1.-.320.mkv"),
            "Movie (2024).mkv")
        # Year but no release tags: still an anime episode.
        self.assertEqual(smart_rename("Naruto 2002 - 192.mkv"),
                         "Naruto 2002 - S01E192.mkv")
        self.assertEqual(
            smart_rename("[SubsPlease] Frieren - 07 [1080p].mkv"),
            "Frieren - S01E07.mkv")
        # Explicit episode markers always win.
        self.assertEqual(
            smart_rename("Ramayana.2026.Tamil.S01E192.mkv"),
            "Ramayana 2026 - S01E192.mkv")

    def test_three_digit_episode_folder_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Show.S01E192.720p.mkv").write_bytes(b"x")
            renamed = rename_media_files(
                [root / "Show.S01E192.720p.mkv"], root)
            self.assertEqual(renamed, ["Show - S01E192.mkv"])
            self.assertTrue(
                (root / "Show" / "Season 01" / "Show - S01E192.mkv")
                .exists())


class Test243MkvTitles(unittest.TestCase):
    # Shape of `mkvmerge -J` for the live Ramayana file: every
    # track title was the release site, audio is Tamil twice.
    TRACKS = [
        {"id": 0, "type": "video", "codec": "AVC/H.264",
         "properties": {"number": 1, "language": "und",
                        "track_name": "www.5MovieRulz.company"}},
        {"id": 1, "type": "audio", "codec": "E-AC-3",
         "properties": {"number": 2, "language": "tam",
                        "audio_channels": 6,
                        "track_name": "www.5MovieRulz.company"}},
        {"id": 2, "type": "audio", "codec": "AAC",
         "properties": {"number": 3, "language": "tam",
                        "audio_channels": 2,
                        "track_name": "www.5MovieRulz.company"}},
        {"id": 3, "type": "subtitles", "codec": "SubRip/SRT",
         "properties": {"number": 4, "language": "eng",
                        "track_name": "www.5MovieRulz.company"}},
    ]

    def test_plan_clean_titles(self):
        from pulse.mkvmeta import plan_track_titles
        self.assertEqual(
            plan_track_titles(self.TRACKS, "Ramayana (2026)"),
            {0: "Ramayana (2026)", 1: "Tamil 5.1",
             2: "Tamil 2.0", 3: "English"})

    def test_unique_language_stays_bare(self):
        from pulse.mkvmeta import plan_track_titles
        tracks = [
            {"id": 0, "type": "video", "codec": "AVC",
             "properties": {"number": 1, "language": "und"}},
            {"id": 1, "type": "audio", "codec": "AC-3",
             "properties": {"number": 2, "language": "tel",
                            "audio_channels": 6}},
            {"id": 2, "type": "audio", "codec": "AAC",
             "properties": {"number": 3, "language": "und",
                            "audio_channels": 2}},
        ]
        self.assertEqual(plan_track_titles(tracks, "Movie (2024)"),
                         {0: "Movie (2024)", 1: "Telugu", 2: "Audio"})

    def test_mkvpropedit_args(self):
        from pulse.mkvmeta import build_mkvpropedit_args
        args = build_mkvpropedit_args(
            "/library/movies/Ramayana (2026)/Ramayana (2026).mkv",
            {"tracks": self.TRACKS}, "Ramayana (2026)")
        self.assertEqual(args[:7], [
            "mkvpropedit",
            "/library/movies/Ramayana (2026)/Ramayana (2026).mkv",
            "--edit", "info", "--set", "title=Ramayana (2026)",
            "--tags"])
        self.assertIn("all:", args)
        self.assertIn("track:@2", args)
        self.assertIn("name=Tamil 5.1", args)
        self.assertIn("name=English", args)
        self.assertNotIn("5MovieRulz", " ".join(args))

    def test_clean_title_keeps_year_strips_collision(self):
        from pulse.mkvmeta import clean_title_for
        self.assertEqual(clean_title_for("Ramayana (2026)"),
                         "Ramayana (2026)")
        self.assertEqual(clean_title_for("Movie (2024) (2)"),
                         "Movie (2024)")
        self.assertEqual(clean_title_for("Show - S01E07 (2)"),
                         "Show - S01E07")

    def test_clean_never_raises_on_junk(self):
        from pulse.mkvmeta import clean_mkv_titles
        with tempfile.TemporaryDirectory() as tmp:
            junk = Path(tmp) / "Movie (2024).mkv"
            junk.write_bytes(b"not a matroska file")
            self.assertFalse(clean_mkv_titles(junk))
            self.assertFalse(clean_mkv_titles(Path(tmp) / "x.mp4"))


class Test242DownloadFixes(unittest.IsolatedAsyncioTestCase):
    def _ctx(self, tmp, dest, tg=None, store=None, aria=None, total=None,
             active=None, meta=None, job_id=1):
        from types import SimpleNamespace

        from pulse.downloaders import JobContext

        document = SimpleNamespace(
            size=total, id=111, access_hash=222,
            attributes=[SimpleNamespace(file_name="Movie.2024.mkv")])
        event = SimpleNamespace(id=5, document=document)
        if store is None:
            store = SimpleNamespace(
                get_state=lambda j: "running",
                patch_meta=lambda *a, **k: None,
                set_state=lambda *a, **k: None)

        async def reply(ev, text):
            return SimpleNamespace(id=99)

        async def edit(msg, text, force=False):
            return None

        return JobContext(
            job_id=job_id, event=event, dest=str(dest), meta=meta or {},
            settings=SimpleNamespace(data_dir=Path(tmp), ui_secs=10**12),
            store=store, aria=aria, tg=tg,
            active=active if active is not None else {job_id: {"paused": False}},
            reply=reply, edit=edit)

    @staticmethod
    def _data(n_chunks):
        from pulse.downloaders import TG_CHUNK_SIZE

        return b"".join(bytes([i % 251]) * TG_CHUNK_SIZE
                        for i in range(n_chunks))

    def _full_tg(self, data, calls=None):
        from types import SimpleNamespace

        from pulse.downloaders import TG_CHUNK_SIZE

        async def iter_download(document, offset=0, request_size=None,
                                limit=None):
            if calls is not None:
                calls.append(offset)
            sent = 0
            while limit is None or sent < limit:
                chunk = data[offset + sent * TG_CHUNK_SIZE:
                             offset + (sent + 1) * TG_CHUNK_SIZE]
                if not chunk:
                    return
                yield chunk
                sent += 1

        return SimpleNamespace(iter_download=iter_download)

    async def test_full_size_zero_part_without_sidecar_not_trusted(self):
        # Kill between ftruncate(total) and first sidecar write left
        # exactly this state; it used to rename zeros to Complete.
        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(16)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            part = dest / "Movie (2024).mkv.part"
            with open(part, "wb") as f:
                f.truncate(total)
            ctx = self._ctx(tmp, dest, tg=self._full_tg(data, calls),
                            total=total)
            await file_dl(ctx)
            self.assertTrue(calls)
            final = dest / "Movie (2024)" / "Movie (2024).mkv"
            self.assertEqual(final.read_bytes(), data)

    async def test_legacy_shorter_part_prefix_still_honoured(self):
        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(16)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            (dest / "Movie (2024).mkv.part").write_bytes(data[:TG_CHUNK_SIZE * 4])
            ctx = self._ctx(tmp, dest, tg=self._full_tg(data, calls),
                            total=total)
            await file_dl(ctx)
            self.assertNotIn(0, calls)  # first segment already done
            final = dest / "Movie (2024)" / "Movie (2024).mkv"
            self.assertEqual(final.read_bytes(), data)

    async def test_sidecar_written_before_ftruncate_and_throttled(self):
        from unittest import mock

        import pulse.downloaders as dl
        from pulse.downloaders import TG_CHUNK_SIZE, file_dl

        total = TG_CHUNK_SIZE * 16
        data = self._data(16)
        writes = []
        real_write = dl.write_sidecar_atomic
        sidecar_at_truncate = []
        real_truncate = dl.os.ftruncate

        def counting_write(*a, **k):
            writes.append(1)
            return real_write(*a, **k)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            ctx = self._ctx(tmp, dest, tg=self._full_tg(data), total=total)
            sidecar = ctx.staging_dir / "Movie (2024).mkv.part.json"

            def checking_truncate(fd, length):
                sidecar_at_truncate.append(sidecar.exists())
                return real_truncate(fd, length)

            with mock.patch.object(dl, "write_sidecar_atomic", counting_write), \
                    mock.patch.object(dl.os, "ftruncate", checking_truncate):
                await file_dl(ctx)
            self.assertEqual(sidecar_at_truncate, [True])
            # 16 chunks, throttled: not one full rewrite per chunk.
            self.assertLessEqual(len(writes), 2)

    async def test_aria_cancel_deletes_partials(self):
        import asyncio
        from types import SimpleNamespace

        from pulse.downloaders import magnet_dl

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            partial = dest / "Movie.2024.mkv"
            partial.write_bytes(b"x" * 1000)
            Path(str(partial) + ".aria2").write_bytes(b"ctrl")
            removed = set()
            dl_obj = SimpleNamespace(
                gid="abc", has_failed=False, is_removed=False,
                is_complete=False, is_metadata=False, followed_by_ids=[],
                total_length=10000, completed_length=1000, download_speed=0,
                name="Movie.2024.mkv",
                files=[SimpleNamespace(path=str(partial))], error_message="")

            class FakeAria:
                def get(self, gid):
                    if gid in removed:
                        raise RuntimeError("GID not found")
                    return dl_obj

                def remove(self, gid, files=False):
                    removed.add(gid)

                def add_magnet(self, url, d):
                    return dl_obj

                def pause(self, gid):
                    pass

                def resume(self, gid):
                    pass

            store = SimpleNamespace(
                get_state=lambda j: "running",
                patch_meta=lambda *a, **k: None,
                set_state=lambda *a, **k: None)
            active = {1: {"paused": False, "cancelled": False, "gid": "abc"}}
            ctx = self._ctx(tmp, dest, store=store, aria=FakeAria(),
                            active=active,
                            meta={"type": "magnet", "url": "magnet:?x",
                                  "gid": "abc"})
            task = asyncio.create_task(magnet_dl(ctx))
            await asyncio.sleep(0.3)
            # Bot cancel path: flag + task cancel, NO aria.remove first.
            active[1]["cancelled"] = True
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(partial.exists())
            self.assertFalse(Path(str(partial) + ".aria2").exists())

    async def test_pause_before_gid_and_metadata_follow(self):
        from types import SimpleNamespace

        from pulse.downloaders import magnet_dl

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            real_file = dest / "Movie.2024.mkv"
            real_file.write_bytes(b"x" * 100)
            meta_dl = SimpleNamespace(
                gid="meta", has_failed=False, is_removed=False,
                is_complete=True, is_metadata=True, followed_by_ids=["real"],
                total_length=100, completed_length=100, download_speed=0,
                name="[METADATA]", files=[], error_message="")
            real_dl = SimpleNamespace(
                gid="real", has_failed=False, is_removed=False,
                is_complete=True, is_metadata=False, followed_by_ids=[],
                total_length=100, completed_length=100, download_speed=0,
                name="Movie.2024.mkv",
                files=[SimpleNamespace(path=str(real_file))],
                error_message="")
            calls = []

            class FakeAria:
                def add_magnet(self, url, d):
                    calls.append("add")
                    return meta_dl

                def get(self, gid):
                    return meta_dl if gid == "meta" else real_dl

                def remove(self, gid, files=False):
                    calls.append(f"remove:{gid}")

                def pause(self, gid):
                    calls.append(f"pause:{gid}")

                def resume(self, gid):
                    calls.append(f"resume:{gid}")

            store = JobStore(Path(tmp) / "jobs.db")
            jid = store.enqueue({"type": "magnet", "url": "magnet:?x"}, str(dest))
            store.start_pending(jid, {"type": "magnet", "url": "magnet:?x"})
            store.patch_meta(jid, paused=True)  # paused before GID existed
            ctx = self._ctx(
                tmp, dest, store=store, aria=FakeAria(),
                active={jid: {"paused": True}},
                meta={"type": "magnet", "url": "magnet:?x"}, job_id=jid)
            await magnet_dl(ctx)
            self.assertIn("pause:meta", calls)
            self.assertIn("pause:real", calls)
            # patch_meta(gid=...) must not clobber the paused flag.
            self.assertTrue(store.get(jid)["meta"].get("paused"))
            store.close()

    async def _fake_gdown(self, tmp, body):
        import os

        bindir = Path(tmp) / "bin"
        bindir.mkdir(exist_ok=True)
        fake = bindir / "gdown"
        fake.write_text("#!/usr/bin/env python3\n" + body)
        fake.chmod(0o755)
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bindir) + ":" + old
        return old

    async def test_gdown_cancel_spares_concurrent_job_file(self):
        import asyncio
        import os
        from types import SimpleNamespace

        from pulse.downloaders import gdrive_dl

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            old = await self._fake_gdown(
                tmp,
                "import pathlib, sys, time\n"
                "out = sys.argv[sys.argv.index('-O') + 1]\n"
                "pathlib.Path(out, 'gdrive.partial.mkv').write_bytes(b'g' * 10)\n"
                "time.sleep(30)\n")
            try:
                store = SimpleNamespace(
                    get_state=lambda j: "running",
                    patch_meta=lambda *a, **k: None,
                    set_state=lambda *a, **k: None)
                active = {1: {"cancelled": False, "paused": False}}
                ctx = self._ctx(
                    tmp, dest, store=store, active=active,
                    meta={"type": "gdrive",
                          "url": "https://drive.google.com/file/d/x"})
                task = asyncio.create_task(gdrive_dl(ctx))
                await asyncio.sleep(1.0)
                other = dest / "OtherJob.Movie.2024.mkv"
                other.write_bytes(b"o" * 10)
                active[1]["cancelled"] = True
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=10)
                self.assertTrue(other.exists())
                self.assertFalse((dest / "gdrive.partial.mkv").exists())
                self.assertEqual(
                    [p for p in dest.iterdir()
                     if p.name.startswith(".pulse-gdown")], [])
            finally:
                os.environ["PATH"] = old

    async def test_gdown_success_spares_concurrent_job_file(self):
        import asyncio
        import os
        from types import SimpleNamespace

        from pulse.downloaders import gdrive_dl

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            old = await self._fake_gdown(
                tmp,
                "import pathlib, sys, time\n"
                "time.sleep(0.5)\n"
                "out = sys.argv[sys.argv.index('-O') + 1]\n"
                "pathlib.Path(out, 'Drive.Movie.2023.1080p.mkv')"
                ".write_bytes(b'd' * 10)\n")
            try:
                store = SimpleNamespace(
                    get_state=lambda j: "running",
                    patch_meta=lambda *a, **k: None,
                    set_state=lambda *a, **k: None)
                ctx = self._ctx(
                    tmp, dest, store=store,
                    meta={"type": "gdrive",
                          "url": "https://drive.google.com/file/d/x"})
                task = asyncio.create_task(gdrive_dl(ctx))
                await asyncio.sleep(0.2)
                other = dest / "OtherJob.Movie.2024.mkv"
                other.write_bytes(b"o" * 10)
                await asyncio.wait_for(task, timeout=10)
                self.assertTrue(other.exists())  # not renamed away
                self.assertTrue(
                    (dest / "Drive Movie (2023)" / "Drive Movie (2023).mkv")
                    .exists())
                self.assertEqual(
                    [p for p in dest.iterdir()
                     if p.name.startswith(".pulse-gdown")], [])
            finally:
                os.environ["PATH"] = old


class Test242BotFixes(unittest.IsolatedAsyncioTestCase):
    def _service(self, tmp):
        from types import SimpleNamespace

        import pulse.bot as botmod

        svc = botmod.BotService.__new__(botmod.BotService)
        svc.settings = SimpleNamespace(max_retries=3, min_free_gb=0,
                                       ui_secs=4, data_dir=Path(tmp))
        svc.store = JobStore(Path(tmp) / "jobs.db")
        svc.aria = None
        svc.tg = None
        svc.active = {}
        svc.env = {}
        svc._stopping = False
        svc._cards = {}
        svc.bot_token = ""
        svc.channel_ids = [-100]
        replies = []

        async def fake_reply(ev, text):
            replies.append(text)
            return SimpleNamespace(id=1)

        async def fake_edit(*a, **k):
            return None

        svc.reply = fake_reply
        svc.edit = fake_edit
        svc._delete_later = lambda msg, delay=10: None
        return svc, replies

    async def test_cancel_during_retry_sleep_cleans_partials(self):
        import asyncio

        import pulse.bot as botmod

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            part = dest / "Movie (2024).mkv.part"
            side = Path(str(part) + ".json")

            async def failing(ctx):
                part.write_bytes(b"x" * 100)
                side.write_text("{}")
                ctx.store.patch_meta(ctx.job_id, name="Movie (2024).mkv")
                raise RuntimeError("stream boom")

            orig = botmod.DOWNLOADERS["file"]
            botmod.DOWNLOADERS["file"] = failing
            try:
                svc, _ = self._service(tmp)
                jid = svc.store.enqueue(
                    {"type": "file", "chat_id": 1, "msg_id": 2}, str(dest))
                svc.active[jid] = {"cancelled": False, "paused": False}
                task = asyncio.create_task(svc._run(
                    None, str(dest),
                    {"type": "file", "chat_id": 1, "msg_id": 2}, jid))
                svc.active[jid]["task"] = task
                await asyncio.sleep(0.3)  # in the 15s retry sleep
                await svc._cancel(None, jid, quiet=True)
                self.assertEqual(svc.store.get_state(jid), "cancelled")
                self.assertFalse(part.exists())
                self.assertFalse(side.exists())
                svc.store.close()
            finally:
                botmod.DOWNLOADERS["file"] = orig

    async def test_panel_cancel_during_retry_sleep_cleans_partials(self):
        import asyncio

        import pulse.bot as botmod

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            part = dest / "Movie (2024).mkv.part"

            async def failing(ctx):
                part.write_bytes(b"x" * 100)
                ctx.store.patch_meta(ctx.job_id, name="Movie (2024).mkv")
                raise RuntimeError("stream boom")

            orig = botmod.DOWNLOADERS["file"]
            botmod.DOWNLOADERS["file"] = failing
            try:
                svc, _ = self._service(tmp)
                jid = svc.store.enqueue(
                    {"type": "file", "chat_id": 1, "msg_id": 2}, str(dest))
                svc.active[jid] = {"cancelled": False, "paused": False}
                task = asyncio.create_task(svc._run(
                    None, str(dest),
                    {"type": "file", "chat_id": 1, "msg_id": 2}, jid))
                svc.active[jid]["task"] = task
                await asyncio.sleep(0.3)
                svc.store.request_cancel(jid)  # panel path, no task cancel
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
                self.assertEqual(svc.store.get_state(jid), "cancelled")
                self.assertFalse(part.exists())
                svc.store.close()
            finally:
                botmod.DOWNLOADERS["file"] = orig

    async def test_cancel_during_worker_message_recovery(self):
        import asyncio
        from collections import deque
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            svc, replies = self._service(tmp)
            meta = {"type": "file", "chat_id": 1, "msg_id": 2}
            jid = svc.store.enqueue(meta, str(dest))
            svc.queue = deque([(None, str(dest), meta, jid)])
            svc._known_pending_ids = {jid}
            svc._queue_event = asyncio.Event()

            async def slow_get(chat_id, ids=None):
                await asyncio.sleep(0.6)
                return SimpleNamespace(id=2)

            svc.tg = SimpleNamespace(get_messages=slow_get)
            ran = []

            async def fake_run(event, d, m, j):
                ran.append(j)

            svc._run = fake_run
            worker = asyncio.create_task(svc._worker(0))
            await asyncio.sleep(0.15)  # popped, awaiting get_messages
            await svc._cancel(None, jid, quiet=False)
            self.assertFalse(any("not found" in r for r in replies))
            await asyncio.sleep(0.8)
            self.assertEqual(ran, [])  # job must not run after cancel
            self.assertEqual(svc.store.get_state(jid), "cancelled")
            svc._stopping = True
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
            svc.store.close()

    async def test_pause_during_worker_message_recovery(self):
        import asyncio
        from collections import deque
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            svc, _ = self._service(tmp)
            meta = {"type": "file", "chat_id": 1, "msg_id": 2}
            jid = svc.store.enqueue(meta, str(dest))
            svc.queue = deque([(None, str(dest), meta, jid)])
            svc._known_pending_ids = {jid}
            svc._queue_event = asyncio.Event()

            async def slow_get(chat_id, ids=None):
                await asyncio.sleep(0.4)
                return SimpleNamespace(id=2)

            svc.tg = SimpleNamespace(get_messages=slow_get)
            seen = []

            async def fake_run(event, d, m, j):
                seen.append((m.get("paused"),
                             svc.active[j]["paused"]))

            svc._run = fake_run
            worker = asyncio.create_task(svc._worker(0))
            await asyncio.sleep(0.15)
            await svc._control_one(None, "pause", jid, quiet=True)
            await asyncio.sleep(0.6)
            self.assertEqual(seen, [(True, True)])
            self.assertTrue(svc.store.get(jid)["meta"].get("paused"))
            svc._stopping = True
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
            svc.store.close()

    async def test_cancel_queued_then_retry_is_picked_up(self):
        # 2.8.3: cancelling a queued job via Telegram must forget
        # its ID, else a later panel Retry (cancelled -> pending)
        # is skipped by the pending poller until bot restart.
        import asyncio
        from collections import deque

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            svc, _ = self._service(tmp)
            meta = {"type": "file", "chat_id": 1, "msg_id": 2}
            jid = svc.store.enqueue(meta, str(dest))
            svc.queue = deque([(None, str(dest), meta, jid)])
            svc._known_pending_ids = {jid}
            svc._queue_event = asyncio.Event()

            await svc._cancel(None, jid, quiet=True)
            self.assertEqual(svc.store.get_state(jid), "cancelled")
            self.assertEqual(list(svc.queue), [])
            self.assertNotIn(jid, svc._known_pending_ids)

            # Panel Retry: cancelled -> pending, poller re-queues it.
            self.assertTrue(svc.store.retry_job(jid))
            svc._recover_pending_added_after_startup()
            self.assertEqual([item[3] for item in svc.queue], [jid])
            self.assertIn(jid, svc._known_pending_ids)
            svc.store.close()


class Test243FloodWait(unittest.TestCase):
    def test_flood_wait_seconds(self):
        from pulse.downloaders import flood_wait_seconds

        class FloodWaitError(Exception):
            def __init__(self, seconds):
                self.seconds = seconds

        self.assertEqual(flood_wait_seconds(FloodWaitError(300)), 300.0)
        self.assertEqual(flood_wait_seconds(FloodWaitError(0)), 0.0)
        self.assertIsNone(flood_wait_seconds(RuntimeError("boom")))
        self.assertIsNone(flood_wait_seconds(FloodWaitError("soon")))


class Test250LiteJellyseerr(unittest.TestCase):
    def test_item_shaping_filters_boxsets_and_bad_ids(self):
        from pulse.jellyfin import _clean_item, valid_item_id
        good = {"Id": "a" * 32, "Name": "<script>x</script>",
                "Type": "Movie", "ProductionYear": 2026,
                "ImageTags": {"Primary": "t"}}
        item = _clean_item(good)
        self.assertEqual(item["name"], "<script>x</script>")  # data; UI escapes
        self.assertTrue(item["has_poster"])
        self.assertIsNone(_clean_item({**good, "Type": "BoxSet"}))
        self.assertIsNone(_clean_item({**good, "Id": "../../etc/passwd"}))
        self.assertFalse(valid_item_id("a" * 31))
        self.assertFalse(valid_item_id("g" * 32))

    def test_library_items_degrades_without_config(self):
        from pulse.jellyfin import library_items, fetch_poster
        for base, key in [(None, None), ("", "k"), ("http://x", "")]:
            out = library_items(base, key)
            self.assertFalse(out["ok"])
            self.assertEqual(out["items"], [])
            self.assertIn("Setup", out["detail"])
        self.assertIsNone(fetch_poster(None, None, "a" * 32))
        self.assertIsNone(fetch_poster("http://x", "k", "../secret"))
        self.assertIsNone(fetch_poster("http://x", "k", "a" * 32, "Evil"))

    def test_library_items_unreachable_never_raises(self):
        from pulse.jellyfin import library_items
        out = library_items("http://127.0.0.1:9", "k")
        self.assertFalse(out["ok"])
        self.assertTrue(out["configured"])

    def test_paused_flag_shared_between_panel_and_bot(self):
        # Panel writes meta.paused; JobContext.paused must honour it
        # even when the live registry says otherwise (and vice versa).
        import tempfile
        from pulse.downloaders import JobContext
        from pulse.jobs import JobStore
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            job_id = store.enqueue({"type": "magnet", "url": "magnet:?x"}, tmp)
            active = {job_id: {"paused": False}}
            async def noop(*a, **k):
                return None
            ctx = JobContext(job_id=job_id, event=None, dest=tmp,
                             meta={}, settings=None, store=store,
                             aria=None, tg=None, active=active,
                             reply=noop, edit=noop)
            self.assertFalse(ctx.paused())
            store.patch_meta(job_id, paused=True)   # panel pause
            self.assertTrue(ctx.paused())
            self.assertTrue(active[job_id]["paused"])  # registry synced
            store.patch_meta(job_id, paused=False)  # panel resume
            self.assertFalse(ctx.paused())
            store.close()


class Test251AuditFixes(unittest.TestCase):
    """Regressions from the 2.5.0/2.5.1 adversarial audit."""

    def test_panel_pause_of_pending_job_survives_start(self):
        # Panel pauses a pending job; the bot worker then starts it
        # with its stale in-memory meta. The persisted flag must win
        # in both directions (pause and resume).
        from pulse.jobs import JobStore
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            queued = {"type": "magnet", "url": "magnet:?x"}
            job_id = store.enqueue(dict(queued), tmp)
            store.patch_meta(job_id, paused=True)       # panel pause
            self.assertTrue(store.start_pending(job_id, queued))
            self.assertTrue(store.get(job_id)["meta"]["paused"])

            queued2 = {"type": "http", "url": "https://x/y.mkv",
                       "paused": True}
            job2 = store.enqueue(dict(queued2), tmp)
            store.patch_meta(job2, paused=False)        # panel resume
            self.assertTrue(store.start_pending(job2, queued2))
            self.assertFalse(store.get(job2)["meta"]["paused"])
            store.close()

    def test_patch_meta_atomic_across_store_instances(self):
        # Bot (progress) and panel (paused) are separate processes
        # with separate JobStore instances/locks. An interleaved
        # patch must not revert the other's fields.
        import pulse.jobs as jobs_mod
        from pulse.jobs import JobStore
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "jobs.db"
            bot, panel = JobStore(db), JobStore(db)
            job_id = bot.enqueue(
                {"type": "magnet", "url": "magnet:?x", "gid": "abc"}, tmp)
            bot.set_state(job_id, "running")
            real_loads = json.loads
            entered, release = threading.Event(), threading.Event()

            def slow_loads(s, *a, **k):
                if threading.current_thread().name == "bot-progress":
                    entered.set()       # bot read done, write pending
                    release.wait(10)
                return real_loads(s, *a, **k)

            jobs_mod.json.loads = slow_loads
            try:
                t_bot = threading.Thread(
                    target=lambda: bot.patch_meta(job_id, progress=50.0),
                    name="bot-progress")
                t_bot.start()
                self.assertTrue(entered.wait(5))
                t_panel = threading.Thread(
                    target=lambda: panel.patch_meta(job_id, paused=True),
                    name="panel-pause")
                t_panel.start()
                t_panel.join(0.5)      # blocks on the write lock now
                release.set()
                t_bot.join(10)
                t_panel.join(10)
            finally:
                jobs_mod.json.loads = real_loads
            meta = panel.get(job_id)["meta"]
            self.assertTrue(meta["paused"])         # pause not reverted
            self.assertEqual(meta["progress"], 50.0)
            self.assertEqual(meta["gid"], "abc")
            bot.close()
            panel.close()

    def test_poster_rejects_svg_accepts_raster(self):
        from unittest import mock
        import pulse.jellyfin as jf

        def fake_open(ctype, body=b"\xff\xd8jpeg"):
            class Resp:
                headers = mock.Mock(
                    get_content_type=lambda: ctype)
                def read(self, n=-1):
                    return body
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
            return lambda req, timeout=0: Resp()

        with mock.patch.object(jf, "_open",
                               fake_open("image/svg+xml", b"<svg/>")):
            self.assertIsNone(
                jf.fetch_poster("http://jf:8096", "k", "a" * 32))
        with mock.patch.object(jf, "_open", fake_open("text/html")):
            self.assertIsNone(
                jf.fetch_poster("http://jf:8096", "k", "a" * 32))
        with mock.patch.object(jf, "_open", fake_open("image/webp")):
            got = jf.fetch_poster("http://jf:8096", "k", "a" * 32)
            self.assertEqual(got[1], "image/webp")

    def test_redirect_strips_api_key_cross_host_only(self):
        import urllib.request
        from pulse.jellyfin import _NoAuthRedirect
        handler = _NoAuthRedirect()
        req = urllib.request.Request(
            "http://jf.local:8096/Items/x/Images/Primary",
            headers={"Authorization": 'MediaBrowser Token="k"'})
        cross = handler.redirect_request(
            req, None, 302, "Found", {},
            "http://evil.example/x.jpg")
        self.assertNotIn("Authorization", cross.headers)
        same = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://jf.local:8096/Items/x/Images/Primary")
        self.assertIn("Authorization", same.headers)

    def test_clean_item_tolerates_malformed_image_tags(self):
        from pulse.jellyfin import _clean_item
        base = {"Id": "a" * 32, "Name": "X", "Type": "Movie"}
        for tags in ("oops", ["Primary"], 42, None):
            item = _clean_item({**base, "ImageTags": tags})
            self.assertIsNotNone(item)
            self.assertFalse(item["has_poster"])


class Test253PosixPathMeta(unittest.TestCase):
    """aria2p file .path values are PosixPath; patch_meta(files=...)
    crashed live magnet jobs with a JSON TypeError (2026-12-28)."""

    def test_patch_meta_accepts_path_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            job_id = store.enqueue({"type": "magnet", "url": "magnet:?x"}, tmp)
            store.patch_meta(job_id, files=[Path(tmp) / "Movie.mkv"],
                             progress=12.5)
            meta = store.get(job_id)["meta"]
            self.assertEqual(meta["files"], [str(Path(tmp) / "Movie.mkv")])
            self.assertEqual(meta["progress"], 12.5)
            store.close()

    def test_other_types_still_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            job_id = store.enqueue({"type": "magnet", "url": "magnet:?x"}, tmp)
            with self.assertRaises(TypeError):
                store.patch_meta(job_id, files=[object()])
            store.close()


class FakeQBitServer:
    """In-memory qBittorrent Web API double (category-aware)."""

    def __init__(self):
        self.torrents = {}  # hash -> dict (incl. category)
        self.calls = []

    def transport(self, client):
        orig = client._request

        def fake(path, data=None, files=None):
            self.calls.append((path, data))
            if path == "/auth/login":
                return b"Ok."
            if path == "/app/version":
                return b"v5.3.2"
            if path == "/torrents/categories":
                return json.dumps({"pulse": {"name": "pulse"}}).encode()
            if path.startswith("/torrents/info"):
                cat = path.split("category=")[-1]
                return json.dumps([t for t in self.torrents.values()
                                   if t["category"] == cat]).encode()
            if path.startswith("/torrents/files"):
                h = path.split("hash=")[-1]
                return json.dumps(self.torrents[h].get("_files", [])).encode()
            if path == "/torrents/add":
                from pulse.qbittorrent import magnet_infohash, torrent_infohash
                if files:
                    h = torrent_infohash(files["torrents"][1])
                else:
                    h = magnet_infohash(data["urls"])
                self.torrents[h] = {
                    "hash": h, "name": "Movie.2026.1080p.mkv",
                    "category": data["category"], "tags": data["tags"],
                    "save_path": data["savepath"], "progress": 0.5,
                    "size": 1000, "downloaded": 500, "dlspeed": 100,
                    "eta": 5, "num_seeds": 7, "num_leechs": 3,
                    "state": "downloading",
                    "_files": [{"name": "Movie.2026.1080p.mkv"}],
                }
                return b"Ok."
            if path in ("/torrents/pause", "/torrents/resume"):
                # qBittorrent 5.x removed these (404 live on 5.3.2)
                from pulse.qbittorrent import QBittorrentError
                raise QBittorrentError(
                    f"qBittorrent HTTP 404 on {path}: Not Found")
            if path in ("/torrents/stop", "/torrents/start"):
                t = self.torrents[data["hashes"]]
                t["state"] = "stoppedDL" if "stop" in path else "downloading"
                return b""
            if path == "/torrents/recheck":
                t = self.torrents[data["hashes"]]
                if t["state"] in ("error", "missingFiles"):
                    t["state"] = "stoppedDL"
                return b""
            if path == "/torrents/delete":
                self.torrents.pop(data["hashes"], None)
                return b""
            if path == "/torrents/createCategory":
                return b""
            raise AssertionError(f"unexpected {path}")
        client._request = fake
        return client


class Test260QBittorrent(unittest.TestCase):
    HASH = "a" * 40
    MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Movie"

    def _client(self, server):
        from pulse.qbittorrent import QBittorrent
        return server.transport(QBittorrent("http://qbit:8080", "u", "p"))

    def test_magnet_infohash_forms(self):
        from pulse.qbittorrent import magnet_infohash
        self.assertEqual(magnet_infohash(self.MAGNET), self.HASH)
        self.assertIsNone(magnet_infohash("magnet:?dn=x"))

    def test_add_pause_resume_delete_pulse_category(self):
        server = FakeQBitServer()
        client = self._client(server)
        h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 42)
        self.assertEqual(h, self.HASH)
        t = client.get(h)
        self.assertEqual(t["category"], "pulse")
        self.assertEqual(t["tags"], "pulse-job-42")
        self.assertEqual(t["save_path"], "/pulse-library/movies")
        client.pause(h)
        self.assertEqual(server.torrents[h]["state"], "stoppedDL")
        client.resume(h)
        self.assertEqual(server.torrents[h]["state"], "downloading")
        client.delete(h, delete_files=True)
        self.assertNotIn(h, server.torrents)

    def test_isolation_non_pulse_never_touched(self):
        from pulse.qbittorrent import QBittorrentError
        server = FakeQBitServer()
        user_hash = "b" * 40
        server.torrents[user_hash] = {
            "hash": user_hash, "name": "Users Gdrive Torrent",
            "category": "", "state": "uploading", "_files": []}
        client = self._client(server)
        self.assertIsNone(client.get(user_hash))
        self.assertEqual(client.list_pulse(), [])
        for action in (client.pause, client.resume, client.delete):
            with self.assertRaises(QBittorrentError):
                action(user_hash)
        self.assertIn(user_hash, server.torrents)
        self.assertEqual(server.torrents[user_hash]["state"], "uploading")

    def test_engine_toggle_fallback(self):
        from pulse.qbittorrent import engine_from_env
        self.assertEqual(engine_from_env({}), "aria2")
        self.assertEqual(engine_from_env(
            {"TORRENT_ENGINE": "qbittorrent"}), "aria2")  # no URL
        self.assertEqual(engine_from_env(
            {"TORRENT_ENGINE": "qbittorrent",
             "QBIT_URL": "http://x:8080"}), "qbittorrent")
        self.assertEqual(engine_from_env(
            {"TORRENT_ENGINE": "aria2",
             "QBIT_URL": "http://x:8080"}), "aria2")

    def test_cleanup_cancelled_qbit_job(self):
        from pulse.downloaders import cleanup_cancelled_job
        server = FakeQBitServer()
        client = self._client(server)
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "Movie.2026.1080p.mkv"
            partial.write_bytes(b"x" * 10)
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 7)
            removed = cleanup_cancelled_job(
                None, tmp, {"qbit_hash": h, "type": "magnet"}, qbit=client)
            self.assertNotIn(h, server.torrents)
            self.assertFalse(partial.exists())
            self.assertGreaterEqual(removed, 1)

    def test_watch_complete_renames_and_deletes(self):
        import asyncio
        from pulse.downloaders import JobContext, _watch_qbittorrent
        server = FakeQBitServer()
        client = self._client(server)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            (dest / "Movie.2026.1080p.mkv").write_bytes(b"x" * 1000)
            store = JobStore(Path(tmp) / "jobs.db")
            job_id = store.enqueue(
                {"type": "magnet", "url": self.MAGNET}, str(dest))
            store.start_pending(job_id, {"type": "magnet"})
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", job_id)
            server.torrents[h].update(progress=1.0, state="uploading",
                                      downloaded=1000)
            edits = []

            async def reply(event, text):
                return object()

            async def edit(msg, text, force=False):
                edits.append(text)

            settings = Settings(data_dir=Path(tmp),
                                library_root=Path(tmp))
            ctx = JobContext(
                job_id=job_id, event=None, dest=str(dest),
                meta={"type": "magnet", "url": self.MAGNET},
                settings=settings, store=store, aria=None, tg=None,
                active={job_id: {}}, reply=reply, edit=edit,
                env={"TORRENT_ENGINE": "qbittorrent",
                     "QBIT_URL": "http://qbit:8080"}, qbit=client)
            asyncio.run(_watch_qbittorrent(ctx, object(), h))
            self.assertNotIn(h, server.torrents)  # deleted, no seeding
            self.assertEqual(store.get_state(job_id), "done")
            renamed = list(dest.rglob("*.mkv"))
            self.assertEqual(len(renamed), 1)
            self.assertIn("Movie (2026)", str(renamed[0]))
            store.close()

    def test_restart_reattach_no_duplicate_add(self):
        import asyncio
        from pulse.downloaders import JobContext, _qbit_magnet
        server = FakeQBitServer()
        client = self._client(server)
        h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 9)
        server.torrents[h].update(progress=1.0, state="pausedUP",
                                  downloaded=1000)
        adds_before = sum(1 for p, _ in server.calls if p == "/torrents/add")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            (dest / "Movie.2026.1080p.mkv").write_bytes(b"x" * 1000)
            store = JobStore(Path(tmp) / "jobs.db")
            job_id = store.enqueue(
                {"type": "magnet", "url": self.MAGNET, "qbit_hash": h},
                str(dest))
            store.start_pending(job_id, {"type": "magnet", "qbit_hash": h})

            async def reply(event, text):
                return object()

            async def edit(msg, text, force=False):
                pass

            ctx = JobContext(
                job_id=job_id, event=None, dest=str(dest),
                meta={"type": "magnet", "url": self.MAGNET, "qbit_hash": h},
                settings=Settings(data_dir=Path(tmp), library_root=Path(tmp)),
                store=store, aria=None, tg=None, active={job_id: {}},
                reply=reply, edit=edit,
                env={"TORRENT_ENGINE": "qbittorrent",
                     "QBIT_URL": "http://qbit:8080"}, qbit=client)
            asyncio.run(_qbit_magnet(ctx, object()))
            adds_after = sum(1 for p, _ in server.calls
                             if p == "/torrents/add")
            self.assertEqual(adds_before, adds_after)  # re-attached
            self.assertEqual(store.get_state(job_id), "done")
            store.close()


class Test261CancelRefresh(unittest.TestCase):
    """2.6.1: cancel cleanup refreshes Jellyfin (ghost entries)."""

    ENV = {"JELLYFIN_URL": "http://jf:8096", "JELLYFIN_KEY": "k"}

    def setUp(self):
        import pulse.downloaders as dl
        dl._last_cancel_refresh = 0.0

    def test_cancel_cleanup_refreshes_once_debounced(self):
        from pulse import downloaders as dl
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "Movie.2026.mkv"
            partial.write_bytes(b"x" * 10)
            meta = {"type": "magnet", "gid": "abc",
                    "files": [str(partial)]}
            with mock.patch.object(
                    dl.jellyfin_mod, "refresh_library",
                    return_value=True) as refresh:
                removed = dl.cleanup_cancelled_job(
                    None, tmp, meta, env=self.ENV)
                # Watcher + bot fallback + panel all clean the same
                # job: still exactly one refresh inside the window.
                dl.cleanup_cancelled_job(None, tmp, meta, env=self.ENV)
                dl.refresh_jellyfin_after_cancel(self.ENV)
            self.assertEqual(removed, 1)
            self.assertFalse(partial.exists())
            refresh.assert_called_once_with("http://jf:8096", "k")

    def test_no_env_no_refresh_and_refresh_failure_is_safe(self):
        from pulse import downloaders as dl
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "Movie.2026.mkv.part"
            partial.write_bytes(b"x")
            meta = {"type": "file", "name": "Movie.2026.mkv"}
            with mock.patch.object(
                    dl.jellyfin_mod, "refresh_library") as refresh:
                dl.cleanup_cancelled_job(None, tmp, meta)  # no env
            refresh.assert_not_called()
            partial.write_bytes(b"x")
            with mock.patch.object(
                    dl.jellyfin_mod, "refresh_library",
                    side_effect=RuntimeError("jf down")):
                # Must not raise: cancel still completes.
                removed = dl.cleanup_cancelled_job(
                    None, tmp, meta, env=self.ENV)
            self.assertGreaterEqual(removed, 1)
            self.assertFalse(partial.exists())

    def test_shutdown_cancel_does_not_refresh(self):
        # Watcher cancelled without user flag = shutdown/restart:
        # partials kept for resume, no refresh, no deletion.
        import asyncio
        from types import SimpleNamespace

        from pulse import downloaders as dl
        from pulse.downloaders import magnet_dl

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "movies"
                dest.mkdir()
                partial = dest / "Movie.2024.mkv"
                partial.write_bytes(b"x" * 100)
                dl_obj = SimpleNamespace(
                    gid="abc", has_failed=False, is_removed=False,
                    is_complete=False, is_metadata=False,
                    followed_by_ids=[], total_length=10000,
                    completed_length=100, download_speed=0,
                    name="Movie.2024.mkv",
                    files=[SimpleNamespace(path=str(partial))],
                    error_message="")

                class FakeAria:
                    def get(self, gid):
                        return dl_obj

                    def add_magnet(self, url, d):
                        return dl_obj

                    def pause(self, gid):
                        pass

                    def resume(self, gid):
                        pass

                store = SimpleNamespace(
                    get_state=lambda j: "running",
                    patch_meta=lambda *a, **k: None,
                    set_state=lambda *a, **k: None)
                active = {1: {"paused": False, "cancelled": False,
                              "gid": "abc"}}
                settings = Settings(data_dir=Path(tmp),
                                    library_root=Path(tmp))

                async def reply(event, text):
                    return object()

                async def edit(msg, text, force=False):
                    pass

                ctx = dl.JobContext(
                    job_id=1, event=None, dest=str(dest),
                    meta={"type": "magnet", "url": "magnet:?x",
                          "gid": "abc"},
                    settings=settings, store=store, aria=FakeAria(),
                    tg=None, active=active, reply=reply, edit=edit,
                    env=dict(self.ENV))
                with mock.patch.object(
                        dl.jellyfin_mod, "refresh_library") as refresh:
                    task = asyncio.create_task(magnet_dl(ctx))
                    await asyncio.sleep(0.3)
                    task.cancel()  # shutdown: no user-cancel flag
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                refresh.assert_not_called()
                self.assertTrue(partial.exists())

        asyncio.run(run())


class Test261HybridHash(unittest.TestCase):
    def test_get_matches_v1_infohash_of_hybrid_torrent(self):
        from pulse.qbittorrent import QBittorrent
        client = QBittorrent("http://qbit:8080")
        hybrid = {"hash": "9021da46c25d9f80564af374d913ec5f23e60859",
                  "infohash_v1": "da8bd3bae03d37c07506db8f98ce15063c4b40c1",
                  "infohash_v2": "9021da46c25d9f80564af374d913ec5f23e608597e145e8fc3132490b69bd8ef",
                  "category": "pulse", "name": "Hail Mary"}
        with mock.patch.object(client, "list_pulse",
                               return_value=[hybrid]):
            self.assertIs(
                client.get("da8bd3bae03d37c07506db8f98ce15063c4b40c1"),
                hybrid)
            self.assertEqual(
                client._resolved(
                    "da8bd3bae03d37c07506db8f98ce15063c4b40c1"),
                hybrid["hash"])
            self.assertIsNone(client.get("0" * 40))


class Test261Add409Adopt(unittest.TestCase):
    MAGNET = ("magnet:?xt=urn:btih:da8bd3bae03d37c07506db8f98ce15063c4b40c1"
              "&xt=urn:btmh:12209021da46c25d9f80564af374d913ec5f23e60859")

    def test_add_409_adopts_existing_pulse_torrent(self):
        from pulse.qbittorrent import QBittorrent, QBittorrentError
        client = QBittorrent("http://qbit:8080")
        with mock.patch.object(client, "ensure_category"), \
                mock.patch.object(
                    client, "_add_magnet",
                    side_effect=QBittorrentError(
                        "qBittorrent HTTP 409 on /torrents/add: Conflict")):
            self.assertEqual(
                client.add_magnet(self.MAGNET, "/pulse-library/movies", 31),
                "da8bd3bae03d37c07506db8f98ce15063c4b40c1")

    def test_non_pulse_torrent_never_matched_or_touched(self):
        from pulse.qbittorrent import QBittorrent, QBittorrentError
        client = QBittorrent("http://qbit:8080")
        # list_pulse only returns category=pulse, so a same-hash
        # torrent in the user's own category is invisible/refused.
        with mock.patch.object(client, "list_pulse", return_value=[]):
            self.assertIsNone(client.get(
                "da8bd3bae03d37c07506db8f98ce15063c4b40c1"))
            with self.assertRaises(QBittorrentError):
                client.delete(
                    "da8bd3bae03d37c07506db8f98ce15063c4b40c1",
                    delete_files=True)


class Test262QbitTempPathAndPersistentCards(unittest.TestCase):
    HASH = "c" * 40
    MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Movie"

    def _ctx(self, tmp, client, dest, deletes):
        from pulse.downloaders import JobContext
        store = JobStore(Path(tmp) / "jobs.db")
        job_id = store.enqueue({"type": "magnet", "url": self.MAGNET}, str(dest))
        store.start_pending(job_id, {"type": "magnet"})
        async def reply(e, t): return object()
        async def edit(m, t, force=False): pass
        ctx = JobContext(job_id=job_id, event=None, dest=str(dest),
            meta={"type": "magnet", "url": self.MAGNET},
            settings=Settings(data_dir=Path(tmp), library_root=Path(tmp)),
            store=store, aria=None, tg=None, active={job_id: {}},
            reply=reply, edit=edit, delete_later=lambda m, d: deletes.append(d),
            env={"TORRENT_ENGINE": "qbittorrent", "QBIT_URL": "http://q:8080",
                 "QBIT_DOWNLOADS_ROOT": str(Path(tmp) / "qdl")}, qbit=client)
        return ctx, store, job_id

    def test_complete_in_temp_path_renamed_not_done_empty(self):
        import asyncio
        from pulse.downloaders import _watch_qbittorrent
        from pulse.qbittorrent import QBittorrent
        server = FakeQBitServer(); client = server.transport(QBittorrent("http://q:8080", "u", "p"))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"; dest.mkdir()
            inc = Path(tmp) / "qdl" / "incomplete"; inc.mkdir(parents=True)
            (inc / "Movie.2026.1080p.mkv").write_bytes(b"x" * 1000)
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 1)
            server.torrents[h].update(progress=1.0, state="uploading", downloaded=1000,
                content_path="/downloads/incomplete/Movie.2026.1080p.mkv",
                download_path="/downloads/incomplete", save_path="/pulse-library/movies")
            deletes = []
            ctx, store, job_id = self._ctx(tmp, client, dest, deletes)
            asyncio.run(_watch_qbittorrent(ctx, object(), h))
            self.assertEqual(store.get_state(job_id), "done")
            self.assertTrue(list(dest.rglob("Movie (2026).mkv")))
            self.assertEqual(deletes, [])  # Complete card persistent
            store.close()

    def test_missing_files_not_done_and_torrent_kept(self):
        import asyncio
        from pulse.downloaders import _watch_qbittorrent
        from pulse.qbittorrent import QBittorrent
        server = FakeQBitServer(); client = server.transport(QBittorrent("http://q:8080", "u", "p"))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"; dest.mkdir()
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 1)
            server.torrents[h].update(progress=1.0, state="uploading", downloaded=1000,
                content_path="/downloads/incomplete/Movie.2026.1080p.mkv")
            ctx, store, job_id = self._ctx(tmp, client, dest, [])
            with self.assertRaises(RuntimeError):
                asyncio.run(_watch_qbittorrent(ctx, object(), h))
            self.assertNotEqual(store.get_state(job_id), "done")
            self.assertIn(h, server.torrents)
            store.close()

    def test_moving_state_waits(self):
        import asyncio
        from pulse.downloaders import _watch_qbittorrent
        from pulse.qbittorrent import QBittorrent
        server = FakeQBitServer(); client = server.transport(QBittorrent("http://q:8080", "u", "p"))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"; dest.mkdir()
            (dest / "Movie.2026.1080p.mkv").write_bytes(b"x" * 1000)
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 1)
            server.torrents[h].update(progress=1.0, state="moving", downloaded=1000)
            orig_get = client.get; calls = {"n": 0}
            def get(hh):
                calls["n"] += 1
                if calls["n"] >= 2:
                    server.torrents[h]["state"] = "uploading"
                return orig_get(hh)
            client.get = get
            ctx, store, job_id = self._ctx(tmp, client, dest, [])
            asyncio.run(_watch_qbittorrent(ctx, object(), h))
            self.assertEqual(store.get_state(job_id), "done")
            store.close()


class Test270PanelCard(unittest.TestCase):
    def test_render_multiple_retry_and_persistent_final(self):
        from pulse.panel_card import panel_text, panel_keyboard, action_keyboard
        from pulse.format import card
        jobs = {
            1: {"text": card("🧲", "Torrent", 1, ["📄 `Hail Mary (2026)`", "📈 **50%** · `1 MB/s`", "🟢 **9** peers"]),
                "name": "Hail Mary (2026)", "final": False},
            2: {"text": card("🔁", "Retrying 2/3", 2, ["⚠️ `boom`"]),
                "name": "Cosmic Samson (2026)", "final": False},
            3: {"text": card("✅", "Complete", 3, ["📄 `Done (2026)`"]),
                "name": "Done (2026)", "final": True},
        }
        text = panel_text(jobs)
        self.assertIn("Hail Mary", text); self.assertIn("Retrying 2/3", text)
        self.assertIn("Complete", text); self.assertIn("9", text)
        kb = panel_keyboard(jobs)
        labels = [r[0]["text"] for r in kb["inline_keyboard"]]
        self.assertTrue(any("Hail Mary" in x for x in labels))
        self.assertFalse(any("Done" in x for x in labels))
        self.assertEqual(kb["inline_keyboard"][0][0]["callback_data"], "pulse:job:1")
        act = action_keyboard(1, paused=False)
        datas = [b["callback_data"] for r in act["inline_keyboard"] for b in r]
        self.assertEqual(datas, ["pulse:pause:1", "pulse:cancel:1", "pulse:back:0"])

    def test_callback_job_then_pause_routing(self):
        import asyncio
        from pulse.bot import BotService
        svc = BotService.__new__(BotService)
        svc.owner_id = 7; svc.channel_ids = [-100]; svc.active = {5: {"paused": False}}
        svc._panel_jobs = {5: {"text": "x", "name": "Movie", "final": False}}
        svc._panel_msg = None; svc._panel_action_job = None
        svc._cards = {}; svc.queue = []
        calls = []
        async def fake_api(method, payload): calls.append(method); return {}
        async def fake_render(force=False): calls.append(f"render:{svc._panel_action_job}")
        async def fake_control(event, action, job_id, quiet=False): calls.append(f"{action}:{job_id}")
        svc._bot_api = fake_api; svc._render_panel = fake_render; svc._control_one = fake_control
        q = lambda data: {"id": "1", "from": {"id": 7}, "data": data,
                          "message": {"message_id": 9, "chat": {"id": -100}, "text": "panel"}}
        asyncio.run(svc._on_bot_callback(q("pulse:job:5")))
        self.assertEqual(svc._panel_action_job, 5)
        asyncio.run(svc._on_bot_callback(q("pulse:pause:5")))
        self.assertIn("pause:5", calls)
        # non-owner refused
        calls.clear()
        asyncio.run(svc._on_bot_callback({"id": "2", "from": {"id": 99},
            "data": "pulse:cancel:5", "message": {}}))
        self.assertNotIn("cancel:5", calls)


class Test271QBit5x(unittest.TestCase):
    HASH = "c" * 40
    MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=www.1TamilMV.de_-_Movie_[2026]"

    def _client(self, server):
        from pulse.qbittorrent import QBittorrent
        return server.transport(QBittorrent("http://qbit:8080", "u", "p"))

    def test_stop_start_used_old_endpoints_404(self):
        server = FakeQBitServer()
        client = self._client(server)
        h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 32)
        client.pause(h); client.resume(h)
        paths = [p for p, _ in server.calls]
        self.assertIn("/torrents/stop", paths)
        self.assertIn("/torrents/start", paths)
        self.assertNotIn("/torrents/pause", paths)

    def test_fallback_to_pause_resume_on_4x(self):
        from pulse.qbittorrent import QBittorrentError
        server = FakeQBitServer()
        client = self._client(server)
        h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 32)
        orig = client._request
        def fake(path, data=None, files=None):
            if path in ("/torrents/stop", "/torrents/start"):
                raise QBittorrentError(f"qBittorrent HTTP 404 on {path}")
            if path in ("/torrents/pause", "/torrents/resume"):
                server.torrents[data["hashes"]]["state"] = (
                    "pausedDL" if "pause" in path else "downloading")
                return b""
            return orig(path, data, files)
        client._request = fake
        client.pause(h)
        self.assertEqual(server.torrents[h]["state"], "pausedDL")
        client.resume(h)
        self.assertEqual(server.torrents[h]["state"], "downloading")

    def test_error_state_recheck_start_recovers(self):
        import asyncio
        from pulse.downloaders import JobContext, _watch_qbittorrent
        server = FakeQBitServer()
        client = self._client(server)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"; dest.mkdir()
            h = client.add_magnet(self.MAGNET, "/pulse-library/movies", 33)
            server.torrents[h]["state"] = "error"
            server.torrents[h]["progress"] = 1.0
            (dest / "Movie.2026.1080p.mkv").write_bytes(b"x" * 100)
            store = JobStore(Path(tmp) / "jobs.db")
            jid = store.enqueue({"type": "magnet", "url": self.MAGNET}, str(dest))
            store.start_pending(jid, {"type": "magnet"})
            edits = []
            async def reply(event, text): edits.append(text); return object()
            async def edit(msg, text, force=False): edits.append(text)
            ctx = JobContext(job_id=jid, event=None, dest=str(dest),
                             meta={"type": "magnet", "url": self.MAGNET},
                             settings=Settings(data_dir=Path(tmp),
                                               library_root=Path(tmp)),
                             store=store, aria=None, tg=None,
                             active={jid: {}},
                             reply=reply, edit=edit,
                             env={"TORRENT_ENGINE": "qbittorrent",
                                  "QBIT_URL": "http://qbit:8080"},
                             qbit=client)
            asyncio.run(_watch_qbittorrent(ctx, object(), h))
            self.assertEqual(store.get_state(jid), "done")
            paths = [p for p, _ in server.calls]
            self.assertIn("/torrents/recheck", paths)
            self.assertIn("/torrents/start", paths)
            store.close()

    def test_panel_plain_text_tamilmv_name(self):
        from pulse.bot import _plain
        from pulse.panel_card import panel_keyboard, panel_text
        name = "www.1TamilMV.de - Hail_Mary [2026] (DD+5.1 & AAC).mkv"
        jobs = {32: {"text": f"🧲 **Torrent** · `#32`\n  📄 `{name}`",
                     "name": name, "final": False}}
        text = _plain(panel_text(jobs))
        self.assertNotIn("**", text); self.assertNotIn("`", text)
        self.assertIn("Hail_Mary", text)
        kb = panel_keyboard(jobs)
        self.assertLessEqual(len(kb["inline_keyboard"][0][0]["text"]), 64)

    def test_ensure_dest_writable(self):
        from pulse.downloaders import _ensure_dest_writable
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            _ensure_dest_writable(str(dest))
            self.assertTrue(dest.is_dir())
            self.assertEqual(dest.stat().st_mode & 0o777, 0o777)


class Test272DeepSeekReview(unittest.TestCase):
    def test_scrypt_params_stored_and_legacy_verifies(self):
        stored = hash_password("hunter2")
        self.assertTrue(stored.startswith("scrypt$16384$8$1$"))
        self.assertTrue(verify_password("hunter2", stored))
        self.assertFalse(verify_password("wrong", stored))
        import hashlib as _h
        salt = bytes.fromhex("00" * 16)
        legacy = f"{salt.hex()}${_h.scrypt(b'hunter2', salt=salt, n=2**14, r=8, p=1).hex()}"
        self.assertTrue(verify_password("hunter2", legacy))
        self.assertFalse(verify_password("hunter2", "scrypt$999999999$8$1$00$00"))

    def test_purge_never_follows_symlink_out_of_dest(self):
        from pulse.rename import purge_torrent_leftovers
        with tempfile.TemporaryDirectory() as td:
            root, outside = Path(td) / "dest", Path(td) / "outside"
            root.mkdir(); outside.mkdir()
            victim = outside / "keep.torrent"; victim.write_text("x")
            (root / "linkdir").symlink_to(outside, target_is_directory=True)
            junk = root / "a.aria2"; junk.write_text("x")
            purge_torrent_leftovers(root)
            self.assertTrue(victim.exists())
            self.assertFalse(junk.exists())

    def test_semver_compare(self):
        from pulse.updates import _parse_version
        self.assertGreater(_parse_version("v2.10.0"), _parse_version("2.9.0"))
        self.assertLess(_parse_version("2.7.0-rc1"), _parse_version("2.7.0"))
        self.assertGreater(_parse_version("2.7.0"), _parse_version("2.7.0-rc.2"))

    def test_command_grammar_edges(self):
        p = parse_message("/p /anime /movies https://example.com/a.mkv")
        self.assertEqual((p.kind, p.folder, p.priority), ("download", "anime", True))
        p = parse_message("https://example.com/a.mkv /p")
        self.assertEqual((p.kind, p.priority), ("download", False))
        self.assertEqual(parse_message("/p").kind, "ignore")
        self.assertEqual(parse_message("/foo").kind, "ignore")
        self.assertEqual(parse_message("/ANIME https://example.com/a.mkv").folder, "anime")

    def test_log_rotation(self):
        from pulse.config import rotate_log
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "bot.log"; log.write_bytes(b"x" * 100)
            rotate_log(log, max_bytes=50)
            self.assertFalse(log.exists())
            self.assertTrue((Path(td) / "bot.log.1").exists())


class Test273GeminiReview(unittest.TestCase):
    def test_cancel_typo_does_not_cancel_latest(self):
        from pulse.commands import parse_message
        self.assertEqual(parse_message("cancel foo").kind, "ignore")
        self.assertEqual(parse_message("pause xyz").kind, "ignore")
        self.assertEqual(parse_message("cancel").target, "latest")
        self.assertEqual(parse_message("cancel 12").job_id, 12)

    def test_rename_already_clean_counts(self):
        import tempfile

        from pulse.rename import rename_media_files
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d) / "Movie (2024)"
            folder.mkdir()
            f = folder / "Movie (2024).mkv"
            f.write_bytes(b"x")
            self.assertEqual(rename_media_files([str(f)], d),
                             ["Movie (2024).mkv"])

    def test_mkvmeta_audio_sub_counters_separate(self):
        from pulse.mkvmeta import plan_track_titles
        tracks = [
            {"id": 0, "type": "video", "codec": "V", "properties": {}},
            {"id": 1, "type": "audio", "codec": "A1",
             "properties": {"language": "tam", "audio_channels": 6}},
            {"id": 2, "type": "audio", "codec": "A2",
             "properties": {"language": "tam", "audio_channels": 6}},
            {"id": 3, "type": "subtitles", "codec": "S",
             "properties": {"language": "tam"}},
            {"id": 4, "type": "subtitles", "codec": "S",
             "properties": {"language": "tam"}},
        ]
        plan = plan_track_titles(tracks, "Movie (2024)")
        self.assertEqual(plan[3], "Tamil")
        self.assertEqual(plan[4], "Tamil 2")

    def test_verify_password_tampered_params_fail_closed(self):
        from pulse.auth import verify_password
        # n within bounds but not a power of two: scrypt raises.
        stored = "scrypt$10000$8$1$" + "00" * 16 + "$" + "ab" * 32
        self.assertFalse(verify_password("x", stored))

    def test_qbit_add_torrent_file_409_adopts(self):
        import tempfile
        from unittest import mock

        from pulse.qbittorrent import QBittorrent, QBittorrentError
        client = QBittorrent("http://q:8080", "u", "p")
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / "a.torrent"
            f.write_bytes(b"d4:infodee")
            with mock.patch.object(client, "ensure_category"), \
                    mock.patch.object(
                        client, "_call",
                        side_effect=QBittorrentError(
                            "qBittorrent HTTP 409 on /torrents/add")):
                # No raise: existing torrent adopted.
                self.assertIsInstance(
                    client.add_torrent_file(f, "/pulse-library/movies", 1),
                    str)

    def test_config_env_keys_include_qbit_downloads_root(self):
        from pulse.config import ENV_KEYS
        self.assertIn("QBIT_DOWNLOADS_ROOT", ENV_KEYS)

    def test_delete_later_never_deletes_panel(self):
        from pulse.bot import BotService
        svc = BotService.__new__(BotService)
        svc._panel_msg = object()
        # Would schedule a task if not guarded; no running loop here.
        svc._delete_later(svc._panel_msg, 10)


class Test273Staging(unittest.TestCase):
    def _ctx(self, tmp, job_id=7):
        from types import SimpleNamespace

        from pulse.downloaders import JobContext
        dest = pathlib.Path(tmp) / "movies"
        dest.mkdir(parents=True, exist_ok=True)
        store = SimpleNamespace(patch_meta=lambda *a, **k: None,
                                get=lambda i: None,
                                get_state=lambda i: "running")
        return JobContext(
            job_id=job_id, event=None, dest=str(dest), meta={},
            settings=SimpleNamespace(library_root=pathlib.Path(tmp),
                                     data_dir=pathlib.Path(tmp),
                                     ui_secs=10**12),
            store=store, aria=None, tg=None, active={},
            reply=None, edit=None), dest

    def test_partial_in_staging_not_library_and_finalize_moves_clean(self):
        import tempfile

        from pulse.downloaders import finalize_to_library
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            staging = ctx.ensure_staging()
            self.assertIn(".pulse-staging", staging.parts)
            self.assertFalse(staging.is_relative_to(dest))
            ugly = staging / "www.1TamilMV.de - Hail Mary (2026) Tamil HDRip 1080p.mkv"
            ugly.write_bytes(b"x")
            self.assertEqual(list(dest.iterdir()), [])  # nothing scanned
            renamed = finalize_to_library(ctx, [str(ugly)])
            self.assertEqual(renamed, ["Hail Mary (2026).mkv"])
            self.assertTrue(
                (dest / "Hail Mary (2026)" / "Hail Mary (2026).mkv").exists())
            self.assertFalse(staging.exists())

    def test_finalize_legacy_file_in_dest(self):
        import tempfile

        from pulse.downloaders import finalize_to_library
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            ugly = dest / "www.1TamilMV.de - Cosmic Samson (2026) HDRip.mkv"
            ugly.write_bytes(b"x")
            renamed = finalize_to_library(ctx, [str(ugly)], False)
            self.assertEqual(renamed, ["Cosmic Samson (2026).mkv"])
            self.assertTrue((dest / "Cosmic Samson (2026)"
                             / "Cosmic Samson (2026).mkv").exists())
            self.assertFalse(ugly.exists())

    def test_cancel_cleanup_removes_staging(self):
        import tempfile

        from pulse.downloaders import cleanup_cancelled_job
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            staging = ctx.ensure_staging()
            (staging / "partial.mkv").write_bytes(b"x")
            cleanup_cancelled_job(None, str(dest),
                                  {"staging": str(staging)})
            self.assertFalse(staging.exists())


class Test280UpgradePack(unittest.TestCase):
    def test_retry_clear_prune(self):
        from pulse.jobs import JobStore
        with tempfile.TemporaryDirectory() as td:
            store = JobStore(Path(td) / "jobs.db")
            ids = []
            for i in range(6):
                jid = store.enqueue(
                    {"type": "http", "url": f"https://e/{i}.mkv"}, td)
                ids.append(jid)
            store.set_state(ids[0], "done")
            store.set_state(ids[1], "failed")
            store.patch_meta(ids[1], paused=True, progress=42)
            store.set_state(ids[2], "cancelled")
            # retry: failed/cancelled only, paused+progress cleared
            self.assertTrue(store.retry_job(ids[1]))
            job = store.get(ids[1])
            self.assertEqual(job["state"], "pending")
            self.assertFalse(job["meta"]["paused"])
            self.assertEqual(job["meta"]["progress"], 0)
            self.assertFalse(store.retry_job(ids[0]))   # done
            self.assertFalse(store.retry_job(ids[3]))   # pending
            # prune keeps newest finished, never active
            store.set_state(ids[3], "done")
            store.set_state(ids[4], "failed")
            self.assertEqual(store.prune_old(keep=2), 2)
            states = {j["id"]: j["state"] for j in store.recent(20)}
            self.assertEqual(states[ids[5]], "pending")
            self.assertEqual(states[ids[1]], "pending")
            # clear_finished removes the rest of the finished
            self.assertEqual(store.clear_finished(), 2)
            self.assertEqual(
                {j["state"] for j in store.recent(20)}, {"pending"})
            store.close()

    def test_check_disk_size_aware_and_stall_timeout(self):
        from unittest.mock import patch

        from pulse.downloaders import check_disk, stall_timeout_secs
        usage = type("U", (), {"free": 10 * 1024**3})()
        with tempfile.TemporaryDirectory() as td, \
                patch("pulse.downloaders.shutil.disk_usage",
                      return_value=usage):
            check_disk(td, 5)                      # reserve only: ok
            check_disk(td, 5, needed_bytes=4 * 1024**3)  # fits
            with self.assertRaises(RuntimeError):
                check_disk(td, 5, needed_bytes=6 * 1024**3)
        self.assertEqual(stall_timeout_secs({}), 1800)
        self.assertEqual(stall_timeout_secs(
            {"STALL_TIMEOUT_MINS": "0"}), 0)
        self.assertEqual(stall_timeout_secs(
            {"STALL_TIMEOUT_MINS": "junk"}), 1800)

    def test_sample_skipped_only_with_feature_and_subs_rescued(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = root / "Movie.2024.1080p"
            (rel / "Subs").mkdir(parents=True)
            feature = rel / "Movie.2024.1080p.WEB-DL.mkv"
            feature.write_bytes(b"x" * 10)
            sample = rel / "sample.mkv"
            sample.write_bytes(b"x" * 10)
            (rel / "Subs" / "2_English.srt").write_text("hi")
            (rel / "Subs" / "Tamil.srt").write_text("hi")
            renamed = rename_media_files(
                [str(feature), str(sample)], root)
            self.assertEqual(renamed, ["Movie (2024).mkv"])
            self.assertFalse(sample.exists())
            out = root / "Movie (2024)"
            self.assertTrue((out / "Movie (2024).mkv").exists())
            self.assertTrue((out / "Movie (2024).English.srt").exists())
            self.assertTrue((out / "Movie (2024).Tamil.srt").exists())
        # Lone sample is the user's file: kept.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lone = root / "Sample.mkv"
            lone.write_bytes(b"x" * 10)
            renamed = rename_media_files([str(lone)], root)
            self.assertEqual(len(renamed), 1)  # kept, not deleted
            self.assertTrue((root / renamed[0]).exists())

    def test_ensure_dest_writable_uid_gid(self):
        from unittest.mock import patch

        from pulse.downloaders import _ensure_dest_writable
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "staging"
            with patch("pulse.downloaders.os.chown") as chown:
                _ensure_dest_writable(
                    str(dest), {"QBIT_UID": "1000", "QBIT_GID": "1000"})
            chown.assert_called_once()
            self.assertEqual(dest.stat().st_mode & 0o777, 0o775)

    def test_bot_process_explicit_stop_and_reload_guard(self):
        from pulse.config import Settings
        from pulse.web import BotProcess
        with tempfile.TemporaryDirectory() as td:
            bot = BotProcess(Settings(data_dir=Path(td) / "data",
                                      library_root=Path(td) / "lib"))
            self.assertFalse(bot.explicitly_stopped)
            self.assertEqual(bot.stop(), "already stopped")
            self.assertTrue(bot.explicitly_stopped)  # watchdog stands down
            bot.reload_config()  # not running: no-op, no raise

class Test281ReviewerFixes(unittest.TestCase):
    def _ctx(self, tmp, job_id=9):
        return Test273Staging()._ctx(tmp, job_id)

    def test_finalize_collision_increments_past_two(self):
        import tempfile
        from pulse.downloaders import finalize_to_library
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            folder = dest / "Hail Mary (2026)"; folder.mkdir(parents=True)
            (folder / "Hail Mary (2026).mkv").write_bytes(b"a")
            (folder / "Hail Mary (2026) (2).mkv").write_bytes(b"b")
            staging = ctx.ensure_staging()
            ugly = staging / "Hail Mary (2026).mkv"; ugly.write_bytes(b"c")
            finalize_to_library(ctx, [str(ugly)])
            self.assertEqual((folder / "Hail Mary (2026) (2).mkv").read_bytes(), b"b")
            self.assertEqual((folder / "Hail Mary (2026) (3).mkv").read_bytes(), b"c")

    def test_finalize_preserves_subs_subpath_for_rescue(self):
        import tempfile
        from pulse.downloaders import finalize_to_library
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            temp = pathlib.Path(tmp) / "incomplete" / "rel"
            (temp / "Subs").mkdir(parents=True)
            movie = temp / "Hail Mary (2026).mkv"; movie.write_bytes(b"x")
            sub = temp / "Subs" / "2_English.srt"; sub.write_text("hi")
            sub2 = temp / "Subs" / "3_English.srt"; sub2.write_text("sdh")
            finalize_to_library(ctx, [str(movie), str(sub), str(sub2)])
            out = dest / "Hail Mary (2026)"
            self.assertTrue((out / "Hail Mary (2026).English.srt").exists())
            self.assertTrue((out / "Hail Mary (2026).English.3.srt").exists()
                            or (out / "Hail Mary (2026).English.2.srt").exists())

    def test_env_keys_include_stall_and_qbit_ids(self):
        from pulse.config import ENV_KEYS
        for k in ("STALL_TIMEOUT_MINS", "QBIT_UID", "QBIT_GID"):
            self.assertIn(k, ENV_KEYS)

    def test_bot_process_running_closes_log_handle(self):
        import tempfile
        from pulse.config import Settings
        from pulse.web import BotProcess
        with tempfile.TemporaryDirectory() as td:
            bot = BotProcess(Settings(data_dir=pathlib.Path(td) / "d",
                                      library_root=pathlib.Path(td) / "l"))
            handle = open(pathlib.Path(td) / "x.log", "ab")
            bot._log_handle = handle
            self.assertFalse(bot.running())
            self.assertTrue(handle.closed)
            self.assertIsNone(bot._log_handle)

    def test_app_js_renders_qbit_and_clears_secrets(self):
        js = (pathlib.Path(__file__).resolve().parent.parent / "static" / "app.js").read_text()
        self.assertIn("s.qbit", js)
        self.assertIn('$("#jfKey").value = ""', js)
        self.assertIn('$("#tgHash").value = ""', js)

class Test282ReviewerFixes(unittest.IsolatedAsyncioTestCase):
    def _ctx(self, tmp, job_id=11):
        return Test273Staging()._ctx(tmp, job_id)

    def test_finalize_bare_file_moves_companion_subtitles(self):
        from pulse.downloaders import finalize_to_library
        with tempfile.TemporaryDirectory() as tmp:
            ctx, dest = self._ctx(tmp)
            staging = ctx.ensure_staging()
            movie = staging / "Inception.mkv"
            movie.write_bytes(b"x")
            sub = staging / "Inception.English.srt"
            sub.write_text("hi")
            other = staging / "Other.English.srt"
            other.write_text("no")
            renamed = finalize_to_library(ctx, [str(movie), str(sub)])
            self.assertEqual(renamed, ["Inception.mkv"])
            self.assertTrue((dest / "Inception.mkv").exists())
            self.assertTrue((dest / "Inception.English.srt").exists())
            self.assertFalse(staging.exists())

    async def test_file_dl_duplicate_episode_skip_cleans_staging(self):
        from types import SimpleNamespace

        from pulse.downloaders import JobContext, file_dl
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "series"
            ep = dest / "Show" / "Season 02" / "Show - S02E03.mkv"
            ep.parent.mkdir(parents=True)
            ep.write_bytes(b"0123456789")
            patches, states = [], []
            store = SimpleNamespace(
                patch_meta=lambda i, **k: patches.append(k),
                set_state=lambda i, st: states.append(st),
                get=lambda i: None)
            document = SimpleNamespace(
                size=10, id=1, access_hash=2,
                attributes=[SimpleNamespace(file_name="Show.S02E03.mkv")])
            event = SimpleNamespace(id=5, document=document)
            async def reply(ev, text):
                return SimpleNamespace(id=9)
            ctx = JobContext(
                job_id=3, event=event, dest=str(dest), meta={},
                settings=SimpleNamespace(
                    library_root=pathlib.Path(tmp),
                    data_dir=pathlib.Path(tmp), ui_secs=10**12),
                store=store, aria=None, tg=None, active={},
                reply=reply, edit=None)
            await file_dl(ctx)
            self.assertEqual(states, ["done"])
            self.assertTrue(any(k.get("progress") == 100 for k in patches))
            self.assertFalse(ctx.staging_dir.exists())

    def test_app_js_qbit_buttons_and_hybrid_hashes(self):
        js = (pathlib.Path(__file__).resolve().parent.parent
              / "static" / "app.js").read_text()
        self.assertIn("q.hashes", js)
        self.assertIn("pulse-job-${j.id}", js)
        self.assertIn("qbitActions(q)", js)


class Test284ReviewerFixes(unittest.IsolatedAsyncioTestCase):
    def test_staging_cleanup_refuses_dotdot_escape(self):
        from pulse.downloaders import cleanup_cancelled_job
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            victim = Path(tmp) / "victim" / "job-1"
            victim.mkdir(parents=True)
            (victim / "keep.mkv").write_bytes(b"x")
            evil = str(Path(tmp) / ".pulse-staging" / ".." / "victim" / "job-1")
            cleanup_cancelled_job(None, str(dest), {"staging": evil})
            self.assertTrue((victim / "keep.mkv").exists())
            # Symlink inside staging pointing out is refused too.
            staging_root = Path(tmp) / ".pulse-staging" / "movies"
            staging_root.mkdir(parents=True)
            (staging_root / "job-2").symlink_to(
                victim, target_is_directory=True)
            cleanup_cancelled_job(
                None, str(dest), {"staging": str(staging_root / "job-2")})
            self.assertTrue((victim / "keep.mkv").exists())
            # Legit staging still cleaned.
            legit = staging_root / "job-3"
            legit.mkdir()
            (legit / "partial.mkv").write_bytes(b"x")
            cleanup_cancelled_job(None, str(dest), {"staging": str(legit)})
            self.assertFalse(legit.exists())

    def test_collision_free_long_stem_keeps_counter_and_caps(self):
        from pulse.rename import collision_free_path, truncate_filename
        with tempfile.TemporaryDirectory() as tmp:
            long_name = "A" * 240 + ".mkv"
            dst = Path(tmp) / long_name
            dst.write_bytes(b"a")
            cand = collision_free_path(dst)
            self.assertNotEqual(cand.name, dst.name)
            self.assertIn("(2)", cand.name)
            self.assertLessEqual(len(cand.name.encode()), 245)
            cand.write_bytes(b"b")
            cand3 = collision_free_path(dst)
            self.assertIn("(3)", cand3.name)
            cand3.write_bytes(b"c")
            # Cap: no infinite loop when every candidate exists.
            with self.assertRaises(FileExistsError):
                collision_free_path(dst, limit=4)
            # Same-second fallback names are unique.
            names = {truncate_filename("." * 300 + ".mkv")
                     for _ in range(5)}
            self.assertGreater(len(names), 1)

    def test_scrypt_weak_stored_params_rejected(self):
        import hashlib as _h
        salt = bytes.fromhex("00" * 16)
        weak = _h.scrypt(b"hunter2", salt=salt, n=2**10, r=8, p=1).hex()
        stored = f"scrypt$1024$8$1${salt.hex()}${weak}"
        self.assertFalse(verify_password("hunter2", stored))
        # Issued strength still verifies.
        self.assertTrue(verify_password("hunter2", hash_password("hunter2")))

    def test_finalize_cancel_requests_noop_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs.db")
            jid = store.enqueue({"type": "http", "url": "https://e/x"}, tmp)
            changes = store._db.total_changes
            self.assertEqual(store.finalize_cancel_requests(), 0)
            self.assertEqual(store._db.total_changes, changes)
            store.set_state(jid, "cancel-requested")
            self.assertEqual(store.finalize_cancel_requests({jid}), 0)
            self.assertEqual(store.finalize_cancel_requests(), 1)
            self.assertEqual(store.get_state(jid), "cancelled")

    async def test_panel_edit_transient_failure_retries_once(self):
        from pulse.bot import BotService
        svc = BotService.__new__(BotService)
        svc._panel_jobs = {}
        svc._panel_lock = __import__("asyncio").Lock()
        svc.bot_token = None
        calls = []
        class Msg:
            async def edit(self, text, parse_mode=None, buttons=None):
                calls.append(text)
                if len(calls) == 1:
                    raise RuntimeError("network blip")
        svc._panel_msg = Msg()
        with mock.patch("pulse.bot.asyncio.sleep",
                        new=mock.AsyncMock()) as sleep:
            await svc._render_panel(force=True)
        self.assertEqual(len(calls), 2)
        sleep.assert_awaited()

    async def test_file_dl_unknown_size_writes_no_sidecar(self):
        from types import SimpleNamespace

        from pulse.downloaders import JobContext, file_dl
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "movies"
            dest.mkdir()
            store = SimpleNamespace(
                patch_meta=lambda *a, **k: None,
                set_state=lambda *a, **k: None, get=lambda i: None,
                get_state=lambda i: "running")
            document = SimpleNamespace(
                size=0, id=1, access_hash=2,
                attributes=[SimpleNamespace(file_name="Movie.mkv")])
            event = SimpleNamespace(id=5, document=document)
            async def reply(ev, text):
                return SimpleNamespace(id=9)
            async def edit(*a, **k):
                return None
            class Tg:
                async def iter_download(self, doc, request_size=None):
                    yield b"x" * 100
                    raise __import__("asyncio").CancelledError()
            ctx = JobContext(
                job_id=4, event=event, dest=str(dest), meta={},
                settings=SimpleNamespace(
                    library_root=Path(tmp), data_dir=Path(tmp),
                    ui_secs=10**12, min_free_gb=0),
                store=store, aria=None, tg=Tg(), active={},
                reply=reply, edit=edit)
            with self.assertRaises(__import__("asyncio").CancelledError):
                await file_dl(ctx)
            staging = ctx.staging_dir
            self.assertTrue((staging / "Movie.mkv.part").exists())
            self.assertFalse((staging / "Movie.mkv.part.json").exists())

    def test_entrypoint_aria2_probe_and_secret_warn(self):
        script = (Path(__file__).resolve().parent.parent
                  / "entrypoint.sh").read_text()
        self.assertIn("aria2_rpc_up", script)
        self.assertIn("ARIA2_SECRET is short/placeholder", script)
        smb = (Path(__file__).resolve().parent.parent
               / "pulse" / "smb.py").read_text()
        self.assertNotIn("needs the samba package + SYS_ADMIN", smb)


if __name__ == "__main__":
    unittest.main()
