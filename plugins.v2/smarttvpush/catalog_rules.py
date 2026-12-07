"""Pure formatting helpers for the TMDB-backed Japanese animation catalog."""

from datetime import date


def anime_seasons(detail: dict, today: date = None) -> list:
    """Show announced and airing seasons without claiming an unfinished one is complete."""
    today = today or date.today()
    next_episode = detail.get("next_episode_to_air") or {}
    next_season = next_episode.get("season_number")
    regular = [row for row in detail.get("seasons") or []
               if 1 <= int(row.get("season_number") or 0) < 99]
    latest_regular = max((int(row.get("season_number")) for row in regular), default=0)
    last_air_date = str(detail.get("last_air_date") or "")
    try:
        days_since_last = (today - date.fromisoformat(last_air_date)).days
    except ValueError:
        days_since_last = 9999
    recently_airing = bool(detail.get("in_production")) and 0 <= days_since_last <= 120
    result = []
    for season in regular:
        number = int(season.get("season_number") or 0)
        air_date = str(season.get("air_date") or "")
        if air_date and air_date > today.isoformat():
            state = "未开播"
        elif number == next_season or (next_season is None and number == latest_regular and recently_airing):
            state = "更新中"
        else:
            state = "已播出"
        result.append({"number": number, "label": f"S{number:02d}",
                       "episodes": int(season.get("episode_count") or 0), "state": state})
    return sorted(result, key=lambda row: row["number"])
