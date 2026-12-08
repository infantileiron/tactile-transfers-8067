"""回执归一化与单遍聚合。

关键不变量：聚合结果只取决于每条回执的 ``(segment_id, team_id, 人数)`` 以及
回执/个人身份去重键，与登记形态（整团一张 vs 拆分多张）无关。因此把一支
12 人的整团回执换成 12 张 1 人回执（各自唯一 id），聚合出的队伍人数、
大/小团计数与段压力完全一致。

实现分两条路径，输出结构完全一致：

* ``fast``：针对规范 JSON 契约（规范字段名、字符串 id、整数人数）的直接
  下标热循环，80k 回执/520 段下保持毫秒级；遇到别名/非标类型时抛出内部
  信号并由 ``auto`` 回退到 ``robust``；
* ``robust``：宽容别名、严格类型校验、完整错误信息的通用实现。
"""

from __future__ import annotations

from collections.abc import Mapping as MappingABC
from typing import Any

from app.roster.errors import RosterValidationError
from app.roster.model import SPLIT_SHAPE_WORDS, SegmentSpec

# 拆分形态的 kind 词表（英文统一小写；中文原样）。
_SPLIT_KIND_WORDS = frozenset(
    {w.lower() for w in SPLIT_SHAPE_WORDS if w.isascii()}
    | {w for w in SPLIT_SHAPE_WORDS if not w.isascii()}
)
_FALSE_VERIFIED_STR = frozenset({"false", "0", "no", "未核验", "失败"})

_RID_KEYS = ("receipt_id", "id", "receipt_no", "record_id")
_TEAM_KEYS = ("team_id", "team", "group_id", "group", "team_name", "org_id")
_SEG_KEYS = ("segment_id", "segment", "segment_code", "section_id")
_SIZE_KEYS = ("size", "people", "headcount", "count", "person_count", "members")
_PERSON_KEYS = ("person_id", "member_id", "visitor_id", "individual_id")
_VERIFIED_KEYS = ("verified", "is_verified", "confirmed", "核验")
_KIND_KEYS = ("kind", "type", "shape", "registration_type", "receipt_type")


class _CanonicalMiss(Exception):
    """热路径遇到规范契约之外的写法，需要回退通用实现。"""


def _pick(row: MappingABC[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def _string_id(value: Any) -> str | None:
    if value is None:
        return None
    if type(value) is str:
        value = value.strip()
        return value or None
    if type(value) is int:  # 排除 bool
        return str(value)
    return None


def _verified_false(value: Any) -> bool:
    if value is None:
        return False
    if value is False or value == 0:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _FALSE_VERIFIED_STR or value.strip() in _FALSE_VERIFIED_STR
    return False


def _build_stats(
    segments: list[SegmentSpec],
    people: list[int],
    accepted_rows: list[int],
    duplicate_rows: list[int],
    team_maps: list[dict[str, int]],
    *,
    large_group_size: int,
    total_rows: int,
    total_duplicates: int,
    total_unverified: int,
    with_team_sizes: bool,
) -> dict[str, Any]:
    segment_stats: list[dict[str, Any]] = []
    totals = {
        "receipt_rows": total_rows,
        "unique_receipts": sum(accepted_rows),
        "duplicate_receipts": total_duplicates,
        "unverified_receipts": total_unverified,
        "people": 0,
        "teams": 0,
        "large_teams": 0,
        "small_teams": 0,
        "large_people": 0,
        "small_people": 0,
        "segments": len(segments),
        "open_segments": 0,
        "closed_segments": 0,
        "in_scope_segments": 0,
    }
    for idx, spec in enumerate(segments):
        team_sizes = team_maps[idx]
        large_teams = small_teams = large_people = small_people = 0
        for team_size in team_sizes.values():
            if team_size >= large_group_size:
                large_teams += 1
                large_people += team_size
            else:
                small_teams += 1
                small_people += team_size
        stats: dict[str, Any] = {
            "segment_id": spec.segment_id,
            "name": spec.name,
            "order": spec.order,
            "kind": spec.kind,
            "closed": spec.closed,
            "in_scope": spec.in_scope,
            "receipt_rows": accepted_rows[idx] + duplicate_rows[idx],
            "unique_receipts": accepted_rows[idx],
            "duplicate_receipts": duplicate_rows[idx],
            "people": people[idx],
            "teams": len(team_sizes),
            "large_teams": large_teams,
            "small_teams": small_teams,
            "large_people": large_people,
            "small_people": small_people,
        }
        if with_team_sizes:
            stats["team_sizes"] = dict(sorted(team_sizes.items()))
        segment_stats.append(stats)

        if spec.in_scope:
            totals["in_scope_segments"] += 1
            if spec.closed:
                totals["closed_segments"] += 1
            else:
                totals["open_segments"] += 1
        totals["people"] += people[idx]
        totals["teams"] += len(team_sizes)
        totals["large_teams"] += large_teams
        totals["small_teams"] += small_teams
        totals["large_people"] += large_people
        totals["small_people"] += small_people
    return {"segments": segment_stats, "totals": totals}


def _aggregate_fast(
    segments: list[SegmentSpec],
    receipts: Any,
    *,
    large_group_size: int,
    strict_segments: bool,
    with_team_sizes: bool,
) -> dict[str, Any]:
    """规范契约热路径：直接下标、最少分支。任何契约外写法抛 ``_CanonicalMiss``。"""

    n = len(segments)
    index_of = {spec.segment_id: i for i, spec in enumerate(segments)}
    people = [0] * n
    accepted_rows = [0] * n
    duplicate_rows = [0] * n
    team_maps: list[dict[str, int]] = [{} for _ in range(n)]
    seen_receipt_ids: set[str] = set()
    seen_persons: set[tuple[int, str, str]] = set()

    total_rows = 0
    total_duplicates = 0
    total_unverified = 0

    for row_index, row in enumerate(receipts):
        if type(row) is not dict:
            raise _CanonicalMiss("receipt is not a dict")
        total_rows += 1
        if _verified_false(row.get("verified")):
            total_unverified += 1
            continue

        sid = row["segment_id"]
        if type(sid) is not str or not sid:
            raise _CanonicalMiss("segment_id not a non-empty str")
        idx = index_of.get(sid)
        if idx is None:
            if strict_segments:
                raise RosterValidationError(
                    f"第 {row_index + 1} 条回执引用了未知段 {sid!r}"
                )
            raise _CanonicalMiss("unknown segment in lenient mode")

        rid = row["receipt_id"]
        if type(rid) is not str or not rid:
            raise _CanonicalMiss("receipt_id not a non-empty str")
        if rid in seen_receipt_ids:
            duplicate_rows[idx] += 1
            total_duplicates += 1
            continue
        seen_receipt_ids.add(rid)

        team_id = row["team_id"]
        if type(team_id) is not str or not team_id:
            raise _CanonicalMiss("team_id not a non-empty str")

        person_id = row.get("person_id")
        if person_id is not None and type(person_id) is not str:
            raise _CanonicalMiss("person_id not a str")
        kind_raw = row.get("kind")
        kind_split = isinstance(kind_raw, str) and kind_raw.strip().lower() in _SPLIT_KIND_WORDS
        if person_id is not None or kind_split:
            if person_id is not None:
                person_key = (idx, team_id, person_id)
                if person_key in seen_persons:
                    duplicate_rows[idx] += 1
                    total_duplicates += 1
                    continue
                seen_persons.add(person_key)

        size_raw = row.get("size", 1)
        if type(size_raw) is not int:  # bool 的 type 是 bool
            raise _CanonicalMiss("size not int")
        if size_raw < 1 or size_raw > 100_000:
            raise RosterValidationError(
                f"第 {row_index + 1} 条回执人数必须是 1..100000 的正整数，收到 {size_raw!r}"
            )

        people[idx] += size_raw
        accepted_rows[idx] += 1
        team_map = team_maps[idx]
        team_map[team_id] = team_map.get(team_id, 0) + size_raw

    return _build_stats(
        segments, people, accepted_rows, duplicate_rows, team_maps,
        large_group_size=large_group_size,
        total_rows=total_rows, total_duplicates=total_duplicates,
        total_unverified=total_unverified, with_team_sizes=with_team_sizes,
    )


def _aggregate_robust(
    segments: list[SegmentSpec],
    receipts: Any,
    *,
    large_group_size: int,
    strict_segments: bool,
    with_team_sizes: bool,
) -> dict[str, Any]:
    """通用路径：字段别名、宽容 id、逐项校验与清晰错误。"""

    n = len(segments)
    index_of = {spec.segment_id: i for i, spec in enumerate(segments)}
    people = [0] * n
    accepted_rows = [0] * n
    duplicate_rows = [0] * n
    team_maps: list[dict[str, int]] = [{} for _ in range(n)]
    seen_receipt_ids: set[str] = set()
    seen_persons: set[tuple[int, str, str]] = set()
    total_rows = total_duplicates = total_unverified = 0

    for row_index, row in enumerate(receipts):
        if not isinstance(row, MappingABC):
            raise RosterValidationError(f"第 {row_index + 1} 条回执必须是对象")
        total_rows += 1
        if _verified_false(_pick(row, _VERIFIED_KEYS)):
            total_unverified += 1
            continue

        seg_id = _string_id(_pick(row, _SEG_KEYS))
        if seg_id is None:
            raise RosterValidationError(f"第 {row_index + 1} 条回执缺少 segment_id")
        idx = index_of.get(seg_id)
        if idx is None:
            if strict_segments:
                raise RosterValidationError(
                    f"第 {row_index + 1} 条回执引用了未知段 {seg_id!r}"
                )
            spec = SegmentSpec(seg_id, seg_id, n, False, "segment", True)
            segments.append(spec)
            index_of[seg_id] = n
            people.append(0)
            accepted_rows.append(0)
            duplicate_rows.append(0)
            team_maps.append({})
            idx = n
            n += 1

        rid = _string_id(_pick(row, _RID_KEYS))
        if rid is not None:
            if rid in seen_receipt_ids:
                duplicate_rows[idx] += 1
                total_duplicates += 1
                continue
            seen_receipt_ids.add(rid)

        team_id = _string_id(_pick(row, _TEAM_KEYS))
        if team_id is None:
            team_id = f"__receipt__:{rid if rid is not None else row_index}"

        person_id = _string_id(_pick(row, _PERSON_KEYS))
        kind = _pick(row, _KIND_KEYS)
        kind_split = isinstance(kind, str) and (
            kind.strip().lower() in _SPLIT_KIND_WORDS
            or kind.strip() in _SPLIT_KIND_WORDS
        )
        if person_id is not None or kind_split:
            if person_id is not None:
                person_key = (idx, team_id, person_id)
                if person_key in seen_persons:
                    duplicate_rows[idx] += 1
                    total_duplicates += 1
                    continue
                seen_persons.add(person_key)

        size_raw = _pick(row, _SIZE_KEYS)
        if size_raw is None:
            size = 1
        elif type(size_raw) is int:
            if size_raw < 1 or size_raw > 100_000:
                raise RosterValidationError(
                    f"第 {row_index + 1} 条回执人数必须是 1..100000 的正整数，收到 {size_raw!r}"
                )
            size = size_raw
        else:
            raise RosterValidationError(
                f"第 {row_index + 1} 条回执人数必须是正整数，收到 {size_raw!r}"
            )

        people[idx] += size
        accepted_rows[idx] += 1
        team_map = team_maps[idx]
        team_map[team_id] = team_map.get(team_id, 0) + size

    return _build_stats(
        segments, people, accepted_rows, duplicate_rows, team_maps,
        large_group_size=large_group_size,
        total_rows=total_rows, total_duplicates=total_duplicates,
        total_unverified=total_unverified, with_team_sizes=with_team_sizes,
    )


def aggregate(
    segments: list[SegmentSpec],
    receipts: Any,
    *,
    large_group_size: int,
    strict_segments: bool = True,
    with_team_sizes: bool = False,
    backend: str = "auto",
) -> dict[str, Any]:
    """聚合回执。``backend`` 为 ``auto``（先热路径后回退）/ ``fast`` / ``robust``。"""

    if backend == "robust":
        return _aggregate_robust(
            segments, receipts, large_group_size=large_group_size,
            strict_segments=strict_segments, with_team_sizes=with_team_sizes,
        )
    if backend == "fast":
        return _aggregate_fast(
            segments, receipts, large_group_size=large_group_size,
            strict_segments=strict_segments, with_team_sizes=with_team_sizes,
        )
    try:
        return _aggregate_fast(
            segments, receipts, large_group_size=large_group_size,
            strict_segments=strict_segments, with_team_sizes=with_team_sizes,
        )
    except (_CanonicalMiss, KeyError, TypeError):
        # 热路径可能已遍历部分行，但所有累加器都是函数内局部对象，直接丢弃；
        # RosterValidationError（非法人数/未知段）不属于回退信号，照常上抛。
        return _aggregate_robust(
            segments, receipts, large_group_size=large_group_size,
            strict_segments=strict_segments, with_team_sizes=with_team_sizes,
        )


def merge_receipt_batches(*batches: list[MappingABC[str, Any]]) -> list[dict[str, Any]]:
    """按回执身份合并多批回执（补录迟到回执时使用）。

    同一 ``receipt_id``（或 ``id``）只保留首次出现的记录；没有身份字段的
    回执原样保留。合并后的全量批次再交给 :func:`app.roster.planner.build_roster`
    重算，已确认人数不会重复增加。
    """

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for batch in batches:
        for row in batch:
            if isinstance(row, MappingABC):
                rid = row.get("receipt_id")
                if rid is None:
                    rid = row.get("id")
                rid = _string_id(rid)
                if rid is not None:
                    if rid in seen:
                        continue
                    seen.add(rid)
            merged.append(row)
    return merged
