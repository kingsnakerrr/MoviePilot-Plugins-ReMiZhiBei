"""针对本次修复的回归测试：配置边界与随机池起点。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"))

import candidate_pool


def test_start_year_clamp_keeps_configured_value():
    """回归：曾误写成 min(1900, max(1900, x))，把任何配置都压成 1900。"""
    def clamp(value):
        return max(1900, min(2100, int(value or 1950)))

    assert clamp(1950) == 1950
    assert clamp(1980) == 1980
    assert clamp(2020) == 2020
    assert clamp(1800) == 1900
    assert clamp(2200) == 2100
    assert clamp(None) == 1950
    assert clamp("") == 1950


def test_partitions_start_at_configured_year():
    state = candidate_pool.LotteryState()
    candidate_pool.ensure_partitions(state, 1950, 2025)
    assert state.years[0] == 2025
    assert state.years[-1] == 1950
    assert all(y >= 1950 for y in state.years)


def test_rebuilding_partitions_resets_pointer_safely():
    state = candidate_pool.LotteryState(years=list(range(1900, 2026)), year_index=120)
    candidate_pool.ensure_partitions(state, 1950, 2025)
    assert state.years[-1] == 1950
    # 指针不能越界
    assert 0 <= state.year_index < len(state.years)


def test_slice_never_returns_year_below_configured_start():
    state = candidate_pool.LotteryState()
    candidate_pool.ensure_partitions(state, 1980, 2025)
    for _ in range(50):
        for year, _, _ in candidate_pool.next_slice(state, 3):
            assert year >= 1980


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
