"""Seeder threshold regression tests independent of the MoviePilot host."""

from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"))

from seed_policy import enough_seeders


def test_threshold_accepts_exact_limit():
    assert enough_seeders(SimpleNamespace(seeders=10), 10)
    assert not enough_seeders(SimpleNamespace(seeders=9), 10)


def test_missing_and_invalid_counts_fail_closed():
    for value in (None, "", "unknown", -1):
        assert not enough_seeders(SimpleNamespace(seeders=value), 10)
    assert not enough_seeders(None, 10)


def test_zero_disables_threshold():
    assert enough_seeders(None, 0)
    assert enough_seeders(SimpleNamespace(seeders=0), 0)
