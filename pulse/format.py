"""Small formatting helpers for Telegram progress cards (stdlib only)."""

from __future__ import annotations


def bar(pct: float) -> str:
    """Return a 20-cell progress bar for a percentage."""
    pct = max(0.0, min(100.0, pct))
    filled = int(pct // 5)
    return "▰" * filled + "▱" * (20 - filled)


def human_size(num_bytes: float | None) -> str:
    """Format a byte count like ``1.25 GB``."""
    value = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} PB"


# Backwards-compatible short name used by the original code.
sz = human_size


def eta_str(secs: float) -> str:
    """Format a duration in seconds as ``45s`` / ``3m 5s`` / ``1h 2m``."""
    total = int(max(0, secs))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {(total % 3600) // 60}m"


def card(icon: str, title: str, job_id: int, rows: list[str]) -> str:
    """Render a Telegram status card. Display id == DB id so ``cancel <id>`` matches."""
    header = f"{icon} **{title}** · `#{job_id}`"
    body = "\n".join(f"  {row}" for row in rows)
    return f"{header}\n`──────────────────────────────`\n{body}"


def md_escape(text: object) -> str:
    """Keep names from breaking Telethon markdown parse_mode."""
    return str(text or "").replace("`", "'").replace("*", "·")
