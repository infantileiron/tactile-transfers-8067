"""顶层便捷入口：等价于 :mod:`app.roster`。

便于以 ``import roster`` 或 ``python roster.py`` 方式使用值守清单子系统；
规范包位置是 ``app/roster/``。
"""

from app.roster import *  # noqa: F401,F403
from app.roster import (  # noqa: F401
    BenchmarkReport,
    Draft,
    DraftBoard,
    RosterBatch,
    RosterConfig,
    RosterPlanner,
    RosterService,
    SegmentSpec,
    aggregate,
    allocate_guides,
    allocate_staff,
    build_roster,
    generate_roster,
    ingest_batch,
    merge_receipt_batches,
    normalize_priority,
    normalize_receipts,
    parse_request,
    plan_roster,
    planning_signature,
    roster_checksum,
    run_benchmark,
    workload,
)
from app.roster.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
