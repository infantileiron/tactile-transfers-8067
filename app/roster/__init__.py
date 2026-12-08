"""点径站 18:00-18:30 换乘段值守清单生成子系统。

业务口径（与调度需求一一对应）：

* 一个值守窗口内，把 ``guide_pool``（默认 24）名引导员分到在 scope 内、
  未封闭的换乘段（默认 18 个）；临停/临时封闭段一律 ``guides=0``。
* 核验回执有「整团登记」与「拆成个人的多张登记」两种形态；聚合只认
  ``(segment_id, team_id)`` 下的人数，与回执张数/形态无关，因此同一支队伍
  按团或按拆分登记，得到的清单完全相同。
* 同一 ``receipt_id`` 的重放只计一次；跨稿补录迟到回执时按全量批次重算，
  已确认人数不会被重复累加。
* 分配方向由调度策略 ``priority`` 决定：``large_first``（大团多的段优先保人，
  小团多的段只保留兜底人手）或 ``small_first``（调度改保小团一侧）。
* 每稿是不可变快照；:class:`~app.roster.board.DraftBoard` 维护上一稿/新稿，
  切换是一次性原子决策：要么沿用当前稿，要么采纳新稿，决策终态不可重复。

只使用标准库，热路径为单次遍历 + 紧凑累加。
"""

from app.roster.allocate import allocate_guides
from app.roster.aggregate import aggregate, merge_receipt_batches
from app.roster.board import Draft, DraftBoard
from app.roster.benchmark import BenchmarkReport, memory_probe, run_benchmark, workload
from app.roster.model import (
    DEFAULT_GUIDE_POOL,
    DEFAULT_LARGE_GROUP_SIZE,
    DEFAULT_WINDOW_END,
    DEFAULT_WINDOW_START,
    PRIORITY_LARGE,
    PRIORITY_SMALL,
    RosterConfig,
    SegmentSpec,
    normalize_priority,
    parse_request,
)
from app.roster.pipeline import RosterBatch, build_roster, ingest_batch, plan_roster
from app.roster.planner import RosterPlanner, planning_signature, roster_checksum

# 常见命名别名，便于以不同入口习惯调用同一套实现。
generate_roster = build_roster
allocate_staff = allocate_guides
normalize_receipts = aggregate
RosterService = RosterPlanner

__all__ = [
    "allocate_guides",
    "aggregate",
    "merge_receipt_batches",
    "Draft",
    "DraftBoard",
    "BenchmarkReport",
    "memory_probe",
    "run_benchmark",
    "workload",
    "DEFAULT_GUIDE_POOL",
    "DEFAULT_LARGE_GROUP_SIZE",
    "DEFAULT_WINDOW_END",
    "DEFAULT_WINDOW_START",
    "PRIORITY_LARGE",
    "PRIORITY_SMALL",
    "RosterConfig",
    "SegmentSpec",
    "normalize_priority",
    "parse_request",
    "RosterBatch",
    "ingest_batch",
    "plan_roster",
    "RosterPlanner",
    "RosterService",
    "build_roster",
    "generate_roster",
    "allocate_staff",
    "normalize_receipts",
    "roster_checksum",
    "planning_signature",
]

__version__ = "1.0.0"
