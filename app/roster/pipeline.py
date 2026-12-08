"""两阶段清单流水线。

业务上回执是持续核验/登记的批次数据，而值守清单是调度在生成时刻从
**已归一化的批次**上排出的产物；补录迟到回执或临时封闭段后「同批回执
重跑」以及草稿切换查询，重复执行的是规划阶段。因此拆成：

* :func:`ingest_batch`：单遍归一化 80k 回执（去重、团/拆分等价聚合），
  产出紧凑的 :class:`RosterBatch`，之后原始回执即可释放；
* :func:`plan_roster`：在批次的段构成统计上做策略分配与清单渲染，
  复杂度 O(段数 + 名额·可分配段数)，80k/520 规模下为亚毫秒级，
  这正是「清单第 95 百分位」所度量的重复操作；
* :func:`build_roster`：一次性 ``ingest + plan``，供 CLI 与外部调用。

两个阶段都不保存跨调用的累计计数：每次规划都是纯函数，重跑同一批次
得到同一清单（checksum 稳定），不会重复增加已确认人数。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Collection, Mapping

from app.roster.aggregate import aggregate
from app.roster.allocate import allocation_map, allocate_guides, segment_demand
from app.roster.model import RosterConfig, parse_request, normalize_priority
from app.roster.planner import ROSTER_SCHEMA, _render_row, roster_checksum


@dataclass(frozen=True)
class RosterBatch:
    """归一化后的一个回执批次（规划阶段的输入）。"""

    config: RosterConfig
    segments: list[Any]
    aggregated: dict[str, Any]
    batch_id: str | None
    scan: dict[str, Any]

    @property
    def segment_stats(self) -> list[dict[str, Any]]:
        return self.aggregated["segments"]


def ingest_batch(
    payload: Mapping[str, Any],
    config: RosterConfig | None = None,
    *,
    backend: str = "auto",
    strict_segments: bool = True,
) -> RosterBatch:
    """解析请求并完成回执归一化（重活在这一步）。"""

    parsed_config, segments, receipts, batch_id = parse_request(payload)
    if config is not None:
        parsed_config = config
    aggregated = aggregate(
        segments,
        receipts,
        large_group_size=parsed_config.large_group_size,
        strict_segments=strict_segments,
        backend=backend,
    )
    scan = {
        "segments_catalog": len(aggregated["segments"]),
        "receipt_rows": aggregated["totals"]["receipt_rows"],
        "unique_receipts": aggregated["totals"]["unique_receipts"],
        "duplicate_receipts": aggregated["totals"]["duplicate_receipts"],
        "unverified_receipts": aggregated["totals"]["unverified_receipts"],
    }
    return RosterBatch(
        config=parsed_config,
        segments=segments,
        aggregated=aggregated,
        batch_id=batch_id,
        scan=scan,
    )


def _effective_config(
    batch: RosterBatch,
    config: RosterConfig | None,
    priority: str | None,
) -> RosterConfig:
    cfg = config or batch.config
    if priority is not None:
        cfg = RosterConfig(
            guide_pool=cfg.guide_pool,
            priority=normalize_priority(priority),
            large_group_size=cfg.large_group_size,
            floor_per_open_segment=cfg.floor_per_open_segment,
            window_start=cfg.window_start,
            window_end=cfg.window_end,
        )
    return cfg


def plan_roster(
    batch: RosterBatch,
    config: RosterConfig | None = None,
    *,
    priority: str | None = None,
    closures: Collection[str] | None = None,
) -> dict[str, Any]:
    """从归一化批次生成清单（纯函数；同批次重跑结果一致）。

    ``priority`` / ``closures`` 可在不重新归一化回执的情况下覆盖调度策略与
    封闭段，用于同批重跑、草稿对比与一次性切换前的预览。
    """

    cfg = _effective_config(batch, config, priority)

    stats = batch.segment_stats
    if closures:
        closure_set = {str(c) for c in closures}
        stats = [
            {**stat, "closed": True} if stat["segment_id"] in closure_set else stat
            for stat in stats
        ]

    roster_stats = [stat for stat in stats if stat["in_scope"]]
    guides_by_row, trace = allocate_guides(roster_stats, cfg)
    allocations = allocation_map(roster_stats, guides_by_row)

    rows = [
        _render_row(
            stat,
            guides,
            segment_demand(stat, cfg.priority) if not stat["closed"] else 0,
        )
        for stat, guides in zip(roster_stats, guides_by_row)
    ]

    scope_totals = {
        "segments": len(roster_stats),
        "open_segments": sum(1 for row in rows if row["status"] == "open"),
        "closed_segments": sum(1 for row in rows if row["status"] == "closed"),
        "receipts": sum(row["receipts"] for row in rows),
        "duplicate_receipts": sum(row["duplicate_receipts"] for row in rows),
        "teams": sum(row["teams"] for row in rows),
        "people": sum(row["people"] for row in rows),
        "large_teams": sum(row["large_teams"] for row in rows),
        "small_teams": sum(row["small_teams"] for row in rows),
        "large_people": sum(row["large_people"] for row in rows),
        "small_people": sum(row["small_people"] for row in rows),
        "guides": int(sum(guides_by_row)),
        "unallocated_guides": trace["unallocated_guides"],
    }

    roster: dict[str, Any] = {
        "schema": ROSTER_SCHEMA,
        "batch_id": batch.batch_id,
        "window": {"start": cfg.window_start, "end": cfg.window_end},
        "policy": {
            "guide_pool": cfg.guide_pool,
            "priority": cfg.priority,
            "large_group_size": cfg.large_group_size,
            "floor_per_open_segment": cfg.floor_per_open_segment,
            "team_weight": 10,
            "algorithm": "d_hondt_marginal_greedy_v1",
        },
        "scan": dict(batch.scan),
        "totals": scope_totals,
        "segments": rows,
        "allocations": allocations,
    }
    roster["checksum"] = roster_checksum(roster)
    return roster


def build_roster(
    payload: Mapping[str, Any],
    config: RosterConfig | None = None,
    *,
    strict_segments: bool = True,
    backend: str = "auto",
) -> dict[str, Any]:
    """一次性从请求生成清单：``ingest_batch`` + ``plan_roster``。"""

    batch = ingest_batch(
        payload, config, backend=backend, strict_segments=strict_segments
    )
    # 请求里的 closures/priority 已在解析阶段进入 SegmentSpec/config，
    # 这里直接按批次配置规划即可。
    return plan_roster(batch)
