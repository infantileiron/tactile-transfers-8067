"""上一稿 / 新稿 的版本板与一次性切换。

调度现场的查询口径：生成新稿（可能补录迟到回执、或临时封闭一段）后，查询
只能在两稿之间做一次性切换——要么继续沿用上一稿（``keep_previous``），
要么采纳新稿（``switch``/``adopt``）。每个候选新稿的决策是终态：

* ``prepare`` 生成不可变 :class:`Draft`（内容寻址：同一请求重跑返回同一稿，
  不产生重复计数的新稿）；
* 决策在锁内完成引用交换，读侧通过不可变 draft 快照查询，切换对查询原子；
* 同一候选稿第二次决策抛 :class:`DraftConflict`；
* 采纳后旧的在役稿保留为 ``previous``，仍可按 id / ``scope="previous"`` 查阅，
  但默认查询（``scope="active"``）读到新稿。
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from typing import Any, Mapping

from app.roster.errors import DraftConflict
from app.roster.planner import build_roster, canonical_bytes, roster_checksum


@dataclass(frozen=True)
class Draft:
    """一版不可变值守清单快照。"""

    draft_id: str
    sequence: int
    batch_id: str | None
    request_digest: str
    roster: dict[str, Any]
    parent_id: str | None = None
    note: str | None = None

    @property
    def checksum(self) -> str:
        return str(self.roster["checksum"])

    def query(self) -> dict[str, Any]:
        """返回清单快照本身（调用方不应修改；如需修改请自行拷贝）。"""
        return self.roster


@dataclass
class _Cycle:
    candidate: Draft
    status: str = "ready"  # ready -> adopted | kept


class DraftBoard:
    """线程安全的两稿切换板。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._drafts: dict[str, Draft] = {}
        self._order: list[str] = []
        self._sequence = 0
        self._active_id: str | None = None
        self._previous_id: str | None = None
        self._cycle: _Cycle | None = None
        self._events: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ 生成
    def prepare(
        self,
        request: Mapping[str, Any],
        *,
        note: str | None = None,
        force: bool = False,
    ) -> Draft:
        """根据完整批次请求生成新稿。

        相同请求内容（canonical JSON 摘要相同）且已生成过同内容稿时，默认
        直接返回旧稿（同批回执重跑幂等，不新增版本、不重复计数）；
        ``force=True`` 可强制生成新序列（例如现场要求留痕重跑）。
        """

        request_digest = hashlib.sha256(canonical_bytes(dict(request))).hexdigest()
        with self._lock:
            if not force:
                for draft_id in self._order:
                    draft = self._drafts[draft_id]
                    if draft.request_digest == request_digest:
                        self._events.append(
                            {"event": "prepare_replay", "draft_id": draft.draft_id}
                        )
                        return draft
            roster = build_roster(request)
            self._sequence += 1
            draft_id = f"draft-{self._sequence:04d}-{roster_checksum(roster)[:12]}"
            parent_id = self._active_id
            draft = Draft(
                draft_id=draft_id,
                sequence=self._sequence,
                batch_id=roster.get("batch_id"),
                request_digest=request_digest,
                roster=roster,
                parent_id=parent_id,
                note=note,
            )
            self._drafts[draft_id] = draft
            self._order.append(draft_id)
            # 若上一个候选尚未决策，它仍保留在 drafts 中，但被新候选取代。
            self._cycle = _Cycle(candidate=draft)
            self._events.append(
                {
                    "event": "prepared",
                    "draft_id": draft_id,
                    "parent_id": parent_id,
                    "batch_id": draft.batch_id,
                    "checksum": draft.checksum,
                }
            )
            return draft

    # ------------------------------------------------------------------ 查询
    def get(self, draft_id: str) -> Draft:
        with self._lock:
            try:
                return self._drafts[draft_id]
            except KeyError as error:
                raise DraftConflict(f"未知草稿 {draft_id}") from error

    def active(self) -> Draft | None:
        with self._lock:
            return self._drafts[self._active_id] if self._active_id else None

    def previous(self) -> Draft | None:
        with self._lock:
            return self._drafts[self._previous_id] if self._previous_id else None

    def candidate(self) -> Draft | None:
        with self._lock:
            return self._cycle.candidate if self._cycle else None

    def query(self, scope: str = "active") -> dict[str, Any]:
        """按口径读取清单。

        ``scope``：

        * ``active`` / ``current`` / ``serving``：当前在役稿（默认）；
        * ``previous`` / ``old``：上一稿（最近一次被替换的在役稿）；
        * ``candidate`` / ``new`` / ``pending``：待切换的新稿。
        """

        with self._lock:
            if scope in {"active", "current", "serving"}:
                draft = self._drafts[self._active_id] if self._active_id else None
            elif scope in {"previous", "old"}:
                draft = self._drafts[self._previous_id] if self._previous_id else None
            elif scope in {"candidate", "new", "pending"}:
                draft = self._cycle.candidate if self._cycle else None
            else:
                raise DraftConflict(f"未知查询口径 {scope!r}")
            if draft is None:
                raise DraftConflict(f"当前没有 {scope} 口径的清单稿")
            return draft.roster

    def snapshot(self) -> dict[str, Any]:
        """返回板状态摘要（不含完整清单体）。"""
        with self._lock:
            return {
                "active_draft": self._active_id,
                "previous_draft": self._previous_id,
                "candidate_draft": self._cycle.candidate.draft_id if self._cycle else None,
                "candidate_status": self._cycle.status if self._cycle else None,
                "drafts": list(self._order),
                "events": list(self._events[-20:]),
            }

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)

    # ------------------------------------------------------------------ 切换
    def decide(self, adopt: bool) -> dict[str, Any]:
        """对当前候选新稿做一次性终态决策。

        ``adopt=True`` 原子切换到新稿；``adopt=False`` 沿用在役上一稿、
        弃用候选。重复决策抛 :class:`DraftConflict`。
        """

        with self._lock:
            if self._cycle is None:
                raise DraftConflict("没有待决策的新稿")
            cycle = self._cycle
            if cycle.status != "ready":
                raise DraftConflict(
                    f"新稿 {cycle.candidate.draft_id} 已完成一次性切换决策"
                    f"（{cycle.status}），不能重复切换"
                )
            candidate = cycle.candidate
            if adopt:
                self._previous_id = self._active_id
                self._active_id = candidate.draft_id
                cycle.status = "adopted"
                event = {
                    "event": "switched",
                    "from_draft": self._previous_id,
                    "to_draft": candidate.draft_id,
                    "one_shot": True,
                }
            else:
                cycle.status = "kept"
                event = {
                    "event": "kept_previous",
                    "serving_draft": self._active_id,
                    "discarded_candidate": candidate.draft_id,
                    "one_shot": True,
                }
            self._events.append(event)
            # 决策完成后清掉候选槽位；已采纳/弃用的稿仍在 drafts 中可查。
            self._cycle = None
            return {**event, "roster": candidate.roster if adopt else (
                self._drafts[self._active_id].roster if self._active_id else None
            )}

    def switch(self) -> dict[str, Any]:
        """采纳新稿（一次性切换）。"""
        return self.decide(True)

    def keep_previous(self) -> dict[str, Any]:
        """沿用在上一稿，不采纳新稿。"""
        return self.decide(False)
