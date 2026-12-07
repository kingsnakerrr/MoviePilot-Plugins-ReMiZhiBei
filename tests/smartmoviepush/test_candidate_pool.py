"""随机池分区轮转的单元测试（不依赖 MoviePilot 宿主）。"""

import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"))

import candidate_pool


class FakeMedia:
    def __init__(self, tmdb_id, score=7.0, votes=500, year="2015"):
        self.tmdb_id = tmdb_id
        self.vote_average = score
        self.vote_count = votes
        self.year = year
        self.tmdb_info = {"vote_count": votes}


def test_state_roundtrip_keeps_cursor():
    state = candidate_pool.LotteryState.from_dict({
        "years": [2001, 2002],
        "year_index": 1,
        "page_cursor": {"page:2001:popularity.desc": 7},
        "recent": [11, 12],
        "sweeps": 3,
    })
    restored = candidate_pool.LotteryState.from_dict(state.to_dict())
    assert restored.years == [2001, 2002]
    assert restored.year_index == 1
    assert restored.page_cursor["page:2001:popularity.desc"] == 7
    assert restored.recent == [11, 12]
    assert restored.sweeps == 3


def test_next_slice_advances_and_covers_all_years():
    state = candidate_pool.LotteryState(
        years=[2001, 2002, 2003], year_index=0)
    seen = set()
    for _ in range(30):
        plan = candidate_pool.next_slice(state, batch=3)
        assert len(plan) == 3
        for year, sort_by, page in plan:
            assert year in state.years
            assert sort_by in candidate_pool.SORT_MODES
            assert 1 <= page <= candidate_pool.MAX_PAGE
            seen.add(year)
    # 30 次取 90 个分区，必须覆盖所有年份，不能只停留在第一年
    assert seen == {2001, 2002, 2003}


def test_next_slice_pages_stay_within_tmdb_limit():
    state = candidate_pool.LotteryState(years=[1999], year_index=0)
    state.page_cursor["page:1999:popularity.desc"] = candidate_pool.MAX_PAGE + 5
    plan = candidate_pool.next_slice(state, batch=3)
    assert all(1 <= page <= candidate_pool.MAX_PAGE for _, _, page in plan)


def test_filter_drops_recent_and_low_votes():
    items = [FakeMedia(1), FakeMedia(2), FakeMedia(3, votes=1),
             FakeMedia(4, score=3.0), FakeMedia(5, year="2099")]
    result = candidate_pool.filter_and_shuffle(
        items, min_score=6.0, min_votes=100, now_year=2026,
        recent_ids=[1], rng=random.Random(1))
    ids = sorted(m.tmdb_id for m in result)
    assert ids == [2], ids


def test_filter_returns_everything_after_recent_cleared():
    items = [FakeMedia(7), FakeMedia(8)]
    result = candidate_pool.filter_and_shuffle(
        items, min_score=6.0, min_votes=100, now_year=2026,
        recent_ids=[], rng=random.Random(2))
    assert sorted(m.tmdb_id for m in result) == [7, 8]


def test_partitions_default_to_last_year():
    years = candidate_pool.build_year_partitions(2000, now_year=2026)
    assert years[0] == 2025
    assert years[-1] == 2000
    assert years == sorted(set(years), reverse=True)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
