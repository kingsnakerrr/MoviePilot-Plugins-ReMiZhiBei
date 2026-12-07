"""不依赖 MoviePilot 的整季判定规则，便于单独测试。"""

import re
from datetime import date
from pathlib import PurePosixPath
from typing import Callable, Dict, Iterable, Set
from urllib.parse import urlsplit


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".m2ts", ".flv"}
EXTRA_VIDEO_PATTERN = re.compile(
    r"(?i)(?:^|[._ /\[\]()\-])("
    r"ncop\d*|nced\d*|op\d*|ed\d*|pv\d*|cm\d*|menu\d*|sample|trailer|teaser|preview|promo|"
    r"bonus|extra|extras|featurette|featurettes|behind[\s._-]*the[\s._-]*scenes?|"
    r"interview|interviews|making[\s._-]*of|creditless|"
    r"特典|花絮|预告|访谈|特辑|幕后"
    r")(?:[._ /\[\]()\-]|$)"
)
CHINESE_SUBTITLE_PATTERN = re.compile(
    r"(?i)(?:中文字幕|简体字幕|繁体字幕|简繁字幕|中英字幕|内封中字|内嵌中字|外挂中字|"
    r"简中|繁中|简繁|中英双语|chs|cht|zh[-_. ]?(?:cn|tw|hans|hant)|chinese[ ._-]*sub)"
)
SEASON_PATTERN = re.compile(r"(?i)(?:^|[^a-z0-9])(?:s(?:eason)?[ ._-]*0*(\d{1,2})|第[ ._-]*0*(\d{1,2})[ ._-]*季)(?=[^0-9]|$)")
EPISODE_PATTERN = re.compile(r"(?i)(?:e(?:p(?:isode)?)?[ ._-]*0*(\d{1,3})|第[ ._-]*0*(\d{1,3})[ ._-]*[集话])(?=[^0-9]|$)")
EPISODE_RANGE = re.compile(r"(?i)e(?:p)?[ ._-]*0*(\d{1,3})(?!\d)\s*[-~]\s*(?:e(?:p)?[ ._-]*)?0*(\d{1,3})(?![\da-z])")
YEAR_PATTERN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def normalize_present_episodes(expected: Iterable[int], present: Iterable[int]) -> Set[int]:
    """Normalize Emby libraries that number episodes continuously across seasons.

    Some anime metadata stores S02 as E63-E136 instead of E01-E74.  Treat that
    as a complete season only when the count is exact and the returned numbers
    are one contiguous range; a genuinely incomplete season stays incomplete.
    """
    wanted = {int(value) for value in expected or []}
    found = {int(value) for value in present or []}
    if wanted.issubset(found) or not wanted or len(found) != len(wanted):
        return found
    ordered = sorted(found)
    if ordered == list(range(ordered[0], ordered[0] + len(ordered))):
        return set(wanted)
    return found


def release_year_matches(title: str, files: Iterable[str], year: int, required: bool = False) -> bool:
    """Reject a same-title remake when its torrent does not identify the target year."""
    target = str(year or "")
    years = set(YEAR_PATTERN.findall(" ".join([str(title or ""), *map(str, files or [])])))
    return target in years if years else not required


def has_chinese_subtitle_signal(title: str, description: str, labels, files: Iterable[str]) -> bool:
    """只接受资源说明或字幕文件里明确的中文字幕标记；无法核实则不下载。"""
    text = " ".join((str(title or ""), str(description or ""), " ".join(map(str, labels or []))))
    if CHINESE_SUBTITLE_PATTERN.search(text):
        return True
    return any(PurePosixPath(str(path)).suffix.lower() in {".srt", ".ass", ".ssa", ".vtt", ".sub"}
               and CHINESE_SUBTITLE_PATTERN.search(str(path)) for path in files or [])


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def completed_seasons(detail: dict, fetch_season: Callable[[int], dict], today: date = None) -> Dict[int, Set[int]]:
    """只认可 TMDB 季详情里集数齐、每集播出日期已过的正式季度。"""
    today = today or date.today()
    result = {}
    next_episode = (detail or {}).get("next_episode_to_air") or {}
    next_season = next_episode.get("season_number")
    for row in (detail or {}).get("seasons") or []:
        try:
            number = int(row.get("season_number"))
            count = int(row.get("episode_count") or 0)
        except (ValueError, TypeError, AttributeError):
            continue
        if number < 1 or count < 1 or count > 1000 or str(next_season) == str(number):
            continue
        if not (air_date := _date(row.get("air_date"))) or air_date > today:
            continue
        season_detail = fetch_season(number) or {}
        episodes = season_detail.get("episodes") or []
        if len(episodes) != count:
            continue
        seen = set()
        complete = True
        for episode in episodes:
            try:
                episode_number = int(episode.get("episode_number"))
            except (ValueError, TypeError, AttributeError):
                complete = False
                break
            aired = _date(episode.get("air_date"))
            if not aired or aired > today or episode_number < 1:
                complete = False
                break
            seen.add(episode_number)
        if complete and seen == set(range(1, count + 1)):
            result[number] = seen
    return result


def next_missing_season(expected: dict, missing: dict):
    """仅允许从 S01 起逐季入库；前一季未完整入库时不能推荐后一季。"""
    for season in range(1, max(expected, default=0) + 1):
        if season not in expected:
            return None
        if season in missing:
            return season
    return None


def torrent_title_matches_season(title: str, season: int) -> bool:
    """标题明确写了别的季度时跳过；无季度标记仍交给种子文件清单核验。"""
    matches = {int(next(group for group in match.groups() if group is not None))
               for match in SEASON_PATTERN.finditer(str(title or ""))}
    return not matches or season in matches


def telegram_poster_url(value: str) -> str:
    """用较小的公开海报缩略图，让 Telegram 直接抓取，不在插件内下载图片。"""
    url = str(value or "").strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.netloc == "image.tmdb.org":
        url = url.replace("/t/p/original/", "/t/p/w342/").replace("/t/p/w500/", "/t/p/w342/")
    return url


def torrent_episode_coverage(files: Iterable[str]) -> Dict[int, Set[int]]:
    """从种子内视频文件名/父目录识别明确的季集号；无法识别就不猜测。"""
    coverage: Dict[int, Set[int]] = {}
    for raw in files or []:
        path = PurePosixPath(str(raw).replace("\\", "/"))
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        season_match = SEASON_PATTERN.search(path.name)
        if not season_match:
            for parent in reversed(path.parts[:-1]):
                season_match = SEASON_PATTERN.search(parent)
                if season_match:
                    break
        if not season_match:
            continue
        season = int(next(group for group in season_match.groups() if group is not None))
        if season < 1:
            continue
        episodes = set()
        for match in EPISODE_PATTERN.finditer(path.stem):
            episodes.add(int(next(group for group in match.groups() if group is not None)))
        for match in EPISODE_RANGE.finditer(path.stem):
            first, last = map(int, match.groups())
            if 1 <= first <= last <= 1000:
                episodes.update(range(first, last + 1))
        if episodes:
            coverage.setdefault(season, set()).update(episodes)
    return coverage


def aired_seasons(detail: dict, fetch_season: Callable, today: date = None) -> Dict[int, Set[int]]:
    """Known, already aired episodes only; unknown dates are never guessed."""
    today = today or date.today()
    result = {}
    for row in (detail or {}).get('seasons') or []:
        number = int(row.get('season_number') or 0)
        if number <= 0:
            continue
        episodes = (fetch_season(number) or {}).get('episodes') or []
        known = {int(ep['episode_number']) for ep in episodes
                 if int(ep.get('episode_number') or 0) > 0
                 and _date(ep.get('air_date')) and _date(ep['air_date']) <= today}
        if known:
            result[number] = known
    return result


def safe_torrent_coverage(files: Iterable[str], wanted: dict, single_only: bool = False) -> dict:
    """Fail closed for unparsed/duplicate/extraneous videos; a single means one episode.

    For season packs, ignore standard anime/Blu-ray extras (NCOP/NCED/PV/CM/Menu/Extras/Sample)
    so valid BDRip season packs are not rejected just for bundling creditless OP/EDs.
    """
    coverage = {}
    videos = 0
    for raw in files or []:
        path_str = str(raw).replace("\\", "/")
        if PurePosixPath(path_str).suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        part = torrent_episode_coverage([raw])
        if not part:
            if not single_only and EXTRA_VIDEO_PATTERN.search(path_str):
                continue
            return {}
        videos += 1
        for season, episodes in part.items():
            if season not in wanted or not episodes <= set(wanted[season]):
                return {}
            if episodes & coverage.get(season, set()):
                return {}
            coverage.setdefault(season, set()).update(episodes)
    if single_only:
        return coverage if videos == 1 and sum(map(len, coverage.values())) == 1 else {}
    return coverage if coverage and all(coverage[s] == set(wanted[s]) for s in coverage) else {}
