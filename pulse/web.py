"""FastAPI web panel: setup, Telegram login, downloads, SMB.

Endpoint paths are compatible with the original panel. Run with
``python -m pulse.web``. All mutating endpoints require the admin
session cookie; ``/healthz`` is the only unauthenticated API route
(it returns no data, for the container healthcheck).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from . import jellyfin as jellyfin_mod
from .aria2_client import Aria2
from .auth import SESSION_MAX_AGE, SessionSigner, WebConfig, hash_password, verify_password
from .commands import classify_url
from .config import (LIBRARY_FOLDERS, Settings,
                     load_panel_settings, rotate_log, secure_permissions)
from .downloaders import cleanup_cancelled_job
from .jobs import JobStore
from .netguard import ip_allowed
from .qbittorrent import client_from_env
from .smb import SmbManager, sanitise_name
from .updates import check_for_update

log = logging.getLogger("pulse.web")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"
LAN_HOST = os.getenv("PANEL_LAN_HOST", "192.168.1.17")

# Simple login throttle: max 10 failures per IP per 5 minutes.
_login_failures: dict[str, deque] = defaultdict(deque)
_setup_lock = threading.Lock()


class BotProcess:
    """Owns the bot subprocess (started/stopped from the panel)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._proc: subprocess.Popen | None = None
        self._log_handle: Any = None
        # True after any deliberate stop (panel Stop, Telegram
        # login/dialog flows): the watchdog must not fight it.
        # start() clears it. _ever_started stops the watchdog
        # from starting a bot that was never autostarted.
        self.explicitly_stopped: bool = False
        self._ever_started: bool = False
        self._started_at: float = 0.0

    def running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._proc = None
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None
        return False

    def start(self) -> str:
        self.explicitly_stopped = False
        if self.running():
            return "already running"
        if not self.settings.configured():
            return "not configured"
        env = os.environ.copy()
        env["BOT_BASE_DIR"] = str(self.settings.data_dir)
        env["LIBRARY_ROOT"] = str(self.settings.library_root)
        self.settings.log_dir.mkdir(parents=True, exist_ok=True)
        rotate_log(self.settings.bot_log)
        self._log_handle = open(self.settings.bot_log, "ab", buffering=0)
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "pulse.bot"],
            cwd=str(PROJECT_ROOT), env=env,
            stdout=self._log_handle, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._ever_started = True
        self._started_at = time.monotonic()
        log.info("Bot started (pid %s)", self._proc.pid)
        return "started"

    def stop(self) -> str:
        self.explicitly_stopped = True
        if not self.running():
            return "already stopped"
        assert self._proc is not None
        self._proc.terminate()
        try:
            self._proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=5)
        self._proc = None
        if self._log_handle:
            self._log_handle.close()
            self._log_handle = None
        log.info("Bot stopped")
        return "stopped"

    def reload_config(self) -> None:
        """SIGHUP the bot to reload /data/.env without restarting.

        Skipped while the bot is still booting (handler may not be
        registered yet, and default SIGHUP kills); the per-job env
        refresh in the bot covers that window anyway.
        """
        if not self.running() or self._proc is None:
            return
        if time.monotonic() - self._started_at < 10:
            return
        try:
            self._proc.send_signal(signal.SIGHUP)
        except (ProcessLookupError, OSError):
            pass


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    try:
        settings.ensure_dirs()
    except OSError as exc:  # e.g. importing outside the container
        log.warning("Could not create data/library dirs: %s", exc)
    web_config = WebConfig(settings.web_path)
    smb = SmbManager(settings.data_dir, settings.library_root)
    bot = BotProcess(settings)
    pending_tg: dict[str, Any] = {}
    speed_history: deque = deque(maxlen=120)  # (ts, bytes/s) samples
    # One shared JobStore (it is thread-safe) instead of opening a
    # fresh SQLite connection per request; closed at shutdown.
    _store_lock = threading.Lock()
    _shared_store: list[JobStore | None] = [None]
    # TTL cache for slow status probes the 2.5s panel poll hits.
    _status_cache: dict[str, tuple[float, Any]] = {}

    def cached(key: str, ttl: float, fn):
        now = time.monotonic()
        hit = _status_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        _status_cache[key] = (now, val)
        return val

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        secure_permissions(settings.data_dir)
        cfg = web_config.load()
        smb_cfg = cfg.get("smb") or {}
        if smb_cfg.get("enabled"):
            ok, detail = smb.start(smb_cfg, LAN_HOST)
            if not ok:
                log.warning("SMB autostart failed: %s", detail)
        # aria2 starts (entrypoint) with no limit; reapply the saved
        # panel limit before the bot resumes any downloads.
        try:
            kbps = load_panel_settings(settings.data_dir)["speed_limit_kbps"]
            Aria2(settings.aria2_host, settings.aria2_port,
                  settings.env_values().get("ARIA2_SECRET", "")
                  ).set_speed_limit_kbps(kbps)
            log.info("Reapplied saved aria2 speed limit: %s KB/s", kbps)
        except Exception as exc:
            log.warning("Could not reapply saved aria2 speed limit: %s", exc)
        if settings.configured():
            log.info("Bot autostart: %s", bot.start())

        async def _bot_watchdog() -> None:
            """Restart a crashed bot with backoff (max 5 in a row).

            Never fights a deliberate stop (panel Stop, Telegram
            login flows set explicitly_stopped via stop()), never
            starts an unconfigured/never-started bot, and a bot
            that stays up 60s resets the failure count — so a
            deploy restart-loop cannot spin forever.
            """
            failures = 0
            backoff = 5
            up_since: float | None = None
            while True:
                await asyncio.sleep(5)
                if (bot.explicitly_stopped or not bot._ever_started
                        or not settings.configured()):
                    failures = 0
                    backoff = 5
                    up_since = None
                    continue
                if bot.running():
                    if up_since is None:
                        up_since = time.monotonic()
                    elif time.monotonic() - up_since > 60:
                        failures = 0
                        backoff = 5
                    continue
                up_since = None
                failures += 1
                if failures > 5:
                    log.error("Bot crashed 5 times in a row; "
                              "pausing auto-restart (panel Start "
                              "re-enables it)")
                    bot.explicitly_stopped = True
                    failures = 0
                    backoff = 5
                    continue
                log.warning("Bot exited unexpectedly; restarting "
                            "in %ss (try %s/5)", backoff, failures)
                await asyncio.sleep(backoff)
                if not bot.explicitly_stopped:
                    bot.start()
                backoff = min(60, backoff * 2)

        watchdog_task = asyncio.create_task(_bot_watchdog())
        yield
        # Watchdog first: shutdown must not look like a crash.
        watchdog_task.cancel()
        await asyncio.gather(watchdog_task, return_exceptions=True)
        bot.stop()
        with _store_lock:
            if _shared_store[0] is not None:
                _shared_store[0].close()
                _shared_store[0] = None

    app = FastAPI(title="Pulse", lifespan=lifespan)

    @app.middleware("http")
    async def lan_only_guard(request: Request, call_next):
        """Reject non-private source IPs (defence in depth; see netguard)."""
        client_ip = request.client.host if request.client else None
        if not ip_allowed(client_ip):
            log.warning("Rejected panel request from non-private IP %s", client_ip)
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        # CSRF: mutating API calls must carry the custom header
        # app.js api() sends. A cross-site form/fetch cannot set
        # it without a CORS preflight this panel never approves,
        # so a malicious LAN page cannot drive the panel with the
        # admin cookie. (SameSite=Lax already blocks most of it;
        # this is defence in depth.)
        if request.method in ("POST", "PUT", "DELETE") \
                and request.url.path.startswith("/api/") \
                and request.headers.get("x-pulse-csrf") != "1":
            return JSONResponse({"ok": False, "error": "csrf"},
                                status_code=403)
        return await call_next(request)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # -- helpers ---------------------------------------------------------
    def signer() -> SessionSigner:
        return SessionSigner(web_config.load()["secret"])

    def authed_user(req: Request) -> str | None:
        raw = req.cookies.get("pulse")
        if not raw:
            return None
        user = signer().loads(raw)
        cfg = web_config.load()
        if user and cfg.get("user") and user == cfg["user"]:
            return user
        return None

    def deny() -> JSONResponse:
        return JSONResponse({"ok": False, "error": "auth"}, status_code=401)

    def aria() -> Aria2:
        env = settings.env_values()
        return Aria2(settings.aria2_host, settings.aria2_port,
                     env.get("ARIA2_SECRET", ""))

    def qbit():
        return client_from_env(settings.env_values())

    def jobs_store(create: bool = False) -> JobStore | None:
        with _store_lock:
            if _shared_store[0] is None:
                if not create and not settings.jobs_db.exists():
                    return None
                settings.data_dir.mkdir(parents=True, exist_ok=True)
                _shared_store[0] = JobStore(settings.jobs_db)
            return _shared_store[0]

    def set_session(resp: JSONResponse, user: str) -> JSONResponse:
        resp.set_cookie(
            "pulse", signer().dumps(user), httponly=True,
            samesite="lax", max_age=SESSION_MAX_AGE,
        )
        return resp

    def library_info() -> dict:
        exists = settings.library_root.exists()
        names = sorted(p.name for p in settings.library_root.iterdir()
                       if not p.name.startswith(".")) if exists else []
        serving = cached("smb", 20.0, smb.running)
        return {
            "path": str(settings.library_root),
            "exists": exists,
            "folders": names,
            "expected": list(LIBRARY_FOLDERS),
            "smb_mounted": serving,
            "smb_serving": serving,
            "unc": rf"\\{LAN_HOST}\library",
        }

    # -- routes ------------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/api/version")
    def version() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/api/update/check")
    def update_check(req: Request):
        if not authed_user(req):
            return deny()
        return {"ok": True, **check_for_update()}

    @app.get("/")
    def root() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/me")
    def me(req: Request) -> dict:
        cfg = web_config.load()
        user = authed_user(req)
        return {"has_admin": bool(cfg.get("user")), "authed": bool(user),
                "user": user}

    @app.post("/api/setup-admin")
    def setup_admin(user: str = Form(...), password: str = Form(...)):
        clean_user = user.strip()
        if not clean_user:
            return JSONResponse(
                {"ok": False, "error": "Username is required"}, status_code=400
            )
        if len(clean_user) > 64:
            return JSONResponse(
                {"ok": False, "error": "Username is too long"}, status_code=400
            )
        if len(password) < 6:
            return JSONResponse(
                {"ok": False, "error": "Password min 6 characters"}, status_code=400
            )
        with _setup_lock:
            cfg = web_config.load()
            if cfg.get("user"):
                return JSONResponse({"ok": False, "error": "Admin already exists"},
                                    status_code=400)
            cfg["user"] = clean_user
            cfg["password"] = hash_password(password)
            web_config.save(cfg)
            return set_session(JSONResponse({"ok": True}), cfg["user"])

    @app.post("/api/login")
    def login(req: Request, user: str = Form(...), password: str = Form(...)):
        client_ip = req.client.host if req.client else "unknown"
        failures = _login_failures[client_ip]
        cutoff = time.time() - 300
        while failures and failures[0] < cutoff:
            failures.popleft()
        if len(failures) >= 10:
            return JSONResponse(
                {"ok": False, "error": "Too many failed logins; wait a few minutes"},
                status_code=429,
            )
        cfg = web_config.load()
        if user != cfg.get("user") or not verify_password(
            password, cfg.get("password") or ""
        ):
            failures.append(time.time())
            return JSONResponse({"ok": False, "error": "Wrong username or password"},
                                status_code=401)
        failures.clear()
        return set_session(JSONResponse({"ok": True}), user)

    @app.post("/api/logout")
    def logout() -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie("pulse")
        return resp

    @app.get("/api/state")
    def state(req: Request):
        if not authed_user(req):
            return deny()
        env = settings.env_values()
        store = jobs_store()
        jobs = store.recent() if store else []
        aria_downloads = []
        try:
            for d in aria().get_all():
                if getattr(d, "is_removed", False):
                    continue
                aria_downloads.append({
                    "gid": d.gid, "name": d.name, "status": d.status,
                    "progress": float(d.progress or 0),
                    "done": d.completed_length, "total": d.total_length,
                    "speed": d.download_speed,
                    "peers": getattr(d, "connections", 0) or 0,
                })
        except Exception as exc:
            log.debug("state: aria2 unavailable: %s", exc)
        log_tail = ""
        if settings.bot_log.exists():
            log_tail = "\n".join(
                settings.bot_log.read_text(errors="replace").splitlines()[-50:]
            )
        def _fetch_qbit() -> list:
            client = qbit()
            if client is None:
                return []
            try:
                return [{
                    "hash": t.get("hash", ""),
                    # Hybrid v1+v2: job meta may hold the v1 infohash
                    # while qBittorrent reports the v2 hash — expose
                    # every form so dedup/matching cannot miss.
                    "hashes": [h for h in (t.get("hash"),
                                           t.get("infohash_v1"),
                                           t.get("infohash_v2")) if h],
                    "tags": t.get("tags", ""),
                    "name": t.get("name", ""),
                    "status": t.get("state", ""),
                    "progress": round(
                        float(t.get("progress") or 0) * 100, 1),
                    "done": int(t.get("downloaded") or 0),
                    "total": int(t.get("size")
                                 or t.get("total_size") or 0),
                    "speed": int(t.get("dlspeed") or 0),
                    "peers": int(t.get("num_seeds") or 0)
                             + int(t.get("num_leechs") or 0),
                } for t in client.list_pulse()]
            except Exception as exc:
                log.debug("state: qBittorrent unavailable: %s", exc)
                return []

        qbit_downloads = cached("qbit_list", 2.0, _fetch_qbit)
        # aria2/qBit jobs appear in both lists; count speed once.
        aria_gids = {d["gid"] for d in aria_downloads}
        qbit_hashes = {h for d in qbit_downloads
                       for h in (d.get("hashes") or [d["hash"]])}
        total_speed = sum(d["speed"] for d in aria_downloads) \
            + sum(d["speed"] for d in qbit_downloads) + sum(
                (j.get("speed") or 0) for j in jobs
                if j.get("state") == "running"
                and j.get("gid") not in aria_gids
                and j.get("qbit_hash") not in qbit_hashes)
        speed_history.append({"t": int(time.time()), "speed": total_speed})
        smb_cfg = web_config.load().get("smb") or {}
        share = smb_cfg.get("share") or "library"
        return {
            "ok": True,
            "version": __version__,
            "bot": bot.running(),
            "configured": settings.configured(),
            "telegram_session": settings.session_ok(),
            "env": {
                "TG_API_ID": env.get("TG_API_ID", ""),
                "TG_API_HASH_SET": bool(env.get("TG_API_HASH")),
                "TG_PHONE": env.get("TG_PHONE", ""),
                "TG_CHANNEL_ID": env.get("TG_CHANNEL_ID", ""),
                "TG_BOT_TOKEN_SET": bool(env.get("TG_BOT_TOKEN")),
                "JELLYFIN_URL": env.get("JELLYFIN_URL", ""),
                "JELLYFIN_KEY_SET": bool(env.get("JELLYFIN_KEY")),
                "ARIA2_SECRET_SET": bool(env.get("ARIA2_SECRET")),
                "TORRENT_ENGINE": env.get("TORRENT_ENGINE", "aria2"),
                "QBIT_URL": env.get("QBIT_URL", ""),
                "QBIT_USERNAME": env.get("QBIT_USERNAME", ""),
                "QBIT_PASSWORD_SET": bool(env.get("QBIT_PASSWORD")),
            },
            "jellyfin": cached(
                f"jellyfin:{env.get('JELLYFIN_URL')}", 20.0,
                lambda: jellyfin_mod.status(
                    env.get("JELLYFIN_URL"), env.get("JELLYFIN_KEY"))),
            "library": library_info(),
            "smb": {
                "enabled": bool(smb_cfg.get("enabled")),
                "share": share,
                "username": smb_cfg.get("username") or "pulse",
                "has_password": bool(smb_cfg.get("password")),
                "unc": rf"\\{LAN_HOST}\{share}",
                "host": LAN_HOST,
            },
            "jobs": jobs,
            "aria": aria_downloads,
            "qbit": qbit_downloads,
            "log": log_tail,
            "security": {
                "bind": f"{LAN_HOST}:{settings.web_port}",
                "ipv6": False,
                "note": "Panel is published on the LAN IPv4 only.",
            },
        }

    @app.post("/api/bot/start")
    def api_bot_start(req: Request):
        if not authed_user(req):
            return deny()
        return {"ok": True, "result": bot.start()}

    @app.post("/api/bot/stop")
    def api_bot_stop(req: Request):
        if not authed_user(req):
            return deny()
        return {"ok": True, "result": bot.stop()}

    # -- Telegram login flow ---------------------------------------------
    @app.post("/api/tg/send-code")
    async def tg_send_code(req: Request, api_id: str = Form(...),
                           api_hash: str = Form(...), phone: str = Form(...)):
        if not authed_user(req):
            return deny()
        from telethon import TelegramClient

        try:
            api_id_int = int(api_id.strip())
        except ValueError:
            return JSONResponse({"ok": False, "error": "API ID must be a number"},
                                status_code=400)
        # Blank hash = keep the saved one (panel never echoes it).
        api_hash = api_hash.strip() or \
            settings.env_values().get("TG_API_HASH", "")
        if not api_hash:
            return JSONResponse({"ok": False, "error": "API hash required"},
                                status_code=400)
        if bot.running():
            bot.stop()
        settings.update_env({
            "TG_API_ID": str(api_id_int), "TG_API_HASH": api_hash,
            "TG_PHONE": phone.strip(),
        })
        old = pending_tg.pop("client", None)
        if old is not None:
            try:
                await old.disconnect()
            except Exception as exc:
                log.debug("Old Telegram login client disconnect: %s", exc)
        client = TelegramClient(str(settings.session_file), api_id_int, api_hash)
        try:
            await client.connect()
            await client.send_code_request(phone.strip())
        except Exception as exc:
            # Connect can fail too (network/Telegram down): never
            # leak the half-open client or 500 the route.
            try:
                await client.disconnect()
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        pending_tg["client"] = client
        pending_tg["phone"] = phone.strip()
        secure_permissions(settings.data_dir)
        return {"ok": True, "detail": "Code sent to Telegram"}

    @app.post("/api/tg/verify")
    async def tg_verify(req: Request, code: str = Form(""),
                        password: str = Form("")):
        if not authed_user(req):
            return deny()
        from telethon import TelegramClient
        from telethon.errors import SessionPasswordNeededError

        env = settings.env_values()
        client = pending_tg.get("client")
        phone = pending_tg.get("phone") or env.get("TG_PHONE")
        if client is None:
            try:
                client = TelegramClient(
                    str(settings.session_file),
                    int(env.get("TG_API_ID") or ""), env.get("TG_API_HASH") or "",
                )
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "Save API ID/hash and send a code first"},
                    status_code=400,
                )
            try:
                await client.connect()
            except Exception as exc:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                return JSONResponse({"ok": False, "error": str(exc)},
                                    status_code=400)
            pending_tg["client"] = client
        try:
            if not await client.is_user_authorized():
                try:
                    await client.sign_in(phone, code.strip())
                except SessionPasswordNeededError:
                    if not password:
                        return JSONResponse(
                            {"ok": False, "error": "2FA password required"},
                            status_code=400,
                        )
                    await client.sign_in(password=password)
            me_user = await client.get_me()
            secure_permissions(settings.data_dir)
            return {"ok": True, "detail": f"Signed in as {me_user.first_name}"}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/tg/channel")
    async def tg_channel(req: Request, channel_id: str = Form(...)):
        if not authed_user(req):
            return deny()
        parts = [p.strip() for p in re.split(r"[\s,;]+", channel_id.strip()) if p.strip()]
        if not parts:
            return JSONResponse({"ok": False, "error": "Add at least one chat id"},
                                status_code=400)
        for part in parts:
            if not re.fullmatch(r"-?\d+", part):
                return JSONResponse({"ok": False, "error": f"Not a chat id: {part}"},
                                    status_code=400)
        unique = list(dict.fromkeys(parts))
        settings.update_env({"TG_CHANNEL_ID": ",".join(unique)})
        client = pending_tg.pop("client", None)
        if client is not None:
            try:
                await client.disconnect()
            except Exception as exc:
                log.debug("Telegram login client disconnect: %s", exc)
        if bot.running():
            bot.stop()
        if settings.configured():
            bot.start()
        return {"ok": True, "detail": f"Listening on {len(unique)} chat(s)"}

    @app.get("/api/tg/dialogs")
    async def tg_dialogs(req: Request):
        if not authed_user(req):
            return deny()
        from telethon import TelegramClient

        env = settings.env_values()
        if not (env.get("TG_API_ID") and settings.session_ok()):
            return JSONResponse({"ok": False, "error": "Login to Telegram first"},
                                status_code=400)
        was_running = bot.running()
        if was_running:
            bot.stop()
            await asyncio.sleep(0.4)
        client = TelegramClient(
            str(settings.session_file),
            int(env["TG_API_ID"]), env.get("TG_API_HASH") or "",
        )
        await client.connect()
        rows = []
        try:
            async for dialog in client.iter_dialogs():
                rows.append({"name": dialog.name, "id": dialog.id})
                if len(rows) >= 50:
                    break
        finally:
            await client.disconnect()
            if was_running and settings.configured():
                bot.start()
        return {"ok": True, "dialogs": rows}

    # -- settings ----------------------------------------------------------
    @app.post("/api/jellyfin")
    def save_jellyfin(req: Request, url: str = Form(...), key: str = Form(...)):
        if not authed_user(req):
            return deny()
        url = url.strip().rstrip("/")
        # Blank key = keep the saved one (panel never echoes it).
        key = key.strip() or settings.env_values().get("JELLYFIN_KEY", "")
        settings.update_env({"JELLYFIN_URL": url, "JELLYFIN_KEY": key})
        _status_cache.pop(f"jellyfin:{url}", None)
        bot.reload_config()
        result = jellyfin_mod.status(url, key)
        return {"ok": result["ok"], "detail": result["detail"]}

    @app.post("/api/aria-secret")
    def save_aria_secret(req: Request, secret: str = Form("")):
        """Update ARIA2_SECRET in .env (takes effect on container restart)."""
        if not authed_user(req):
            return deny()
        settings.update_env({"ARIA2_SECRET": secret.strip()})
        return {"ok": True,
                "detail": "Saved. Restart the container for aria2 to use it."}

    @app.post("/api/qbittorrent")
    def save_qbittorrent(req: Request, url: str = Form(""),
                         username: str = Form(""),
                         password: str = Form(""),
                         engine: str = Form("aria2")):
        """Save qBittorrent engine settings to .env and test login.

        Password blank = keep current. Never echoed back.
        """
        if not authed_user(req):
            return deny()
        engine = "qbittorrent" if engine == "qbittorrent" else "aria2"
        update = {"QBIT_URL": url.strip().rstrip("/"),
                  "QBIT_USERNAME": username.strip(),
                  "TORRENT_ENGINE": engine}
        if password:
            update["QBIT_PASSWORD"] = password
        env = settings.update_env(update)
        _status_cache.pop("qbit_list", None)
        bot.reload_config()
        client = client_from_env(env)
        if client is None:
            return {"ok": engine == "aria2",
                    "detail": "Saved. No qBittorrent URL set."}
        try:
            version = client.version()
            client.ensure_category()
            return {"ok": True,
                    "detail": f"Saved. qBittorrent {version} reachable, "
                              f"engine={engine}. Applies from the "
                              f"next job (no bot restart needed)."}
        except Exception as exc:
            return {"ok": False,
                    "detail": f"Saved, but qBittorrent test failed: {exc}"}

    @app.post("/api/bot-token")
    def save_bot_token(req: Request, token: str = Form("")):
        """Save the BotFather token for inline-button cards (optional)."""
        if not authed_user(req):
            return deny()
        settings.update_env({"TG_BOT_TOKEN": token.strip()})
        return {"ok": True,
                "detail": "Saved. Restart the bot from the panel to enable buttons."
                if token.strip() else "Bot token cleared."}

    @app.post("/api/smb")
    def save_smb(req: Request, share: str = Form("library"),
                 username: str = Form("pulse"), password: str = Form(""),
                 action: str = Form("save")):
        if not authed_user(req):
            return deny()
        _status_cache.pop("smb", None)
        cfg = web_config.load()
        smb_cfg = cfg.setdefault("smb", {})
        smb_cfg["share"] = sanitise_name(share.strip(), "library")
        smb_cfg["username"] = sanitise_name(username.strip(), "pulse")
        if password:
            smb_cfg["password"] = password
        if action == "enable":
            ok, detail = smb.start(smb_cfg, LAN_HOST)
            smb_cfg["enabled"] = ok
            web_config.save(cfg)
            return JSONResponse({"ok": ok, "detail": detail},
                                status_code=200 if ok else 400)
        if action == "disable":
            ok, detail = smb.stop()
            smb_cfg["enabled"] = False
            web_config.save(cfg)
            return JSONResponse({"ok": ok, "detail": detail},
                                status_code=200 if ok else 400)
        web_config.save(cfg)
        return {"ok": True, "detail": "Saved"}

    # -- downloads -----------------------------------------------------------
    @app.post("/api/add")
    def add_download(req: Request, url: str = Form(...),
                     folder: str = Form("movies")):
        """Queue a magnet/HTTP link through the Pulse job system."""
        if not authed_user(req):
            return deny()
        url = url.strip()
        if folder not in LIBRARY_FOLDERS:
            return JSONResponse({"ok": False, "error": "Unknown folder"},
                                status_code=400)
        dest = settings.folder_path(folder)
        dest.mkdir(parents=True, exist_ok=True)
        kind = classify_url(url)  # magnet | gdrive | http | None
        if kind is None:
            return JSONResponse(
                {"ok": False, "error": "Need a magnet: or http(s) URL"},
                status_code=400,
            )
        store = jobs_store(create=True)
        assert store is not None
        try:
            meta = {"type": kind, "url": url, "chat_id": 0, "msg_id": 0}
            job_id = store.enqueue(meta, str(dest))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if job_id is None:
            return JSONResponse(
                {"ok": False, "error": "This download is already active"},
                status_code=400,
            )
        return {"ok": True, "job_id": job_id,
                "detail": f"Queued job #{job_id} into {folder}"}

    @app.post("/api/job/{job_id}/cancel")
    def cancel_job(req: Request, job_id: int):
        if not authed_user(req):
            return deny()
        store = jobs_store()
        if store is None:
            return JSONResponse({"ok": False, "error": "No jobs"}, status_code=404)
        job = store.get(job_id)
        meta = store.request_cancel(job_id)
        if meta is None:
            return JSONResponse(
                {"ok": False, "error": "Job not found or already finished"},
                status_code=404,
            )
        # Capture paths and delete partials here, not just remove()
        # the GID: removal first left the bot's watcher unable to
        # learn the file paths, so partials survived panel cancels.
        # Doing it in the panel also stops aria2 when the bot is down;
        # the watcher cleanup afterwards is idempotent.
        if job:
            cleanup_cancelled_job(aria(), job["dest"], meta, qbit=qbit(),
                                  env=settings.env_values())
        return {"ok": True}

    @app.post("/api/aria/{gid}/{action}")
    def aria_ctrl(req: Request, gid: str, action: str):
        if not authed_user(req):
            return deny()
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", gid):
            return JSONResponse({"ok": False, "error": "Bad gid"}, status_code=400)
        try:
            client = aria()
            if action == "pause":
                client.pause(gid)
            elif action == "resume":
                client.resume(gid)
            elif action == "cancel":
                # Paths before removal, partials deleted (see above).
                cleanup_cancelled_job(
                    client, str(settings.library_root), {"gid": gid},
                    env=settings.env_values())
            else:
                return JSONResponse({"ok": False, "error": "unknown action"},
                                    status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return {"ok": True}


    # -- lite-Jellyseerr home (2.5.0): own files only ------------------
    @app.get("/api/home")
    def home(req: Request, q: str = ""):
        """Poster wall / recently added / library search (own Jellyfin).

        Auth required. Degrades to ok=False + setup hint when
        Jellyfin is unconfigured or unreachable; never leaks the key.
        """
        if not authed_user(req):
            return deny()
        env = settings.env_values()
        result = jellyfin_mod.library_items(
            env.get("JELLYFIN_URL"), env.get("JELLYFIN_KEY"),
            query=q.strip(), limit=48)
        # ok=True means the panel answered; jellyfin_ok carries the
        # Jellyfin state (frontend api() throws on ok=False, which
        # would hide the graceful-degradation hint).
        return {**result, "ok": True, "jellyfin_ok": result["ok"]}

    @app.get("/api/poster/{item_id}")
    def poster(req: Request, item_id: str, w: int = 400,
               type: str = "Primary"):
        """Proxy one Jellyfin poster; key stays server-side.

        item_id must be a 32-hex Jellyfin id (validated in
        jellyfin.fetch_poster) — no caller-supplied URL/path is
        fetched, so there is no SSRF/traversal surface.
        """
        if not authed_user(req):
            return deny()
        env = settings.env_values()
        got = jellyfin_mod.fetch_poster(
            env.get("JELLYFIN_URL"), env.get("JELLYFIN_KEY"),
            item_id, image_type=type, max_width=w)
        if got is None:
            return JSONResponse({"ok": False, "error": "no poster"},
                                status_code=404)
        body, ctype = got
        return Response(content=body, media_type=ctype, headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            # Belt-and-braces with the raster whitelist in
            # jellyfin.fetch_poster: a poster opened directly must
            # never execute anything in the panel origin.
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @app.post("/api/job/{job_id}/retry")
    def retry_job(req: Request, job_id: int):
        if not authed_user(req):
            return deny()
        store = jobs_store()
        if store is None or not store.retry_job(job_id):
            return JSONResponse(
                {"ok": False,
                 "error": "Only failed/cancelled jobs can be retried"},
                status_code=400)
        return {"ok": True, "detail": f"Job #{job_id} re-queued"}

    @app.post("/api/jobs/clear")
    def clear_jobs(req: Request):
        if not authed_user(req):
            return deny()
        store = jobs_store()
        removed = store.clear_finished() if store else 0
        return {"ok": True, "removed": removed}

    @app.post("/api/job/{job_id}/{action}")
    def job_pause_resume(req: Request, job_id: int, action: str):
        """Pause/resume a job from the panel (home cards).

        Writes the persisted paused flag the bot honours (see
        JobContext.paused) and nudges aria2 directly when a GID is
        known, so the transfer stops/starts immediately.
        """
        if not authed_user(req):
            return deny()
        if action not in ("pause", "resume"):
            return JSONResponse({"ok": False, "error": "unknown action"},
                                status_code=400)
        store = jobs_store()
        if store is None:
            return JSONResponse({"ok": False, "error": "No jobs"},
                                status_code=404)
        job = store.get(job_id)
        if job is None or job["state"] not in (
                "pending", "running", "cancel-requested"):
            return JSONResponse(
                {"ok": False,
                 "error": "Job not found or already finished"},
                status_code=404)
        store.patch_meta(job_id, paused=(action == "pause"))
        gid = (job.get("meta") or {}).get("gid")
        qbit_hash = (job.get("meta") or {}).get("qbit_hash")
        # v1 infohash is 40 hex, v2 is 64: accept both.
        if qbit_hash and re.fullmatch(r"[0-9a-fA-F]{40,64}", str(qbit_hash)):
            try:
                client = qbit()
                if client is not None:
                    if action == "pause":
                        client.pause(str(qbit_hash))
                    else:
                        client.resume(str(qbit_hash))
            except Exception as exc:
                log.debug("panel %s qBittorrent nudge failed: %s", action, exc)
        if gid and re.fullmatch(r"[A-Za-z0-9]{1,64}", str(gid)):
            try:
                if action == "pause":
                    aria().pause(str(gid))
                else:
                    aria().resume(str(gid))
            except Exception as exc:  # flag still applies via bot
                log.debug("panel %s aria2 nudge failed: %s", action, exc)
        return {"ok": True, "paused": action == "pause"}

    @app.get("/api/history")
    def history(req: Request):
        if not authed_user(req):
            return deny()
        return {"ok": True, "samples": list(speed_history)}

    @app.get("/api/library")
    def library_browse(req: Request, path: str = ""):
        if not authed_user(req):
            return deny()
        root = settings.library_root.resolve()
        target = (root / path).resolve()
        if target != root and root not in target.parents:
            return JSONResponse({"ok": False, "error": "bad path"}, status_code=400)
        if target != root and any(
                part.startswith(".")
                for part in target.relative_to(root).parts):
            # .pulse-staging etc. are internal, never browsable.
            return JSONResponse({"ok": False, "error": "bad path"}, status_code=400)
        if not target.is_dir():
            return JSONResponse({"ok": False, "error": "not a folder"}, status_code=404)
        entries = []
        for child in sorted(
                (c for c in target.iterdir()
                 if not c.name.startswith(".")),
                key=lambda c: (not c.is_dir(), c.name.lower()))[:500]:
            try:
                st = child.stat()
            except OSError:
                continue
            entries.append({
                "name": child.name, "dir": child.is_dir(),
                "size": 0 if child.is_dir() else st.st_size,
                "mtime": int(st.st_mtime),
                "path": str(child.relative_to(root)),
            })
        return {"ok": True, "path": str(target.relative_to(root))
                if target != root else "", "entries": entries}

    @app.get("/api/settings")
    def get_settings(req: Request):
        if not authed_user(req):
            return deny()
        return {"ok": True, "settings": load_panel_settings(settings.data_dir)}

    @app.post("/api/settings")
    def save_settings(req: Request, workers: int = Form(3),
                      speed_limit_kbps: int = Form(0),
                      cleanup_complete_secs: int = Form(30),
                      cleanup_transient_secs: int = Form(10),
                      tg_parallel: int = Form(4)):
        if not authed_user(req):
            return deny()
        cfg = web_config.load()
        cfg["settings"] = {
            "workers": max(1, min(8, workers)),
            "speed_limit_kbps": max(0, speed_limit_kbps),
            "cleanup_complete_secs": max(0, min(3600, cleanup_complete_secs)),
            "cleanup_transient_secs": max(0, min(3600, cleanup_transient_secs)),
            "tg_parallel": max(1, min(8, tg_parallel)),
        }
        web_config.save(cfg)
        applied = []
        try:
            aria().set_speed_limit_kbps(cfg["settings"]["speed_limit_kbps"])
            applied.append("aria2 speed limit applied now")
        except Exception as exc:
            log.warning("Applying aria2 speed limit failed: %s", exc)
            applied.append(f"aria2 speed limit NOT applied: {exc}")
        applied.append("workers/cleanup/parallel apply on next bot start/job")
        return {"ok": True, "settings": cfg["settings"],
                "detail": "; ".join(applied)}

    app.state.settings = settings
    app.state.bot = bot
    return app


app = create_app()


def main() -> None:
    import uvicorn

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = Settings()
    # IPv4 only inside the container; compose publishes on the LAN IP.
    uvicorn.run(app, host="0.0.0.0", port=settings.web_port)


if __name__ == "__main__":
    main()
