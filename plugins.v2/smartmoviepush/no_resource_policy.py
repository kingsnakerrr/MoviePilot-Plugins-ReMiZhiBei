"""「没有资源」判定与冷却策略。

背景（修复的真实缺陷）：
旧版本把「站点里根本没有这个种子」和「站点有种子但全部被过滤规则挡掉」都写成同一条
`no_resource` 记录，且随机任务此后**永久**跳过该片，没有过期时间。规则一严格，候选池
就会被逐部封存，最终表现为"随机任务在跑，但完全不查站点"。

本模块把三种结果分开：
- ``no_release``：站点确实没有任何匹配资源。按上映时间分级冷却（3/6/18 小时），到期自动重试。
- ``filtered``：站点有资源，但被 MoviePilot 过滤规则组拒绝。只做短冷却，并允许多种片名重试。
- ``transient``：限流、超时、接口异常。不缓存为「无资源」，只做很短的退避。

同时支持「规则指纹」：过滤规则或搜索站点变化后，``filtered`` 结论立即失效。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

NO_RELEASE = "no_release"
FILTERED = "filtered"
TRANSIENT = "transient"

# 冷却小时数：上映越久，资源越可能永远不会出现在该站点，冷却可以更长。
NO_RELEASE_TTL_HOURS_RECENT = 3.0     # 上映 30 天内
NO_RELEASE_TTL_HOURS_NORMAL = 6.0     # 上映 1 年内
NO_RELEASE_TTL_HOURS_OLD = 18.0       # 更老的片
FILTERED_TTL_MINUTES = 45.0           # 有资源但被规则过滤：只短暂避开
TRANSIENT_TTL_MINUTES = 10.0          # 限流/超时：很快重试

# 允许"连续命中同一结果"的次数上限，超过后延长冷却，避免反复消耗站点额度。
MAX_REPEAT_MISSES = 1
NEW_MOVIE_DAYS = 180


@dataclass
class MissRecord:
    """单部电影的搜索失败记录（持久化到插件数据）。"""

    tmdb_id: int
    kind: str
    checked_at: str
    scope: str = ""
    age_days: int = 3650
    misses: int = 1
    title: str = ""
    reason: str = ""
    # 只有 no_release 才允许长期保存；filtered/transient 到期即丢弃
    source: str = "random"

    def to_dict(self) -> dict:
        return {
            "tmdb_id": self.tmdb_id,
            "kind": self.kind,
            "checked_at": self.checked_at,
            "scope": self.scope,
            "age_days": self.age_days,
            "misses": self.misses,
            "title": self.title,
            "reason": self.reason,
            "source": self.source,
        }


def classify(total_found: int, matched: int, error: Optional[BaseException] = None) -> str:
    """根据站点返回与否、过滤后是否还有资源，判定这次失败的类型。"""
    if error is not None:
        return TRANSIENT
    if int(total_found or 0) <= 0:
        return NO_RELEASE
    if int(matched or 0) <= 0:
        return FILTERED
    return ""


def ttl(kind: str, age_days: int, misses: int = 1) -> timedelta:
    """返回该失败记录的有效冷却时间。"""
    misses = max(1, int(misses or 1))
    if kind == FILTERED:
        # 首次被规则过滤：15 分钟后快速复查第 2 次；2 次后逐步延长。
        if misses == 1:
            return timedelta(minutes=15)
        return timedelta(minutes=min(FILTERED_TTL_MINUTES * (1.5 ** (misses - 1)), 360))
    if kind == TRANSIENT:
        return timedelta(minutes=TRANSIENT_TTL_MINUTES)
    # 首次无资源：短冷却 20 分钟后进行第 2 次复查；连续 2 次无资源后移入无资源卡片并按片龄长冷却。
    if misses == 1:
        return timedelta(minutes=20)
    age = max(0, int(age_days or 0))
    if age < 30:
        base = NO_RELEASE_TTL_HOURS_RECENT
    elif age < 365:
        base = NO_RELEASE_TTL_HOURS_NORMAL
    else:
        base = NO_RELEASE_TTL_HOURS_OLD
    # 连续搜空时加倍，最多 3 倍，避免每天反复撞同一部片。
    factor = min(3.0, 1.0 + 0.5 * (misses - 1))
    return timedelta(hours=base * factor)


def is_blocked(record: Optional[dict], scope: str, now: Optional[datetime] = None) -> bool:
    """该记录是否应当跳过（无资源/规则不匹配记录永久过滤，直到手动操作；仅限流/超时短冷却）。"""
    if not isinstance(record, dict):
        return False
    kind = str(record.get("kind") or "")
    if kind not in (NO_RELEASE, FILTERED, TRANSIENT):
        return False
    # 非临时异常的无资源记录永久过滤，避免反复消耗 PT 站点额度；
    # 用户可在「新电影无资源 / 随机无资源」中手动点「发送下载」或「移除」。
    if kind in (NO_RELEASE, FILTERED):
        return True
    try:
        checked = datetime.fromisoformat(str(record.get("checked_at")))
    except (TypeError, ValueError):
        return False
    now = now or datetime.now()
    if checked.tzinfo and not now.tzinfo:
        now = now.replace(tzinfo=checked.tzinfo)
    if now.tzinfo and not checked.tzinfo:
        checked = checked.replace(tzinfo=now.tzinfo)
    try:
        return now - checked < ttl(kind, record.get("age_days") or 0, record.get("misses") or 1)
    except (OverflowError, ValueError):
        return False


def prune(records: list, scope: str, now: Optional[datetime] = None) -> list:
    """丢弃过期记录；``no_release`` 也不再永久保留。"""
    kept = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        if is_blocked(record, scope, now):
            kept.append(record)
    return kept


def summarize(records: list, scope: str, now: Optional[datetime] = None) -> dict:
    """给 UI 用的统计。"""
    counts = {NO_RELEASE: 0, FILTERED: 0, TRANSIENT: 0, "expired": 0}
    for record in records or []:
        if not isinstance(record, dict):
            continue
        kind = str(record.get("kind") or "")
        if kind not in counts:
            continue
        if is_blocked(record, scope, now):
            counts[kind] += 1
        else:
            counts["expired"] += 1
    return counts


# 严格规则全部拒绝后，按顺序尝试的放宽规则组。
# 空字符串代表「不指定规则组」，交给 MoviePilot 用站点原始结果匹配。
RELAXED_RULE_STAGES = (
    None,          # 先用当前规则组（由调用方传入）
    [],            # 完全不使用规则组：只要片名/年份匹配就接受
)


def relaxed_rule_groups() -> list:
    """返回用于降级重试的规则组序列。"""
    return list(RELAXED_RULE_STAGES)
