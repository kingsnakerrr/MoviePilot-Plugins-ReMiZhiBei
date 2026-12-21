"""下载前检查种子中的电影文件，避免把多片合集当成单片。"""

from pathlib import PurePath
import re

VIDEO_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg"}
DISC_SUFFIXES = {".iso", ".img", ".mdf", ".nrg"}
_DISC_DIR_RE = re.compile(r"(?i)(?:^|/)(?:bdmv|certificate|video_ts|audio_ts)(?:/|$)")

_EXTRA_RE = re.compile(
    r"(?i)(^|[._ /\\-])("
    r"sample|trailer|teaser|promo|featurette|featurettes|bonus|extra|extras|"
    r"behind[\s._-]*the[\s._-]*scenes?|deleted[\s._-]*scenes?|interview|interviews|"
    r"making[\s._-]*of|menu|clip|clips|pv|cm|ncop|nced|"
    r"预告|花絮|访谈|特辑|幕后|删减|彩蛋"
    r")([._ /\\-]|$)"
)

_SPLIT_PART_RE = re.compile(r"(?i)(?:^|[._\s-])(?:cd|disc|disk|part|pt)\s*0?[1-4](?:$|[._\s-])")
_EDITION_RE = re.compile(r"(?i)(?:director'?s?[\s._-]*cut|extended|theatrical|unrated|imax|remastered|special[\s._-]*edition|终极版|导演剪辑|加长版|剧场版)")
_NON_YEAR_NUM_RE = re.compile(
    r"(?i)(?:\d{3,4}\s*[x×*]\s*\d{3,4}|\d{3,4}[pi]\b|\d{3,5}\s*kbps\b|[xh]\.?26[45]\b)"
)


def _extract_years(filename: str):
    cleaned = _NON_YEAR_NUM_RE.sub(" ", str(filename or ""))
    return [int(v) for v in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", cleaned)]


def _is_multipart_single_movie(videos) -> bool:
    """Allow standard multi-disc / CD1-CD2 / Part1-Part2 splits of a single film."""
    if not (2 <= len(videos) <= 4):
        return False
    return all(_SPLIT_PART_RE.search(path.stem) for path in videos)


def validate_movie_files(paths, expected_year=None, imdb_matched=False):
    """返回拒绝原因；不能确定是单部电影时保守拒绝。"""
    if not paths:
        return "种子文件清单为空，无法在下载前核对"
    for name in paths:
        norm = str(name).replace("\\", "/")
        path = PurePath(norm)
        if path.suffix.lower() in DISC_SUFFIXES:
            return f"种子含原盘镜像文件（{path.suffix.lower()}），已硬拦截，未自动下载"
        if _DISC_DIR_RE.search(norm):
            return "种子含蓝光/DVD 原盘目录结构（BDMV/VIDEO_TS），已硬拦截，未自动下载"
    videos = []
    for name in paths:
        path = PurePath(str(name).replace("\\", "/"))
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        if _EXTRA_RE.search(str(path)):
            continue
        videos.append(path)
    if not videos:
        return "种子没有可识别的正片视频，未自动下载"
    if len(videos) > 3 and not _is_multipart_single_movie(videos):
        return f"种子含 {len(videos)} 个视频文件，疑似合集/多片，未作为单片下载"
    if 2 <= len(videos) <= 3 and not _is_multipart_single_movie(videos):
        per_file_years = []
        for v in videos:
            ys = _extract_years(v.name)
            if ys:
                per_file_years.append(ys[0])
        distinct_years = sorted(set(per_file_years))
        if len(distinct_years) >= 2 and (distinct_years[-1] - distinct_years[0]) >= 1:
            return f"种子含多部不同年份影片（{distinct_years}），疑似合集，未作为单片下载"
        if not any(_EDITION_RE.search(v.stem) for v in videos):
            stems = [re.sub(r"[\W_]+", "", v.stem.lower())[:12] for v in videos]
            if len(set(stems)) == len(stems) and any(s1 and s2 and s1[:4] != s2[:4] for s1 in stems for s2 in stems):
                return f"种子含 {len(videos)} 个不同名称正片文件，疑似合集，未作为单片下载"

    try:
        year = int(str(expected_year)[:4])
    except (TypeError, ValueError):
        year = 0
    if year:
        years = _extract_years(videos[0].name)
        max_diff = 3 if imdb_matched else 2
        if years and all(abs(value - year) > max_diff for value in years):
            return f"正片文件年份 {years[0]} 与目标 {year} 不符，未自动下载"
    return None
