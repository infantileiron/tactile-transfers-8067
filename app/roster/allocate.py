"""引导员分配算法。

口径：

* 封闭段（``closed=True``）与不在 scope 内的段一律分配 0，不参与分配；
* 对所有在 scope 且开放的段先给兜底人手 ``floor_per_open_segment``（默认 1，
  对应「十八个换乘段」每段至少一人）；
* 剩余名额按调度选定的压力指标做逐席边际分配：每一轮把下一名引导员分给
  ``pressure / (已分配数 + 1)`` 最大的段（d'Hondt 式最大商数），天然满足
  名额总数精确、边际收益递减、结果确定可复现；
* ``large_first``（默认）压力只由大团构成驱动：
  ``demand = 10 * large_teams + large_people``，于是大团多的段优先保人，
  只有小团的段停在兜底人手（尽量少占人手）；
* ``small_first`` 是调度反过来先保小团一侧的策略：
  ``demand = 10 * small_teams + small_people``。

分配是段级纯函数，输入只含聚合后的队伍构成，与回执形态/张数无关。
"""

from __future__ import annotations

from typing import Any

from app.roster.model import PRIORITY_LARGE, PRIORITY_SMALL, RosterConfig

#: 每个「团」在人数之外额外计入的协调压力权重（团是现场调度单位）。
TEAM_WEIGHT = 10


def segment_demand(stat: Mapping[str, Any], priority: str) -> int:
    """返回某段在指定策略下的整数压力分（越大越优先）。"""
    if priority == PRIORITY_SMALL:
        return TEAM_WEIGHT * int(stat["small_teams"]) + int(stat["small_people"])
    if priority == PRIORITY_LARGE:
        return TEAM_WEIGHT * int(stat["large_teams"]) + int(stat["large_people"])
    # normalize_priority 已在解析层校验；这里防御性回退到大团口径。
    return TEAM_WEIGHT * int(stat["large_teams"]) + int(stat["large_people"])


def allocate_guides(
    segment_stats: list[dict[str, Any]],
    config: RosterConfig,
) -> tuple[list[int], dict[str, Any]]:
    """对清单段逐段给出引导员数。

    ``segment_stats`` 是 :func:`app.roster.aggregate.aggregate` 产出的段统计
    （顺序即清单顺序）。返回 ``(guides_by_row, trace)``，其中
    ``guides_by_row`` 与输入行一一对应且总和恰为 ``config.guide_pool``
    （存在至少一个可分配开放段时）。
    """

    priority = config.priority
    pool = config.guide_pool
    guides = [0] * len(segment_stats)

    allocatable = [
        idx for idx, stat in enumerate(segment_stats)
        if stat.get("in_scope") and not stat.get("closed")
    ]
    trace: dict[str, Any] = {
        "priority": priority,
        "guide_pool": pool,
        "allocatable_segments": len(allocatable),
        "floor_per_segment": config.floor_per_open_segment,
        "demand": {str(segment_stats[i]["segment_id"]): segment_demand(segment_stats[i], priority)
                   for i in allocatable},
        "rounds": 0,
    }

    if not allocatable or pool <= 0:
        trace["assigned"] = 0
        trace["unallocated_guides"] = pool
        return guides, trace

    m = len(allocatable)
    floor = config.floor_per_open_segment
    if floor > 0 and pool >= m * floor:
        for idx in allocatable:
            guides[idx] = floor
        remaining = pool - m * floor
    else:
        # 名额不足以给每个可分配段兜底（如 520 段共享小池子）：
        # 不设兜底，全部名额走边际竞争。
        floor = 0
        trace["floor_per_segment"] = 0
        remaining = pool

    # 逐席分配。M、R 在业务口径下很小（18 段 / 24 人）；即使放大到
    # 520 段也只是 O(pool * M) 的轻量循环。
    for _ in range(remaining):
        best_idx = -1
        best_num = -1  # 比较 demand/(guides+1)，用整数交叉相乘保证精确
        best_den = 1
        for idx in allocatable:
            demand = trace["demand"][str(segment_stats[idx]["segment_id"])]
            den = guides[idx] + 1
            if best_idx == -1:
                best_idx, best_num, best_den = idx, demand, den
                continue
            # demand/den 与 best_num/best_den 比较
            left = demand * best_den
            right = best_num * den
            if left > right:
                best_idx, best_num, best_den = idx, demand, den
            elif left == right:
                # 边际商数完全相等时的确定性公平 tie-break：优先已分人手更少
                # 的段；仍相同则保留先扫描到的段（allocatable 按清单顺序）。
                if guides[idx] < guides[best_idx]:
                    best_idx, best_num, best_den = idx, demand, den
        guides[best_idx] += 1
        trace["rounds"] += 1

    assigned = sum(guides)
    trace["assigned"] = assigned
    trace["unallocated_guides"] = pool - assigned
    return guides, trace


def allocation_map(
    segment_stats: list[dict[str, Any]], guides: list[int]
) -> dict[str, int]:
    return {
        str(stat["segment_id"]): guide
        for stat, guide in zip(segment_stats, guides)
        if stat.get("in_scope")
    }
