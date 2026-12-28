"""Single Telegram panel card: rendering + keyboards (pure)."""
from __future__ import annotations
import re

MAX_JOBS = 8
MAX_LEN = 3800

def job_name(text: str, job_id: int) -> str:
    m = re.search(r"📄 `([^`]+)`", text or "")
    return (m.group(1) if m else f"Job #{job_id}").strip()

def is_final(text: str) -> bool:
    return any(w in (text or "") for w in ("Complete", "Failed", "Cancelled", "Skipped"))

def panel_text(jobs: dict[int, dict]) -> str:
    if not jobs:
        return "🎛 **Pulse Panel**\nNo downloads yet. Send a magnet, link or file."
    active = [j for j in jobs.values() if not j.get("final")]
    final = [j for j in jobs.values() if j.get("final")]
    lines = ["🎛 **Pulse Panel**",
             f"▶️ {len(active)} active · ✅/❌ {len(final)} finished", ""]
    shown = list(jobs.values())[-MAX_JOBS:]
    if len(jobs) > MAX_JOBS:
        lines.append(f"…and {len(jobs)-MAX_JOBS} earlier job(s) summarised in web panel.\n")
    for j in shown:
        lines.append(j["text"].strip())
        lines.append("")
    lines.append("Tap a download name below to pause/resume or cancel.")
    out = "\n".join(lines).strip()
    return out[:MAX_LEN] + ("\n…" if len(out) > MAX_LEN else "")

def panel_keyboard(jobs: dict[int, dict]) -> dict | None:
    rows = []
    for job_id, j in list(jobs.items())[-MAX_JOBS:]:
        if j.get("final"):
            continue
        name = (j.get("name") or f"Job #{job_id}")[:48]
        rows.append([{"text": f"🎬 {name}", "callback_data": f"pulse:job:{job_id}"}])
    return {"inline_keyboard": rows} if rows else None

def action_keyboard(job_id: int, paused: bool) -> dict:
    toggle = ({"text": "▶️ Resume", "callback_data": f"pulse:resume:{job_id}"}
              if paused else
              {"text": "⏸ Pause", "callback_data": f"pulse:pause:{job_id}"})
    return {"inline_keyboard": [[toggle,
        {"text": "❌ Cancel", "callback_data": f"pulse:cancel:{job_id}"}],
        [{"text": "⬅️ Back", "callback_data": "pulse:back:0"}]]}
