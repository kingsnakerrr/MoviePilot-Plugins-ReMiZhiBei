"""Parse legacy successful submissions into per-category download history."""

import re


SUBMITTED = re.compile(r"^(?P<title>.+?) (?P<manual>手动确认，)?已提交完整季度：(?P<seasons>.+)$")
SEASON = re.compile(r"S\d{2}")
LANES = {"random", "annual", "anime"}


def legacy_submission(row: dict):
    """Only successful plugin log entries are backfilled; never infer a download from a recommendation."""
    if not isinstance(row, dict) or row.get("type") not in LANES:
        return None
    match = SUBMITTED.match(str(row.get("message") or ""))
    if not match:
        return None
    seasons = list(dict.fromkeys(SEASON.findall(match.group("seasons"))))
    if not seasons:
        return None
    return {"lane": row["type"], "title": match.group("title"), "seasons": seasons,
            "submitted_at": str(row.get("time") or ""),
            "mode": "manual" if match.group("manual") else "auto",
            "download_id": "", "site_name": "", "seeders": None, "poster": "", "legacy": True}
