"""Telegram bot service: handler, queue, workers, recovery, shutdown.

Run with ``python -m pulse.bot`` (the panel spawns it this way).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections import deque
from pathlib import Path
from typing import Any

from .aria2_client import Aria2, ensure_aria2_daemon
from .commands import HELP_TEXT, classify_url, parse_message
from .config import Settings, parse_channel_ids
from .downloaders import DOWNLOADERS, JobContext, check_disk, cleanup_cancelled_job
from .format import bar, card, eta_str, human_size, md_escape
from .jobs import JobStore
from .panel_card import action_keyboard, is_final, job_name, panel_keyboard, panel_text
from .qbittorrent import client_from_env

log = logging.getLogger("pulse.bot")


def _plain(text: str) -> str:
    """Strip markdown markers for Bot API plain-text sends."""
    return (text or "").replace("**", "").replace("`", "")


def _performance_warnings() -> list[str]:
    warnings = []
    try:
        import cryptg  # noqa: F401
    except ImportError:
        warnings.append("cryptg missing (Telegram decryption uses slower Python code)")
    try:
        import uvloop  # noqa: F401
    except ImportError:
        warnings.append("uvloop missing (higher CPU overhead)")
    return warnings



class _BotApiMessage:
    """Minimal message handle so edit() works on Bot-API cards."""

    def __init__(self, service, chat_id, message_id):
        self._service = service
        self.chat_id = chat_id
        self.id = message_id

    async def edit(self, text, parse_mode=None, buttons=None):
        # Plain text: legacy Markdown 400s on release names
        # (underscores/brackets) and null reply_markup is invalid.
        payload = {"chat_id": self.chat_id, "message_id": self.id,
                   "text": _plain(text)}
        if buttons:
            payload["reply_markup"] = buttons
        await self._service._bot_api("editMessageText", payload)

class BotService:
    """Owns the Telegram client, job queue and worker pool."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.env = settings.env_values()
        try:
            self.api_id = int(self.env.get("TG_API_ID") or "")
            self.api_hash = self.env.get("TG_API_HASH") or ""
            self.channel_ids = parse_channel_ids(self.env.get("TG_CHANNEL_ID", ""))
            if not self.api_hash or not self.channel_ids:
                raise ValueError("empty TG_API_HASH or TG_CHANNEL_ID")
        except (TypeError, ValueError) as exc:
            raise SystemExit(
                f"Missing or invalid TG_API_ID, TG_API_HASH, or TG_CHANNEL_ID: {exc}"
            ) from exc
        self.phone = self.env.get("TG_PHONE")
        if not self.phone:
            raise SystemExit("TG_PHONE missing — bot cannot authenticate without it")

        self.store = JobStore(settings.jobs_db)
        self.aria = Aria2(settings.aria2_host, settings.aria2_port,
                          self.env.get("ARIA2_SECRET", ""))
        self.current_folder: Path = settings.initial_folder()
        self.queue: deque[tuple[Any, str, dict, int]] = deque()
        self.active: dict[int, dict] = {}
        self._known_pending_ids: set[int] = set()
        # Latest card per job, so pause/resume can flip its inline
        # button even when no progress edit is coming (a paused
        # Telegram download emits none).
        self._cards: dict[int, tuple[Any, str]] = {}
        self._queue_event = asyncio.Event()
        self._last_edit: dict[int, float] = {}
        self._stopping = False
        self.tg = self._make_client()
        # Optional BotFather companion: user accounts cannot send inline
        # buttons, a bot account can. When TG_BOT_TOKEN is set, cards are
        # posted by the bot with ⏸/▶️/❌ buttons; otherwise text controls.
        self.bot_token = (self.env.get("TG_BOT_TOKEN") or "").strip()
        self.owner_id: int | None = None
        self._panel_lock = asyncio.Lock()
        self._bot_poll_task: asyncio.Task | None = None
        self._panel_jobs: dict[int, dict] = {}
        self._panel_msg = None
        self._panel_action_job: int | None = None
        self._panel_last_render = 0.0
        self._panel_render_task = None

    def _make_client(self) -> Any:
        from telethon import TelegramClient
        from telethon.network.connection.tcpfull import ConnectionTcpFull

        return TelegramClient(
            str(self.settings.session_file), self.api_id, self.api_hash,
            connection=ConnectionTcpFull,
            auto_reconnect=True,
            connection_retries=999999,
            retry_delay=5,
            request_retries=10,
            flood_sleep_threshold=120,
        )

    def _buttons_for(self, text: str):
        """Bot API inline keyboard for a card, or None."""
        if not self.bot_token:
            return None
        import re
        if text.startswith("🎛"):
            if self._panel_action_job is not None:
                jid = self._panel_action_job
                return action_keyboard(jid, bool(
                    self.active.get(jid, {}).get("paused")))
            return panel_keyboard(getattr(self, "_panel_jobs", {}))
        match = re.search(r"#(\d+)", text)
        if not match or any(w in text for w in
                            ("Complete", "Failed", "Cancelled", "Skipped")):
            return None
        job_id = int(match.group(1))
        paused = bool(self.active.get(job_id, {}).get("paused"))
        toggle = ({"text": "▶️ Resume",
                   "callback_data": f"pulse:resume:{job_id}"} if paused else
                  {"text": "⏸ Pause",
                   "callback_data": f"pulse:pause:{job_id}"})
        return {"inline_keyboard": [[
            toggle,
            {"text": "❌ Cancel", "callback_data": f"pulse:cancel:{job_id}"},
        ]]}

    async def _bot_api(self, method: str, payload: dict):
        """Call the Telegram Bot API (stdlib, off the event loop)."""
        import json as _json
        import urllib.error
        import urllib.request

        def _call():
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self.bot_token}/{method}",
                data=_json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=35) as resp:
                    return _json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                try:
                    return _json.loads(exc.read())
                except Exception:
                    raise RuntimeError(
                        f"Bot API HTTP {exc.code}") from exc

        result = await asyncio.to_thread(_call)
        if not result.get("ok"):
            raise RuntimeError(f"Bot API {method}: {result.get('description')}")
        return result.get("result")

    async def _bot_poll(self) -> None:
        """Long-poll Bot API callback queries (button taps)."""
        offset = 0
        while not self._stopping:
            try:
                updates = await self._bot_api("getUpdates", {
                    "offset": offset, "timeout": 25,
                    "allowed_updates": ["callback_query"]})
            except Exception as exc:
                log.warning("Bot API poll failed: %s", exc)
                await asyncio.sleep(5)
                continue
            for update in updates or []:
                offset = update["update_id"] + 1
                query = update.get("callback_query") or {}
                await self._on_bot_callback(query)

    async def _on_bot_callback(self, query: dict) -> None:
        sender = (query.get("from") or {}).get("id")
        data = query.get("data") or ""
        try:
            _prefix, action, target = data.split(":", 2)
        except ValueError:
            return
        if self.owner_id is not None and sender != self.owner_id:
            await self._bot_api("answerCallbackQuery", {
                "callback_query_id": query["id"],
                "text": "Only the owner can control downloads.",
                "show_alert": True})
            return
        await self._bot_api("answerCallbackQuery", {
            "callback_query_id": query["id"],
            "text": f"{action.capitalize()}…"})
        # Seed the card registry from the tapped message itself, so
        # the button flip works even after a bot restart.
        message = query.get("message") or {}
        if message.get("message_id"):
            chat_id = (message.get("chat") or {}).get("id",
                                                      self.channel_ids[0])
            msg_handle = _BotApiMessage(self, chat_id,
                                        message["message_id"])
            # After a restart _panel_msg is unknown; the tapped
            # panel card IS the panel card — adopt it instead of
            # posting a second one.
            if getattr(self, "_panel_msg", None) is None and \
                    (message.get("text") or "").startswith("🎛"):
                self._panel_msg = msg_handle
            if target.isdigit():
                self._cards[int(target)] = (
                    msg_handle, message.get("text") or f"#{target}")
        if action == "job":
            self._panel_action_job = int(target)
            await self._render_panel(force=True)
            return
        if action == "back":
            self._panel_action_job = None
            await self._render_panel(force=True)
            return
        self._panel_action_job = None
        if target == "all":
            ids = list(self.active) + [item[3] for item in self.queue]
            for job_id in ids:
                await self._control_one(None, action, job_id, quiet=True)
        else:
            await self._control_one(None, action, int(target), quiet=True)

    # -- Telegram messaging with flood-wait handling --------------------
    def _remember_card(self, msg: Any, text: str) -> None:
        import re
        if msg is None:
            return
        # Card header only (format.card), so status/menu/error
        # messages mentioning a job id don't hijack its card.
        match = re.search(r"· `#(\d+)`", text)
        if not match:
            return
        job_id = int(match.group(1))
        if any(w in text for w in
               ("Complete", "Failed", "Cancelled", "Skipped")):
            self._cards.pop(job_id, None)
        else:
            self._cards[job_id] = (msg, text)

    async def _refresh_card_buttons(self, job_id: int) -> None:
        """Flip a card's Pause/Resume button to match current state.

        Markup-only edit, so the card text is untouched. Without
        this, pausing a Telegram file download left a Pause button
        that could never resume (no progress edits while paused).
        """
        if not self.bot_token:
            return
        card = self._cards.get(job_id)
        if not card:
            return
        msg, text = card
        if not isinstance(msg, _BotApiMessage):
            return
        try:
            await self._bot_api("editMessageReplyMarkup", {
                "chat_id": msg.chat_id, "message_id": msg.id,
                "reply_markup": self._buttons_for(text)})
        except Exception as exc:  # e.g. markup already current
            log.debug("Card button refresh for job #%s failed: %s",
                      job_id, exc)


    # -- single panel card -------------------------------------------
    def _panel_update(self, job_id: int, text: str) -> None:
        if not hasattr(self, "_panel_jobs"):
            self._panel_jobs = {}; self._panel_msg = None
            self._panel_action_job = None; self._panel_last_render = 0.0
            self._panel_render_task = None
            self._panel_lock = asyncio.Lock()
        final = is_final(text)
        self._panel_jobs[job_id] = {
            "text": text, "name": job_name(text, job_id),
            "final": final}
        if final and self._panel_action_job == job_id:
            self._panel_action_job = None
        # keep last 12 (finals persist as summary)
        while len(self._panel_jobs) > 12:
            self._panel_jobs.pop(next(iter(self._panel_jobs)))
        self._schedule_panel_render(force=final)

    def _schedule_panel_render(self, force: bool = False) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if force:
            loop.create_task(self._render_panel(force=True)); return
        if getattr(self, "_panel_render_task", None) and \
                not self._panel_render_task.done():
            return
        async def _later():
            await asyncio.sleep(3)  # edit rate-limit coalesce
            await self._render_panel()
        self._panel_render_task = loop.create_task(_later())

    async def _render_panel(self, force: bool = False) -> None:
        # Serialised: concurrent renders (progress + button tap)
        # could double-post the panel card or edit out of order.
        if not hasattr(self, "_panel_lock"):
            self._panel_lock = asyncio.Lock()
        async with self._panel_lock:
            text = panel_text(getattr(self, "_panel_jobs", {}))
            buttons = self._buttons_for(text)
            msg = getattr(self, "_panel_msg", None)
            try:
                if msg is not None:
                    await msg.edit(text, parse_mode="md", buttons=buttons)
                else:
                    await self._post_panel(text, buttons)
                self._panel_last_render = time.time()
            except Exception as exc:
                err = str(exc).lower()
                if "message is not modified" in err:
                    return
                if msg is not None and "message to edit not found" in err:
                    # Panel card deleted in Telegram: post a fresh
                    # one instead of failing every render forever.
                    self._panel_msg = None
                    try:
                        await self._post_panel(text, buttons)
                        self._panel_last_render = time.time()
                    except Exception:
                        pass
                    return
                if msg is not None:
                    # Transient edit failure (network blip): retry
                    # the same edit once after a beat instead of
                    # leaving a stale card until the next render.
                    # Never post a second card here — that would
                    # double-post on rate limits.
                    await asyncio.sleep(2)
                    try:
                        await msg.edit(text, parse_mode="md",
                                       buttons=buttons)
                        self._panel_last_render = time.time()
                        return
                    except Exception as exc2:
                        if "message is not modified" in str(exc2).lower():
                            return
                        log.warning("Panel card render retry failed "
                                    "(%s)", exc2)
                        return
                log.warning("Panel card render failed (%s); text fallback", exc)
                if msg is None:
                    try:
                        self._panel_msg = await self.tg.send_message(
                            self.channel_ids[0], text, parse_mode="md")
                    except Exception:
                        pass

    async def _post_panel(self, text: str, buttons: Any) -> None:
        if self.bot_token:
            payload = {"chat_id": self.channel_ids[0], "text": _plain(text)}
            if buttons:
                payload["reply_markup"] = buttons
            sent = await self._bot_api("sendMessage", payload)
            self._panel_msg = _BotApiMessage(
                self, self.channel_ids[0], sent["message_id"])
        else:
            self._panel_msg = await self.tg.send_message(
                self.channel_ids[0], text, parse_mode="md")

    def _job_card_id(self, text: str):
        import re
        m = re.search(r"· `#(\d+)`", text or "")
        return int(m.group(1)) if m else None

    async def reply(self, event: Any, text: str, retries: int = 5) -> Any:
        jid = self._job_card_id(text)
        if jid is not None:
            self._panel_update(jid, text)
            return self._panel_msg
        msg = await self._reply(event, text, retries=retries)
        self._remember_card(msg, text)
        return msg

    async def _reply(self, event: Any, text: str, retries: int = 5) -> Any:
        from telethon.errors import FloodWaitError

        for attempt in range(retries):
            try:
                if self.bot_token:
                    try:
                        chat_id = getattr(event, "chat_id", None) \
                            or self.channel_ids[0]
                        payload = {
                            "chat_id": chat_id,
                            "text": _plain(text),
                            "reply_to_message_id": getattr(event, "id", None),
                        }
                        btns = self._buttons_for(text)
                        if btns:
                            payload["reply_markup"] = btns
                        sent = await self._bot_api("sendMessage", payload)
                        return _BotApiMessage(
                            self, chat_id, sent["message_id"])
                    except Exception as exc:
                        log.warning("Bot companion cannot post (%s); "
                                    "is it added as channel admin? "
                                    "Falling back to text card.", exc)
                if event is None:
                    return await self.tg.send_message(
                        self.channel_ids[0], text, parse_mode="md"
                    )
                return await event.reply(text, parse_mode="md")
            except FloodWaitError as exc:
                if attempt < retries - 1:
                    await asyncio.sleep(exc.seconds + 1)
                else:
                    log.warning("reply() gave up after %s FloodWait retries", retries)
                    return None
            except Exception as exc:
                log.debug("reply() failed: %s", exc)
                return None
        return None

    def _delete_later(self, msg: Any, delay: float = 10.0) -> None:
        """Auto-delete transient cards; panel cleanup timings override
        the 30s complete / 10s transient defaults."""
        if msg is None or msg is getattr(self, "_panel_msg", None):
            return  # never auto-delete the shared panel card
        try:
            from .config import load_panel_settings
            ps = load_panel_settings(self.settings.data_dir)
            if delay == 30:
                delay = ps["cleanup_complete_secs"]
            elif delay == 10:
                delay = ps["cleanup_transient_secs"]
        except Exception:
            pass
        if delay <= 0:
            return
        async def _delete():
            await asyncio.sleep(delay)
            try:
                if isinstance(msg, _BotApiMessage):
                    await self._bot_api("deleteMessage", {
                        "chat_id": msg.chat_id, "message_id": msg.id})
                else:
                    await msg.delete()
            except Exception as exc:
                log.debug("auto-delete failed: %s", exc)
        asyncio.create_task(_delete())

    async def edit(self, msg: Any, text: str, force: bool = False,
                   retries: int = 5) -> None:
        from telethon.errors import FloodWaitError, MessageNotModifiedError

        jid = self._job_card_id(text)
        if jid is not None:
            self._panel_update(jid, text)
            return
        if msg is None:
            return
        self._remember_card(msg, text)
        now = time.time()
        if not force and now - self._last_edit.get(msg.id, 0) < self.settings.ui_secs:
            return
        for attempt in range(retries):
            try:
                await msg.edit(text, parse_mode="md",
                               buttons=self._buttons_for(text))
                self._last_edit[msg.id] = time.time()
                return
            except MessageNotModifiedError:
                return
            except FloodWaitError as exc:
                if force and attempt < retries - 1:
                    await asyncio.sleep(exc.seconds + 1)
                else:
                    return
            except Exception as exc:
                log.warning("edit() failed: %s", exc)
                return

    # -- queue -----------------------------------------------------------
    def enqueue(self, event: Any, dest: Path, meta: dict, priority: bool) -> bool:
        job_id = self.store.enqueue(meta, str(dest))
        if job_id is None:
            return False
        item = (event, str(dest), meta, job_id)
        self._known_pending_ids.add(job_id)
        if priority:
            self.queue.appendleft(item)
        else:
            self.queue.append(item)
        self._queue_event.set()
        return True

    def _recover_pending_added_after_startup(self) -> None:
        """Pick up jobs queued by the web panel while the bot is running."""
        for job in self.store.pending():
            job_id = job["id"]
            if job_id in self._known_pending_ids:
                continue
            if job["type"] not in DOWNLOADERS:
                log.warning("Skipping pending job #%s of unknown type %r",
                            job_id, job["type"])
                continue
            self._known_pending_ids.add(job_id)
            self.queue.append((None, job["dest"], job["meta"], job_id))
            log.info("Queued pending job #%s added from panel", job_id)
        if self.queue:
            self._queue_event.set()

    async def _worker(self, worker_no: int) -> None:
        while not self._stopping:
            if worker_no == 0:
                self.store.finalize_cancel_requests(set(self.active))
            self._recover_pending_added_after_startup()
            if not self.queue:
                self._queue_event.clear()
                if worker_no == 0:
                    self.store.finalize_cancel_requests(set(self.active))
                self._recover_pending_added_after_startup()
                try:
                    await asyncio.wait_for(self._queue_event.wait(), timeout=1.0)
                except TimeoutError:
                    continue
            if self._stopping or not self.queue:
                continue
            event, dest, meta, job_id = self.queue.popleft()
            # Register active BEFORE the get_messages await: in that
            # window the job was neither queued nor active, so
            # cancel/pause said "not found" and the job ran anyway.
            self.active[job_id] = {"task": None, "cancelled": False,
                                   "db_id": job_id,
                                   "paused": bool(meta.get("paused"))}
            try:
                if event is None and meta.get("chat_id") and meta.get("msg_id"):
                    try:
                        event = await self.tg.get_messages(
                            meta["chat_id"], ids=meta["msg_id"]
                        )
                    except Exception as exc:
                        log.warning("Job #%s: message recovery failed: %s",
                                    job_id, exc)
                info = self.active[job_id]
                if info.get("cancelled") or \
                        self.store.get_state(job_id) == "cancel-requested":
                    self.store.set_state(job_id, "cancelled")
                    continue
                # A pause pressed during recovery must survive
                # start_pending's meta write in _run.
                if info.get("paused"):
                    meta = {**meta, "paused": True}
                task = asyncio.create_task(self._run(event, dest, meta, job_id))
                info["task"] = task
                await task
            except asyncio.CancelledError:
                if self._stopping:
                    raise
            finally:
                self.active.pop(job_id, None)
                self._cards.pop(job_id, None)
                # Forget it so a panel Retry (failed/cancelled ->
                # pending) is picked up by the pending poller
                # instead of being skipped as already-known.
                self._known_pending_ids.discard(job_id)

    async def _cleanup_if_user_cancelled(self, ctx: JobContext, dest: str,
                                   job_id: int) -> None:
        """Delete partials for an explicit user cancel, at any stage.

        The downloader cleans up after itself when it sees the
        cancel; this covers stages it cannot (retry sleep, a GID
        removed externally). Idempotent; shutdown keeps partials.
        """
        if not ctx.user_cancelled():
            return
        job = self.store.get(job_id)
        merged = {**ctx.meta, **((job or {}).get("meta") or {})}
        for key in ("gid", "files", "qbit_hash"):  # ctx may hold newest ids
            if ctx.meta.get(key):
                merged[key] = ctx.meta[key]
        await asyncio.to_thread(
            cleanup_cancelled_job, getattr(self, "aria", None), dest,
            merged, qbit=client_from_env(self.env), env=self.env)

    async def _run(self, event: Any, dest: str, meta: dict, job_id: int) -> None:
        # Zero-restart config reload: panel-saved .env (engine,
        # Jellyfin, qBittorrent) applies from the next job without
        # restarting the bot. Channel ids / bot token still need a
        # restart (they are bound at startup).
        try:
            self.env = self.settings.env_values()
        except Exception as exc:
            log.warning("env reload failed, keeping old: %s", exc)
        downloader = DOWNLOADERS.get(meta.get("type", ""))
        if downloader is None:
            log.error("Job #%s has unknown type %r; marking failed",
                      job_id, meta.get("type"))
            self.store.set_state(job_id, "failed")
            return
        ctx = JobContext(
            job_id=job_id, event=event, dest=dest, meta=meta,
            settings=self.settings, store=self.store, aria=self.aria,
            tg=self.tg, active=self.active, reply=self.reply, edit=self.edit, delete_later=self._delete_later,
            env=self.env,
        )
        if not self.store.start_pending(job_id, meta):
            return
        for attempt in range(1, self.settings.max_retries + 1):
            try:
                if ctx.cancelled():
                    raise asyncio.CancelledError()
                check_disk(dest, self.settings.min_free_gb)
                await downloader(ctx)
                return
            except asyncio.CancelledError:
                if self._stopping and not ctx.user_cancelled():
                    # Leave it recoverable: restart re-queues pending jobs.
                    self.store.set_state(job_id, "pending")
                else:
                    await self._cleanup_if_user_cancelled(ctx, dest, job_id)
                    self.store.set_state(job_id, "cancelled")
                raise
            except Exception as exc:
                if ctx.cancelled():
                    await self._cleanup_if_user_cancelled(ctx, dest, job_id)
                    self.store.set_state(job_id, "cancelled")
                    raise asyncio.CancelledError() from exc
                log.warning("Job #%s attempt %s/%s: %s",
                            job_id, attempt, self.settings.max_retries, exc)
                if attempt < self.settings.max_retries:
                    try:
                        self._panel_update(job_id, card(
                            "🔁", f"Retrying {attempt}/{self.settings.max_retries}",
                            job_id, [f"⚠️ `{md_escape(exc)}`",
                                     "Retrying in 15s..."]))
                        # Sleep in slices: a cancel landing here (bot
                        # task-cancel or panel cancel-requested) used
                        # to leave the partial files behind, because
                        # no downloader was running to clean up.
                        for _ in range(30):
                            await asyncio.sleep(0.5)
                            if ctx.cancelled():
                                raise asyncio.CancelledError()
                    except asyncio.CancelledError:
                        if self._stopping and not ctx.user_cancelled():
                            self.store.set_state(job_id, "pending")
                        else:
                            await self._cleanup_if_user_cancelled(ctx, dest, job_id)
                            self.store.set_state(job_id, "cancelled")
                        raise
                else:
                    self.store.set_state(job_id, "failed")
                    await self.reply(event, card("❌", "Failed", job_id, [
                        f"⚠️ `{md_escape(exc)}`",
                        f"After {self.settings.max_retries} attempts.",
                    ]))
                    # Failed card stays (Kamalesh request).

    # -- command handling --------------------------------------------------
    async def handle(self, event: Any) -> None:
        if event.chat_id not in self.channel_ids:
            return
        parsed = parse_message(event.text or "", has_document=bool(event.document))

        if parsed.kind == "help":
            self._delete_later(await self.reply(event, HELP_TEXT), 60)
            return
        if parsed.kind == "menu":
            self._delete_later(await self.reply(event, self._menu_text()), 60)
            return
        if parsed.kind == "status":
            self._delete_later(await self.reply(event, self._status_text()), 30)
            return
        if parsed.kind == "control":
            await self._control(event, parsed.action or "cancel",
                                  parsed.target or "latest")
            return
        if parsed.kind == "set_folder":
            self.current_folder = self.settings.folder_path(parsed.folder or "movies")
            self._delete_later(await self.reply(
                event,
                f"📂 **Global folder →** `{self.current_folder.name}`\n"
                f"`{self.current_folder}`",
            ), 15)
            return
        if parsed.kind != "download":
            return

        dest = (self.settings.folder_path(parsed.folder)
                if parsed.folder else self.current_folder)
        dest.mkdir(parents=True, exist_ok=True)
        prefix = "🚀 **Priority**" if parsed.priority else "📥 **Queued**"

        if event.document:
            raw_name = next(
                (getattr(a, "file_name", None) for a in event.document.attributes
                 if hasattr(a, "file_name")), "",
            ) or ""
            kind = "torrent" if raw_name.lower().endswith(".torrent") else "file"
            meta = {"type": kind, "chat_id": event.chat_id, "msg_id": event.id}
            queued = self.enqueue(event, dest, meta, parsed.priority)
            dup = await self.reply(event, f"{prefix} → `{dest.name}`" if queued
                                   else "⚠️ Already in queue.")
            self._delete_later(dup, 10 if not queued else 15)
            return

        kind = classify_url(parsed.url or "")
        if not kind or not parsed.url:
            return
        meta = {"type": kind, "url": parsed.url,
                "chat_id": event.chat_id, "msg_id": event.id}
        icon = {"magnet": "🧲", "gdrive": "☁️", "http": "🌐"}[kind]
        queued = self.enqueue(event, dest, meta, parsed.priority)
        dup = await self.reply(event, f"{icon} {prefix} → `{dest.name}`" if queued
                               else "⚠️ Already in queue.")
        self._delete_later(dup, 10 if not queued else 15)

    def _menu_text(self) -> str:
        lines = [
            "🎛 **Pulse Menu**",
            "`──────────────────────────────`",
            f"🟢 Active `{len(self.active)}` · 🟡 Queued `{len(self.queue)}`"
            f" · 📂 Folder `{self.current_folder.name}`",
            "",
            "**Controls** — no job ID needed:",
            "⏸ `pause` · ▶️ `resume` · ❌ `cancel`  _(latest job)_",
            "↩️ Reply `pause`/`resume`/`cancel` to a progress card",
            "🌐 `pause all` · `resume all` · `cancel all`",
            "",
            "**Folders:** `/movies` `/series` `/anime` `/4k` `/songs`",
            "**Priority:** `/p <link>` · **Dashboard:** `status`",
            "",
            "Send a magnet, torrent, Drive/HTTP link or file to download.",
        ]
        return "\n".join(lines)

    async def _replied_job_id(self, event: Any) -> int | None:
        """Job id from the progress card this message replies to, if any."""
        import re
        try:
            replied = await event.get_reply_message()
        except Exception:
            return None
        if replied and replied.text:
            match = re.search(r"#(\d+)", replied.text)
            if match:
                return int(match.group(1))
        return None

    async def _control(self, event: Any, action: str, target: str) -> None:
        # Replying to a progress card targets that card's job.
        if target == "latest":
            replied_id = await self._replied_job_id(event)
            if replied_id is not None:
                target = str(replied_id)
        if action == "job":
            self._panel_action_job = int(target)
            await self._render_panel(force=True)
            return
        if action == "back":
            self._panel_action_job = None
            await self._render_panel(force=True)
            return
        self._panel_action_job = None
        if target == "all":
            ids = list(self.active) + [item[3] for item in self.queue]
            if not ids:
                self._delete_later(
                    await self.reply(event, "⚠️ Nothing active or queued."), 10)
                return
            for job_id in ids:
                await self._control_one(event, action, job_id, quiet=True)
            self._delete_later(await self.reply(
                event, f"{action.capitalize()} applied to "
                       f"{len(ids)} job(s)."), 10)
            return
        if target == "latest":
            if self.active:
                job_id = list(self.active)[-1]
            elif self.queue:
                job_id = self.queue[-1][3]
            else:
                self._delete_later(
                    await self.reply(event, "⚠️ Nothing active or queued."), 10)
                return
        else:
            job_id = int(target)
        await self._control_one(event, action, job_id)

    async def _control_one(self, event: Any, action: str, job_id: int,
                           quiet: bool = False) -> None:
        if action == "cancel":
            await self._cancel(event, job_id, quiet=quiet)
            return
        info = self.active.get(job_id)
        if info is None:
            if not quiet:
                self._delete_later(await self.reply(
                    event, f"⚠️ Job `#{job_id}` is not active "
                           "(queued jobs start automatically)."), 10)
            return
        info["paused"] = action == "pause"
        # Persist so a bot restart keeps the job paused. patch_meta
        # merges, so a concurrent gid/progress update is not clobbered
        # by a stale full-meta write.
        try:
            self.store.patch_meta(job_id, paused=info["paused"])
        except Exception as exc:
            log.warning("Could not persist pause state: %s", exc)
        qbit_hash = info.get("qbit_hash")
        if qbit_hash:
            try:
                client = client_from_env(self.env)
                if client is not None:
                    await asyncio.to_thread(
                        client.pause if action == "pause"
                        else client.resume, qbit_hash)
            except Exception as exc:
                log.warning("%s job #%s via qBittorrent failed: %s",
                            action, job_id, exc)
        gid = info.get("gid")
        if gid:
            try:
                await asyncio.to_thread(
                    self.aria.pause if action == "pause"
                    else self.aria.resume, gid)
            except Exception as exc:
                log.warning("%s job #%s via aria2 failed: %s", action, job_id, exc)
        process = info.get("process")
        if process is not None and process.returncode is None:
            import signal as _signal
            try:
                process.send_signal(_signal.SIGSTOP if action == "pause"
                                    else _signal.SIGCONT)
            except (ProcessLookupError, OSError):
                pass
        await self._refresh_card_buttons(job_id)
        if not quiet:
            icon = "⏸" if action == "pause" else "▶️"
            self._delete_later(await self.reply(
                event, f"{icon} **Job `#{job_id}` "
                       f"{'paused' if action == 'pause' else 'resumed'}.**"), 10)

    async def _cancel(self, event: Any, target: int, quiet: bool = False) -> None:
        info = self.active.get(target)
        if info is not None:
            info["cancelled"] = True
            info["paused"] = False
            try:  # persisted flag is shared truth (panel + bot)
                self.store.patch_meta(target, paused=False)
            except Exception:
                pass
            # Do NOT aria.remove() here: removing the GID first left
            # the watcher unable to learn its file paths, so partials
            # survived. The watcher captures paths, then removes;
            # the fallback below covers a stuck/absent watcher.
            process = info.get("process")
            if process is not None:
                try:
                    import signal as _signal
                    process.send_signal(_signal.SIGCONT)  # un-pause so it can die
                    process.terminate()
                    await asyncio.sleep(0.5)
                    process.kill()
                except (ProcessLookupError, OSError):
                    pass
            task = info.get("task")  # None during message recovery
            if task is not None:
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
            job = self.store.get(target)
            if job:
                meta = dict(job["meta"])
                if info.get("gid"):
                    meta["gid"] = info["gid"]
                if info.get("qbit_hash"):
                    meta["qbit_hash"] = info["qbit_hash"]
                await asyncio.to_thread(
                    cleanup_cancelled_job, getattr(self, "aria", None),
                    job["dest"], meta,
                    qbit=client_from_env(self.env), env=self.env)
            self.store.set_state(target, "cancelled")
            if not quiet:
                self._delete_later(await self.reply(
                    event, f"❌ **Job `#{target}` cancelled.**"), 10)
            return
        for item in list(self.queue):
            if item[3] == target:
                self.queue.remove(item)
                # Forget it so a later panel Retry (cancelled ->
                # pending) is picked up by the pending poller
                # instead of skipped as already-known.
                self._known_pending_ids.discard(target)
                self.store.set_state(target, "cancelled")
                if not quiet:
                    self._delete_later(await self.reply(
                        event, f"❌ **Job `#{target}` removed from queue.**"), 10)
                return
        if not quiet:
            self._delete_later(await self.reply(
                event, f"⚠️ Job `{target}` not found.\nUse `menu` or `status`."
            ), 10)

    def _status_text(self) -> str:
        try:
            downloads = [d for d in self.aria.get_all() if d.is_active]
        except Exception as exc:
            log.debug("status: aria2 unavailable: %s", exc)
            downloads = []
        lines = [
            "📊 **JellyfinBot — Dashboard**",
            "`──────────────────────────────`",
            f"🟢 **Workers** `{len(self.active)} / {self.settings.max_workers}` active",
            f"🟡 **Queue** `{len(self.queue)}` waiting",
            f"✅ **Done** `{self.store.done_count()}` total completed",
            f"📂 **Folder** `{self.current_folder.name}`",
        ]
        warnings = _performance_warnings()
        if warnings:
            lines += ["", "⚠️ **PERFORMANCE WARNINGS** ⚠️"]
            lines += [f"• `{w}`" for w in warnings]
            lines.append("Fix: `pip install cryptg uvloop`")
        if self.active:
            lines += ["", "`──────────────────────────────`",
                      "🟢 **Active jobs** _(cancel with this id)_:"]
            lines += [f"  • `#{job_id}`" for job_id in list(self.active)]
        if downloads:
            lines += ["", "`──────────────────────────────`",
                      "📥 **aria2c Active Downloads:**"]
            for d in downloads:
                if d.total_length:
                    pct = d.completed_length / d.total_length * 100
                    remaining = (d.total_length - d.completed_length) / (d.download_speed + 0.001)
                    peers = getattr(d, "connections", 0) or 0
                    lines += [
                        f"\n  📄 `{md_escape(d.name)}`",
                        f"  `{bar(pct)}`",
                        f"  **{pct:.1f}%** · `{human_size(d.completed_length)}`"
                        f" / `{human_size(d.total_length)}`",
                        f"  ⚡ `{human_size(d.download_speed)}/s`  ⏱ `{eta_str(remaining)}`"
                        + (f"  🟢 `{peers}p`" if peers else ""),
                    ]
                else:
                    lines.append(f"\n  📄 `{md_escape(d.name)}` — ⏳ resolving...")
        if self.queue:
            lines += ["", "`──────────────────────────────`",
                      "🟡 **Queued** _(use DB id shown here to cancel)_:"]
            for _event, _dest, meta, job_id in list(self.queue):
                label = meta.get("url", meta.get("type", "?"))
                lines.append(f"  • `#{job_id}` — `{md_escape(str(label)[:50])}`")
        return "\n".join(lines)

    # -- lifecycle ---------------------------------------------------------
    async def run(self) -> None:
        from telethon import events

        try:
            pruned = self.store.prune_old(500)
            if pruned:
                log.info("Pruned %s old finished job row(s)", pruned)
        except Exception as exc:
            log.warning("Job prune failed: %s", exc)
        recovered = self.store.recover_running()
        if recovered:
            log.info("Reset %s interrupted job(s) to pending", recovered)
        # Client must be connected before workers recover Telegram messages.
        await self.tg.start(phone=self.phone)
        me = await self.tg.get_me()
        self.owner_id = getattr(me, "id", None)
        if self.bot_token:
            try:
                me_bot = await self._bot_api("getMe", {})
                self._bot_poll_task = asyncio.create_task(self._bot_poll())
                log.info("BotFather companion @%s running; inline buttons on",
                         me_bot.get("username"))
            except Exception as exc:
                log.warning("BotFather companion failed (%s); "
                            "falling back to text controls", exc)
                self.bot_token = ""
        log.info("Bot running; listening on %s chat(s)", len(self.channel_ids))

        pending = self.store.pending()
        for job in pending:
            if job["type"] in DOWNLOADERS:
                self.queue.append((None, job["dest"], job["meta"], job["id"]))
                self._known_pending_ids.add(job["id"])
            else:
                log.warning("Skipping pending job #%s of unknown type %r",
                            job["id"], job["type"])
        if pending:
            log.info("Recovered %s interrupted job(s)", len(pending))
            self._queue_event.set()

        self.tg.add_event_handler(
            self.handle, events.NewMessage(chats=self.channel_ids)
        )
        from .config import load_panel_settings
        worker_count = load_panel_settings(
            self.settings.data_dir).get("workers", self.settings.max_workers)
        workers = [
            asyncio.create_task(self._worker(i))
            for i in range(worker_count)
        ]
        try:
            await self.tg.run_until_disconnected()
        finally:
            self._stopping = True
            if getattr(self, "_bot_poll_task", None) is not None:
                self._bot_poll_task.cancel()
                await asyncio.gather(self._bot_poll_task,
                                     return_exceptions=True)
            self._queue_event.set()
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self.store.close()

    def request_stop(self) -> None:
        self._stopping = True
        asyncio.ensure_future(self.tg.disconnect())


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        log.warning("uvloop not installed; using the default event loop")

    settings = Settings()
    settings.ensure_dirs()
    ensure_aria2_daemon(settings, settings.env_values().get("ARIA2_SECRET", ""))
    service = BotService(settings)

    async def _amain() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, service.request_stop)
            except NotImplementedError:
                pass
        # SIGHUP = reload /data/.env now (panel save_jellyfin /
        # save_qbittorrent). Without a handler SIGHUP would kill
        # the bot; the panel watchdog would restart it, but a
        # clean reload keeps in-flight jobs untouched.
        def _reload_env() -> None:
            try:
                service.env = service.settings.env_values()
                log.info("Config reloaded via SIGHUP")
            except Exception as exc:
                log.warning("SIGHUP env reload failed: %s", exc)
        try:
            loop.add_signal_handler(signal.SIGHUP, _reload_env)
        except (NotImplementedError, AttributeError):
            pass
        await service.run()

    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
