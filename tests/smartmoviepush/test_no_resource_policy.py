"""「无资源」判定与冷却策略的单元测试。"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"))

import no_resource_policy as policy


def rec(kind, hours_ago=0.0, scope="s1", age_days=1000, misses=1):
    return {
        "tmdb_id": 1,
        "kind": kind,
        "checked_at": (datetime.now() - timedelta(hours=hours_ago)).isoformat(timespec="seconds"),
        "scope": scope,
        "age_days": age_days,
        "misses": misses,
    }


def test_classify_distinguishes_empty_from_filtered():
    # 站点一条都没返回 -> 真的没资源
    assert policy.classify(0, 0) == policy.NO_RELEASE
    # 站点有种子，但过滤后为空 -> 规则拒绝，不是没资源
    assert policy.classify(15, 0) == policy.FILTERED
    # 正常匹配
    assert policy.classify(15, 2) == ""


def test_filtered_record_expires_quickly():
    fresh = rec(policy.FILTERED, hours_ago=0.1)
    old = rec(policy.FILTERED, hours_ago=5)
    assert policy.is_blocked(fresh, "s1") is True
    # 45 分钟后应自动放回候选池，而不是永久跳过
    assert policy.is_blocked(old, "s1") is False


def test_filtered_record_invalidated_when_rules_change():
    blocked = rec(policy.FILTERED, hours_ago=0.1, scope="old-scope")
    # 规则/站点变了，结论立即失效
    assert policy.is_blocked(blocked, "new-scope") is False


def test_no_release_record_still_expires():
    fresh = rec(policy.NO_RELEASE, hours_ago=1, age_days=100)
    expired = rec(policy.NO_RELEASE, hours_ago=9, age_days=100)
    assert policy.is_blocked(fresh, "s1") is True
    assert policy.is_blocked(expired, "s1") is False


def test_old_movie_gets_longer_cooldown_but_not_permanent():
    # 老片冷却 18 小时：10 小时内仍跳过
    old_recent = rec(policy.NO_RELEASE, hours_ago=10, age_days=2000)
    assert policy.is_blocked(old_recent, "s1") is True
    # 超过 18 小时自动放回候选池，不会永久封存
    old_expired = rec(policy.NO_RELEASE, hours_ago=20, age_days=2000)
    assert policy.is_blocked(old_expired, "s1") is False
    # 更久也不会再被拦住
    older = rec(policy.NO_RELEASE, hours_ago=60, age_days=2000)
    assert policy.is_blocked(older, "s1") is False


def test_transient_error_is_never_treated_as_no_resource():
    item = rec(policy.TRANSIENT, hours_ago=0.05)
    assert policy.is_blocked(item, "s1") is True
    assert policy.is_blocked(rec(policy.TRANSIENT, hours_ago=1), "s1") is False


def test_prune_drops_expired_and_keeps_active():
    items = [rec(policy.NO_RELEASE, hours_ago=1), rec(policy.FILTERED, hours_ago=10)]
    kept = policy.prune(items, "s1")
    assert len(kept) == 1 and kept[0]["kind"] == policy.NO_RELEASE


def test_legacy_record_without_kind_is_not_permanent():
    legacy = {"tmdb_id": 9, "last_resource_check": "2020-01-01T00:00:00"}
    # 缺 kind 的旧记录不视为永久封锁
    assert policy.is_blocked(legacy, "s1") is False


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
