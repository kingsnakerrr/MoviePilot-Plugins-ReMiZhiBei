"""下载前检查种子中的电影文件，避免把多片合集当成单片。"""

from pathlib import PurePath
import re

VIDEO_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg", ".iso"}

_EXTRA_RE = re.compile(
    r"(?i)(^|[._ /\\-])("
    r"sample|trailer|teaser|promo|featurette|featurettes|bonus|extra|extras|"
    r"behind[\s._-]*the[\s._-]*scenes?|deleted[\s._-]*scenes?|interview|interviews|"
    r"making[\s._-]*of|menu|clip|clips|pv|cm|ncop|nced|"
    r"预告|花絮|访谈|特辑|幕后|删减|彩蛋"
    r")([._ /\\-]|$)"
)

_SPLIT_PART_RE = re.compile(r"(?i)(?:^|[._\s-])(?:cd|disc|disk|part|pt)\s*0?[1-4](?:$|[._\s-])")


def _is_multipart_single_movie(videos) -> bool:
    """Allow standard multi-disc / CD1-CD2 / Part1-Part2 splits of a single film."""
    if not (2 <= len(videos) <= 4):
        return False
    return all(_SPLIT_PART_RE.search(path.stem) for path in videos)


def validate_movie_files(paths, expected_year=None):
    """返回拒绝原因；不能确定是单部电影时保守拒绝。"""
    if not paths:
        return "种子文件清单为空，无法在下载前核对"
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
    # 允许 2-3 个视频（常见于剧场版+导演剪辑版等多版本单部电影，或未按常规命名的单条花絮）；
    # 超过 3 个视频且非标准分盘时仍按合集拦截。
    if len(videos) > 3 and not _is_multipart_single_movie(videos):
        return f"种子含 {len(videos)} 个视频文件，疑似合集/多片，未作为单片下载"
    try:
        year = int(str(expected_year)[:4])
    except (TypeError, ValueError):
        year = 0
    if year:
        years = [int(value) for value in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", videos[0].name)]
        if years and all(abs(value - year) > 1 for value in years):
            return f"正片文件年份 {years[0]} 与目标 {year} 不符，未自动下载"
    return None
