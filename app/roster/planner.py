"""清单序列化、校验和与规划签名等纯函数。

实际的 ``请求 -> 清单`` 编排在 :mod:`app.roster.pipeline`（两阶段：
``ingest_batch`` 归一化 + ``plan_roster`` 分配渲染）。本模块保留确定性
JSON 编码、checksum、形态等价签名与行渲染，供流水线和草稿板复用。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

ROSTER_SCHEMA = "dianjing-roster/1"
CHECKSUM_FIELDS = ("checksum",)


def canonical_bytes(value: Any) -> bytes:
    """确定性 JSON 编码（排序键、紧凑分隔、拒绝 NaN），用于校验和。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def roster_checksum(roster: Mapping[str, Any]) -> str:
    """对清单内容（剔除既有 checksum 字段）计算 sha256。"""
    content = {key: value for key, value in roster.items() if key not in CHECKSUM_FIELDS}
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


#: 与「人手分配」有关的行字段；回执张数/去重计数属于录入形态，不参与
#: 团登记 vs 拆分登记的等价判定。
PLAN_ROW_FIELDS = (
    "segment_id", "status", "guides", "demand_score", "teams", "people",
    "large_teams", "small_teams", "large_people", "small_people",
)
PLAN_TOTAL_FIELDS = (
    "segments", "open_segments", "closed_segments", "teams", "people",
    "large_teams", "small_teams", "large_people", "small_people",
    "guides", "unallocated_guides",
)


def planning_signature(roster: Mapping[str, Any]) -> str:
    """只对分配口径（策略、段构成、人手数）求摘要。

    同一支队伍按整团或拆成个人登记时，回执张数不同但本签名必须相同；
    封闭段、迟到人数等业务变化会改变签名。
    """

    core = {
        "policy": roster["policy"],
        "allocations": roster["allocations"],
        "totals": {key: roster["totals"][key] for key in PLAN_TOTAL_FIELDS},
        "segments": [
            {key: row[key] for key in PLAN_ROW_FIELDS} for row in roster["segments"]
        ],
    }
    return hashlib.sha256(canonical_bytes(core)).hexdigest()


def render_row(stat: Mapping[str, Any], guides: int, demand: int) -> dict[str, Any]:
    """把聚合段统计 + 分配结果渲染为清单行（JSON 可序列化）。"""
    return {
        "segment_id": stat["segment_id"],
        "name": stat["name"],
        "kind": stat["kind"],
        "status": "closed" if stat["closed"] else "open",
        "guides": guides,
        "demand_score": demand,
        "receipts": stat["unique_receipts"],
        "duplicate_receipts": stat["duplicate_receipts"],
        "teams": stat["teams"],
        "people": stat["people"],
        "large_teams": stat["large_teams"],
        "small_teams": stat["small_teams"],
        "large_people": stat["large_people"],
        "small_people": stat["small_people"],
    }


# 向后兼容的私有别名（pipeline 与早期测试可能引用）。
_render_row = render_row


def build_roster(
    payload: Mapping[str, Any],
    config: Any = None,
    *,
    strict_segments: bool = True,
) -> dict[str, Any]:
    """一次性生成清单；实现见 :func:`app.roster.pipeline.build_roster`。"""

    from app.roster.pipeline import build_roster as _build_roster

    return _build_roster(payload, config, strict_segments=strict_segments)


class RosterPlanner:
    """无状态计算的薄封装；两阶段入口见 :mod:`app.roster.pipeline`。"""

    def __init__(self, config: Any = None) -> None:
        self.config = config

    def build(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return build_roster(payload, self.config)

    @staticmethod
    def checksum(roster: Mapping[str, Any]) -> str:
        return roster_checksum(roster)
