"""Scheduler fairness and outage-backoff regression checks."""

from pathlib import Path
import sys

PLUGIN = Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"
sys.path.insert(0, str(PLUGIN))

from dispatch_policy import (  # noqa: E402
    SCAN_RUNTIME_BUDGET_SECONDS,
    TRANSIENT_PT_COOLDOWN_SECONDS,
    rotated_plans,
    scan_budget_exhausted,
    transient_cooldown_until,
    interleave_candidates,
)


def test_scan_has_bounded_time_slice():
    assert not scan_budget_exhausted(100.0, 100.0 + SCAN_RUNTIME_BUDGET_SECONDS - 1)
    assert scan_budget_exhausted(100.0, 100.0 + SCAN_RUNTIME_BUDGET_SECONDS)


def test_each_bucket_gets_first_turn():
    plans = [("new", 5), ("recent", 5), ("classic", 5), ("random", 5)]
    first = [rotated_plans(plans, 30, index * 1800)[0][0] for index in range(4)]
    assert first == ["new", "recent", "classic", "random"]


def test_annual_and_random_take_turns_first():
    assert interleave_candidates(['a1', 'a2'], ['r1', 'r2'], True) == ['a1', 'r1', 'a2', 'r2']
    assert interleave_candidates(['a1', 'a2'], ['r1', 'r2'], False) == ['r1', 'a1', 'r2', 'a2']
    assert interleave_candidates(['a1'], [], False) == ['a1']


def test_outage_pause_is_shorter_than_rate_limit_pause():
    assert 0 < TRANSIENT_PT_COOLDOWN_SECONDS < 3600
    assert transient_cooldown_until(0, 1000) == 1000 + TRANSIENT_PT_COOLDOWN_SECONDS
    assert transient_cooldown_until(5000, 1000) == 5000


def test_annual_queue_not_blocked_by_random_scan_lock():
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
    section = source.split("    def process_download_queue(self)", 1)[1].split("    def ", 1)[0]
    assert "self._running_lock.locked()" not in section
    assert "cls._pt_request_lock" in source
