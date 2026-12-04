"""Shared duration parsing and expiry formatting helpers for Dhwani."""

from __future__ import annotations

import re

DURATION_TOKEN_RE = re.compile(r"(\d+)([dhms])", re.IGNORECASE)
UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


def parse_duration(raw: str | None) -> int | None:
    """Parse shorthand durations like 10m, 2h, 1d, 30s, or 1h30m into seconds."""
    if not raw:
        return None
    clean = raw.strip().lower()
    if not clean:
        return None
    matches = DURATION_TOKEN_RE.findall(clean)
    if not matches:
        return None
    reconstructed = "".join(f"{num}{unit}" for num, unit in matches)
    if reconstructed != clean:
        return None
    total = sum(int(num) * UNIT_SECONDS[unit] for num, unit in matches)
    return total if total > 0 else None


def split_duration_and_reason(
    duration: str | None,
    reason: str | None,
    *,
    default_seconds: int | None = None,
    default_label: str | None = None,
    default_reason: str = "No reason provided.",
) -> tuple[int | None, str | None, str]:
    """Return (seconds, duration_label, clean_reason). Folds non-duration text into reason."""
    if duration is None:
        return (
            default_seconds,
            default_label,
            (reason or "").strip()[:200] or default_reason,
        )

    secs = parse_duration(duration)
    if secs is not None:
        return (
            secs,
            duration.strip().lower(),
            (reason or "").strip()[:200] or default_reason,
        )

    combined = f"{duration} {reason or ''}".strip()[:200]
    return default_seconds, default_label, combined or default_reason


def format_expiry(expires_at: int | None) -> str:
    """Format a Unix timestamp expiry for Discord cards."""
    return f"<t:{expires_at}:R> (<t:{expires_at}:T>)" if expires_at else "Indefinite"
