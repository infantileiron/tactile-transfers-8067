"""领域常量、配置与请求解析。

输入是普通 JSON 解码后的 ``dict``（也接受程序化构造的等价映射）。解析层对
常见字段别名宽容（``id``/``receipt_id``、``team``/``team_id`` 等），但对
类型错误、未知段、非法策略等严格报错，错误类型为
:class:`app.roster.errors.RosterValidationError`。
"""

from __future__ import annotations

from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from typing import Any

from app.roster.errors import RosterValidationError

DEFAULT_WINDOW_START = "18:00"
DEFAULT_WINDOW_END = "18:30"
DEFAULT_GUIDE_POOL = 24
DEFAULT_TRANSFER_SEGMENTS = 18
#: 队伍人数 >= 该阈值记为「大团」，否则为「小团」；调度可按现场口径调整。
DEFAULT_LARGE_GROUP_SIZE = 8

PRIORITY_LARGE = "large_first"
PRIORITY_SMALL = "small_first"

#: 策略名别名：兼容英文枚举、中文口径与简写。
PRIORITY_ALIASES: dict[str, str] = {
    PRIORITY_LARGE: PRIORITY_LARGE,
    "large": PRIORITY_LARGE,
    "large_groups": PRIORITY_LARGE,
    "large_group_first": PRIORITY_LARGE,
    "big": PRIORITY_LARGE,
    "大团优先": PRIORITY_LARGE,
    "大团多优先": PRIORITY_LARGE,
    "优先大团": PRIORITY_LARGE,
    "保大团": PRIORITY_LARGE,
    "大团侧": PRIORITY_LARGE,
    PRIORITY_SMALL: PRIORITY_SMALL,
    "small": PRIORITY_SMALL,
    "small_groups": PRIORITY_SMALL,
    "small_group_first": PRIORITY_SMALL,
    "small_first_policy": PRIORITY_SMALL,
    "little": PRIORITY_SMALL,
    "小团优先": PRIORITY_SMALL,
    "小团多优先": PRIORITY_SMALL,
    "优先小团": PRIORITY_SMALL,
    "保小团": PRIORITY_SMALL,
    "小团侧": PRIORITY_SMALL,
}

#: 表示段已临停/封闭的状态词（中英文）。
CLOSED_STATUS_WORDS = {
    "closed", "close", "temporary_closed", "temp_closed", "suspended",
    "stopped", "out_of_service", "unavailable", "disabled",
    "临停", "临时封闭", "封闭", "停用", "暂停", "停止", "关闭", "维护",
}
OPEN_STATUS_WORDS = {
    "open", "opened", "active", "running", "in_service", "available",
    "normal", "正常", "开放", "运行", "在用",
}

GROUP_SHAPE_WORDS = {"group", "team", "whole", "整团", "团体", "团队登记"}
SPLIT_SHAPE_WORDS = {
    "individual", "person", "people", "single", "split", "member",
    "个人", "拆分", "散客", "单人", "逐人",
}


def is_real_int(value: Any) -> bool:
    """``bool`` 是 ``int`` 子类，业务字段必须排除布尔值。"""
    return type(value) is int


def require_int(value: Any, name: str, *, low: int = 1, high: int = 10**9) -> int:
    if not is_real_int(value) or not (low <= value <= high):
        raise RosterValidationError(
            f"{name} 必须是 {low} 到 {high} 之间的整数，收到 {value!r}"
        )
    return value


def normalize_priority(value: Any) -> str:
    if not isinstance(value, str):
        raise RosterValidationError("priority 必须是字符串：large_first 或 small_first")
    key = value.strip().lower().replace(" ", "_").replace("-", "_")
    resolved = PRIORITY_ALIASES.get(key) or PRIORITY_ALIASES.get(value.strip())
    if resolved is None:
        raise RosterValidationError(
            f"未知调度优先级 {value!r}；可选 large_first（大团优先）/ small_first（小团优先）"
        )
    return resolved


def _first(mapping: MappingABC[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


@dataclass(frozen=True)
class RosterConfig:
    """清单生成参数。"""

    guide_pool: int = DEFAULT_GUIDE_POOL
    priority: str = PRIORITY_LARGE
    large_group_size: int = DEFAULT_LARGE_GROUP_SIZE
    floor_per_open_segment: int = 1
    window_start: str = DEFAULT_WINDOW_START
    window_end: str = DEFAULT_WINDOW_END

    @classmethod
    def from_payload(cls, payload: MappingABC[str, Any]) -> "RosterConfig":
        policy = payload.get("policy")
        policy_map = policy if isinstance(policy, MappingABC) else {}
        priority_raw = _first(payload, ("priority",), policy_map.get("priority"))
        priority = normalize_priority(priority_raw or PRIORITY_LARGE)
        pool = _first(
            payload, ("guide_pool", "guides_total", "total_guides", "guide_count"),
            policy_map.get("guide_pool", DEFAULT_GUIDE_POOL),
        )
        threshold = _first(
            payload,
            ("large_group_size", "large_threshold", "big_group_size", "group_threshold"),
            policy_map.get("large_group_size", DEFAULT_LARGE_GROUP_SIZE),
        )
        floor = _first(
            payload,
            ("floor_per_segment", "min_guides_per_segment", "floor_per_open_segment"),
            policy_map.get("floor_per_open_segment", 1),
        )
        window = payload.get("window")
        window_map = window if isinstance(window, MappingABC) else {}
        start = _first(payload, ("window_start",), window_map.get("start", DEFAULT_WINDOW_START))
        end = _first(payload, ("window_end",), window_map.get("end", DEFAULT_WINDOW_END))
        return cls(
            guide_pool=require_int(pool, "guide_pool", low=1, high=100_000),
            priority=priority,
            large_group_size=require_int(threshold, "large_group_size", low=2, high=10_000),
            floor_per_open_segment=require_int(
                floor, "floor_per_open_segment", low=0, high=100
            ),
            window_start=str(start),
            window_end=str(end),
        )


@dataclass(frozen=True)
class SegmentSpec:
    """一个换乘段的规范化描述。"""

    segment_id: str
    name: str
    order: int
    closed: bool
    kind: str
    in_scope: bool


def _segment_closed(raw: MappingABC[str, Any], extra_closures: set[str], segment_id: str) -> bool:
    if segment_id in extra_closures:
        return True
    if raw.get("closed") is True or raw.get("is_closed") is True or raw.get("suspended") is True:
        return True
    status = raw.get("status") or raw.get("state")
    if isinstance(status, str) and status.strip().lower() in CLOSED_STATUS_WORDS:
        return True
    if isinstance(status, str) and status.strip() in CLOSED_STATUS_WORDS:
        return True
    return False


def _segment_is_transfer(raw: MappingABC[str, Any]) -> bool:
    if raw.get("transfer") is True or raw.get("is_transfer") is True:
        return True
    kind = raw.get("kind") or raw.get("type") or raw.get("category")
    if isinstance(kind, str) and kind.strip().lower() in {
        "transfer", "transfer_segment", "换乘段", "换乘", "transferring"
    }:
        return True
    return False


def parse_segments(
    raw_segments: Any,
    receipts: list[MappingABC[str, Any]],
    payload: MappingABC[str, Any],
) -> list[SegmentSpec]:
    """把段目录解析为有序 :class:`SegmentSpec` 列表。

    未提供段目录时，按回执中首次出现的 ``segment_id`` 合成段列表（全部开放）。
    入清单范围（scope）规则：

    1. 显式 ``scope_segment_ids`` / ``roster_segment_ids``：只排这些段；
    2. ``scope="transfer"``：只排显式标记为换乘段的段；
    3. 目录中只要存在换乘标记（``transfer=true`` 或 ``kind="transfer"``），
       默认只排换乘段（520 段库存中 18 个换乘段的规模口径）；
    4. 其余情况全部段入清单（ canonical 的 18 段场景）。

    被封闭的段始终保留在清单中且分配为 0。
    """

    closures: set[str] = set()
    for key in ("closures", "closed_segments", "closed_segment_ids", "temporary_closures"):
        value = payload.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    closures.add(item.strip())
                elif isinstance(item, MappingABC):
                    sid = _first(item, ("segment_id", "id", "segment"))
                    if isinstance(sid, str) and sid.strip():
                        closures.add(sid.strip())
    scope_ids = payload.get("scope_segment_ids") or payload.get("roster_segment_ids")
    scope_set = {str(x) for x in scope_ids} if isinstance(scope_ids, list) else None
    scope_mode = str(payload.get("scope") or "").strip().lower()

    raw_list = raw_segments if isinstance(raw_segments, list) else []
    has_transfer_marker = any(
        isinstance(item, MappingABC) and _segment_is_transfer(item) for item in raw_list
    )
    transfer_only = scope_mode in {"transfer", "transfer_only", "换乘段"} or (
        scope_set is None and scope_mode not in {"all", "全部"} and has_transfer_marker
    )

    specs: list[SegmentSpec] = []
    seen: set[str] = set()

    def in_scope(sid: str, raw: MappingABC[str, Any]) -> bool:
        if sid in closures:
            return True  # 封闭段必须出现在清单里（ guides=0 ）
        if scope_set is not None:
            return sid in scope_set
        if scope_mode in {"all", "全部"}:
            return True
        if transfer_only:
            return _segment_is_transfer(raw)
        return True

    def add(sid: str, name: str | None, raw: MappingABC[str, Any] | None, order: int) -> None:
        sid = str(sid)
        if sid in seen:
            return
        seen.add(sid)
        raw = raw or {}
        closed = _segment_closed(raw, closures, sid)
        kind = str(raw.get("kind") or raw.get("type") or "segment")
        specs.append(SegmentSpec(sid, name or sid, order, closed, kind, in_scope(sid, raw)))

    if raw_list:
        for order, item in enumerate(raw_list):
            if isinstance(item, str):
                add(item, item, {}, order)
            elif isinstance(item, MappingABC):
                sid = _first(item, ("segment_id", "id", "segment", "code"))
                if not isinstance(sid, str) or not sid.strip():
                    raise RosterValidationError(f"第 {order + 1} 个段缺少 segment_id")
                name = _first(item, ("name", "title", "label"))
                add(sid.strip(), str(name) if name else None, item, order)
            else:
                raise RosterValidationError(f"第 {order + 1} 个段描述必须是字符串或对象")
    else:
        for order, receipt in enumerate(receipts):
            sid = _first(receipt, ("segment_id", "segment", "segment_code"))
            if sid is None:
                raise RosterValidationError(f"第 {order + 1} 条回执缺少 segment_id")
            add(sid, None, {}, order)

    # 封闭/指定 scope 中尚未出现在目录里的段也要登记。
    for cid in sorted(closures):
        if cid not in seen:
            add(cid, cid, {"closed": True}, len(specs))
    if scope_set is not None:
        for sid in sorted(scope_set):
            if sid not in seen:
                add(sid, sid, {}, len(specs))

    return specs


def parse_receipts(raw_receipts: Any) -> list[MappingABC[str, Any]]:
    if not isinstance(raw_receipts, list):
        raise RosterValidationError("receipts 必须是回执数组")
    return raw_receipts


def parse_request(payload: MappingABC[str, Any]) -> tuple[RosterConfig, list[SegmentSpec], list[MappingABC[str, Any]], str | None]:
    """解析并粗校验请求，返回 ``(config, segments, receipts, batch_id)``。"""
    if not isinstance(payload, MappingABC):
        raise RosterValidationError("清单请求必须是 JSON 对象")
    config = RosterConfig.from_payload(payload)
    receipts = parse_receipts(payload.get("receipts", []))
    segments = parse_segments(payload.get("segments"), receipts, payload)
    batch_id = payload.get("batch_id")
    if batch_id is not None and not isinstance(batch_id, str):
        raise RosterValidationError("batch_id 必须是字符串")
    return config, segments, receipts, batch_id
