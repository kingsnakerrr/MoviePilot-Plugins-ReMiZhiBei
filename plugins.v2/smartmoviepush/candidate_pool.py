"""TMDB 随机候选池。

设计目标（0.9.79 起）：
- 不再只抽取 TMDB 少数固定页，导致候选池被推送去重/无资源记录逐步耗尽。
- 用「年份 + 排序」切成互不重叠的分区，按分区轮转，长时间才能遍历一遍全库。
- 分区游标与每轮抽中的片单持久化，重启后继续，避免每轮重复同一批电影。
- 纯函数 + 显式状态，便于单元测试。

TMDB discover 限制：单个查询最多 500 页（1 万条）。因此按年份切片是官方推荐的做法。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# 排序方式：混合使用，避免只看到"最热门"或"最高分"的同一批片。
SORT_MODES: Tuple[str, ...] = (
    "popularity.desc",
    "vote_count.desc",
    "vote_average.desc",
)

# TMDB 单分区最大页数
MAX_PAGE = 500


@dataclass
class LotteryState:
    """可序列化到插件数据的随机池状态。"""

    # 年份分区，按顺序轮转（例如 1970..今年）
    years: List[int] = field(default_factory=list)
    # 下一个要抽取的分区下标
    year_index: int = 0
    # 每个 (年份, 排序) 组合下一个要读的页码
    page_cursor: Dict[str, int] = field(default_factory=dict)
    # 最近抽中过的 TMDB ID，用于轮内去重与回访间隔
    recent: List[int] = field(default_factory=list)
    # 已经完整遍历过的分区数量（用于统计与 UI 展示）
    sweeps: int = 0

    def to_dict(self) -> dict:
        return {
            "years": list(self.years),
            "year_index": int(self.year_index),
            "page_cursor": dict(self.page_cursor),
            "recent": list(self.recent),
            "sweeps": int(self.sweeps),
        }

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "LotteryState":
        data = data or {}
        years = [int(y) for y in (data.get("years") or []) if isinstance(y, (int, str)) and str(y).isdigit()]
        cursor = {}
        for key, value in (data.get("page_cursor") or {}).items():
            try:
                cursor[str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue
        recent = []
        for value in data.get("recent") or []:
            try:
                recent.append(int(value))
            except (TypeError, ValueError):
                continue
        return cls(
            years=years,
            year_index=max(0, int(data.get("year_index") or 0)),
            page_cursor=cursor,
            recent=recent[-500:],
            sweeps=max(0, int(data.get("sweeps") or 0)),
        )


def build_year_partitions(start_year: int = 1950, end_year: Optional[int] = None,
                          now_year: Optional[int] = None) -> List[int]:
    """生成降序年份分区（优先近年高资源命中影片，再逐步向早期经典扩展）；默认到去年，避免大量未上映条目。"""
    current = int(now_year or end_year or 0)
    end = int(end_year or (current - 1 if current else 1950))
    if end < start_year:
        end = start_year
    return list(range(end, int(start_year) - 1, -1))


def ensure_partitions(state: LotteryState, start_year: int, end_year: int) -> LotteryState:
    years = build_year_partitions(start_year, end_year)
    if state.years != years:
        state.years = years
        state.year_index = 0
    return state


def next_slice(state: LotteryState, batch: int = 5) -> List[Tuple[int, str, int]]:
    """取出接下来要请求的 (年份, 排序, 页码) 列表。

    按年份轮转，每个年份下三种排序轮流使用；页码向后推进并在 1..MAX_PAGE 内循环。
    这样每轮都会落在与上一轮不同的区间，长期覆盖整个年份/排序空间。
    """
    if not state.years:
        return []
    batch = max(1, int(batch))
    plan: List[Tuple[int, str, int]] = []
    guard = 0
    while len(plan) < batch and guard < batch * 12:
        guard += 1
        year = state.years[state.year_index % len(state.years)]
        mode_pos = state.page_cursor.get(f"mode:{year}", 0)
        mode = SORT_MODES[mode_pos % len(SORT_MODES)]
        state.page_cursor[f"mode:{year}"] = mode_pos + 1
        key = f"page:{year}:{mode}"
        page = state.page_cursor.get(key, 1)
        if page > MAX_PAGE:
            page = 1
        state.page_cursor[key] = page + 1
        plan.append((year, mode, page))
        # 每个年份连续取 3 个排序各一页后，换下一年份
        if mode_pos % len(SORT_MODES) == len(SORT_MODES) - 1:
            state.year_index = (state.year_index + 1) % len(state.years)
            if state.year_index == 0:
                state.sweeps += 1
    return plan


def _field(item, name, default=None):
    """兼容 MediaInfo 对象与 TMDB 原始 dict。"""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def filter_and_shuffle(items: Iterable, min_score: float, min_votes: int,
                       now_year: int, recent_ids: Sequence[int],
                       rng: Optional[random.Random] = None) -> List:
    """按评分/投票过滤，并剔除近期已抽过的片，最后打散。"""
    rng = rng or random.Random()
    recent = {int(x) for x in recent_ids or []}
    result = []
    seen = set()
    for media in items or []:
        tmdb_id = _field(media, "tmdb_id") or _field(media, "id")
        if not tmdb_id:
            continue
        try:
            tmdb_id = int(tmdb_id)
        except (TypeError, ValueError):
            continue
        if tmdb_id in seen or tmdb_id in recent:
            continue
        try:
            score = float(_field(media, "vote_average") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score < float(min_score):
            continue
        info = _field(media, "tmdb_info") or (media if isinstance(media, dict) else {})
        try:
            votes = int(info.get("vote_count") or _field(media, "vote_count") or 0)
        except (TypeError, ValueError):
            votes = 0
        if votes < int(min_votes):
            continue
        # 未上映/未来年份不进随机池
        year = str(_field(media, "year") or _field(media, "release_date") or "")[:4]
        if year.isdigit() and int(year) > now_year:
            continue
        seen.add(tmdb_id)
        result.append(media)
    rng.shuffle(result)
    return result
