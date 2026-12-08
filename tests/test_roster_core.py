"""值守清单子系统的语义、草稿切换与 CLI 测试。

覆盖任务书的每条硬口径：

* 18 个换乘段 / 24 名引导员，封闭（临停）段不排人且名额重新分配；
* 整团登记与拆成个人的多张登记总人数不变、同队分到的人手一致；
* 同 receipt_id / 同个人重放只计一次，同批重跑幂等、不重复累加；
* 大团优先 / 小团优先由调度策略切换，分配方向可观测地翻转；
* 草稿板上一稿/新稿查询与一次性原子切换（采纳或沿用）；
* 80k/520 规模的 SLO 见 test_roster_perf.py。
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from app.roster import (
    DraftBoard,
    build_roster,
    ingest_batch,
    merge_receipt_batches,
    plan_roster,
    planning_signature,
)
from app.roster.cli import main as roster_cli_main
from app.roster.errors import DraftConflict, RosterValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]


def transfer_segments(count: int = 18) -> list[dict]:
    return [
        {"segment_id": f"T{i:02d}", "name": f"换乘段 {i:02d}", "kind": "transfer"}
        for i in range(1, count + 1)
    ]


def group_receipt(rid: str, team: str, seg: str, size: int) -> dict:
    return {"receipt_id": rid, "team_id": team, "segment_id": seg,
            "kind": "group", "size": size, "verified": True}


def person_receipt(rid: str, team: str, seg: str, person: str) -> dict:
    return {"receipt_id": rid, "team_id": team, "segment_id": seg,
            "kind": "individual", "person_id": person, "size": 1, "verified": True}


def request_with(receipts, *, segments=None, pool=24, priority="large_first",
                 threshold=8, closures=None, batch_id="test-batch"):
    payload = {
        "batch_id": batch_id,
        "window": {"start": "18:00", "end": "18:30"},
        "guide_pool": pool,
        "priority": priority,
        "large_group_size": threshold,
        "segments": segments if segments is not None else transfer_segments(),
        "receipts": receipts,
    }
    if closures:
        payload["closures"] = closures
    return payload


class AllocationRulesTests(unittest.TestCase):
    def test_canonical_18_segments_split_24_guides_with_floor(self):
        receipts = [group_receipt("g1", "A1", "T01", 12),
                    group_receipt("g2", "B1", "T02", 9)]
        roster = build_roster(request_with(receipts))
        self.assertEqual(roster["totals"]["segments"], 18)
        self.assertEqual(roster["totals"]["guides"], 24)
        self.assertEqual(sum(roster["allocations"].values()), 24)
        # 每段至少兜底 1 人（24 >= 18）。
        self.assertTrue(all(g >= 1 for g in roster["allocations"].values()))
        # 大团所在段拿到兜底之外的增配。
        self.assertGreater(roster["allocations"]["T01"], 1)
        self.assertGreater(roster["allocations"]["T02"], 1)
        # 清单行与映射一致，且策略回显正确。
        self.assertEqual(roster["policy"]["priority"], "large_first")
        self.assertEqual(len(roster["segments"]), 18)
        self.assertTrue(roster["checksum"])

    def test_closed_segment_gets_zero_and_pool_is_redistributed(self):
        segments = [{"segment_id": f"S{i}", "kind": "transfer"} for i in range(1, 4)]
        receipts = [group_receipt("gA", "TA", "S1", 20),
                   group_receipt("gB", "TB", "S2", 10)]
        req = request_with(receipts, segments=segments, pool=6, closures=["S3"])
        roster = build_roster(req)
        alloc = roster["allocations"]
        self.assertEqual(alloc["S3"], 0)
        self.assertEqual(
            next(row for row in roster["segments"] if row["segment_id"] == "S3")["status"],
            "closed",
        )
        # 封闭段不占名额，6 人全部分给两个开放段。
        self.assertEqual(sum(alloc.values()), 6)
        self.assertEqual(alloc["S1"] + alloc["S2"], 6)
        self.assertEqual(roster["totals"]["closed_segments"], 1)
        self.assertEqual(roster["totals"]["open_segments"], 2)

    def test_closed_via_segment_status_word_also_excluded(self):
        segments = [{"segment_id": "S1", "kind": "transfer"},
                    {"segment_id": "S2", "kind": "transfer", "status": "临停"}]
        roster = build_roster(request_with([group_receipt("g1", "A", "S1", 5)],
                                            segments=segments, pool=4))
        self.assertEqual(roster["allocations"]["S2"], 0)
        self.assertEqual(sum(roster["allocations"].values()), 4)

    def test_equal_demand_ties_spread_guides_fairly_and_deterministically(self):
        # 三个无回执段、6 名引导员：兜底各 1 后剩 3 席，边际全平，
        # tie-break 应让增配在段间轮开（各 2 人），而不是全压第一段。
        segments = [{"segment_id": f"S{i}", "kind": "transfer"} for i in range(1, 4)]
        req = request_with([], segments=segments, pool=6)
        first = build_roster(req)
        second = build_roster(json.loads(json.dumps(req)))
        self.assertEqual(first["allocations"], {"S1": 2, "S2": 2, "S3": 2})
        self.assertEqual(first["checksum"], second["checksum"])

    def test_guide_pool_smaller_than_segments_still_sums_exactly(self):
        segments = [{"segment_id": f"S{i}", "kind": "transfer"} for i in range(1, 21)]
        roster = build_roster(request_with([], segments=segments, pool=5))
        self.assertEqual(sum(roster["allocations"].values()), 5)
        self.assertEqual(sum(1 for g in roster["allocations"].values() if g > 0), 5)

    def test_policy_flip_changes_priority_side(self):
        segments = [{"segment_id": f"S{i}", "kind": "transfer"} for i in range(1, 5)]
        receipts = [group_receipt(f"LA{k}", f"L{k}", "S1", 10) for k in range(5)]
        receipts += [person_receipt(f"SB{k}", f"B{k}", "S2", f"P{k}") for k in range(20)]
        large = build_roster(request_with(receipts, segments=segments, pool=24,
                                          priority="large_first"))
        small = build_roster(request_with(receipts, segments=segments, pool=24,
                                          priority="small_first"))
        al, asm = large["allocations"], small["allocations"]
        self.assertEqual(sum(al.values()), 24)
        self.assertEqual(sum(asm.values()), 24)
        # 大团多的 S1 在大团优先下吃掉全部增配；小团多的 S2 只留兜底。
        self.assertGreater(al["S1"], al["S2"])
        self.assertEqual(al["S2"], 1)
        # 调度改保小团一侧后方向翻转。
        self.assertGreater(asm["S2"], asm["S1"])
        self.assertEqual(asm["S1"], 1)
        self.assertEqual(large["policy"]["priority"], "large_first")
        self.assertEqual(small["policy"]["priority"], "small_first")

    def test_custom_threshold_reclassifies_teams(self):
        segments = [{"segment_id": "S1", "kind": "transfer"}]
        receipts = [group_receipt("g1", "A", "S1", 6)]
        req = request_with(receipts, segments=segments, pool=3, threshold=8)
        roster = build_roster(req)
        row = roster["segments"][0]
        self.assertEqual((row["large_teams"], row["small_teams"]), (0, 1))
        req2 = request_with(receipts, segments=segments, pool=3, threshold=5)
        roster2 = build_roster(req2)
        row2 = roster2["segments"][0]
        self.assertEqual((row2["large_teams"], row2["small_teams"]), (1, 0))


class ShapeInvarianceTests(unittest.TestCase):
    def _group_and_split(self):
        segments = [{"segment_id": "S1", "kind": "transfer"},
                    {"segment_id": "S2", "kind": "transfer"}]
        group = [group_receipt("G-A", "TEAM-A", "S1", 12),
                 group_receipt("G-B", "TEAM-B", "S2", 3)]
        split = [person_receipt(f"A-{i}", "TEAM-A", "S1", f"A-P{i}")
                 for i in range(12)]
        split += [person_receipt(f"B-{i}", "TEAM-B", "S2", f"B-P{i}")
                  for i in range(3)]
        base = dict(segments=segments, pool=24, priority="large_first", threshold=8)
        return request_with(group, **base), request_with(split, **base)

    def test_group_vs_split_same_allocation_and_signature(self):
        group_req, split_req = self._group_and_split()
        group_roster = build_roster(group_req)
        split_roster = build_roster(split_req)
        self.assertEqual(group_roster["allocations"], split_roster["allocations"])
        self.assertEqual(planning_signature(group_roster),
                         planning_signature(split_roster))
        self.assertEqual(group_roster["totals"]["people"],
                         split_roster["totals"]["people"]) == 15
        # 段级构成（大/小团计数）一致。
        for g_row, s_row in zip(group_roster["segments"], split_roster["segments"]):
            for field in ("people", "teams", "large_teams", "small_teams",
                          "large_people", "small_people", "guides", "demand_score"):
                self.assertEqual(g_row[field], s_row[field], field)

    def test_total_headcount_unchanged_across_shapes(self):
        group_req, split_req = self._group_and_split()
        g = build_roster(group_req)["totals"]["people"]
        s = build_roster(split_req)["totals"]["people"]
        self.assertEqual(g, s)
        self.assertEqual(g, 15)

    def test_rerun_same_batch_is_byte_identical(self):
        req, _ = self._group_and_split()
        first = build_roster(req)
        second = build_roster(json.loads(json.dumps(req)))
        self.assertEqual(first["checksum"], second["checksum"])
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(second, sort_keys=True, ensure_ascii=False))


class DeduplicationTests(unittest.TestCase):
    def test_duplicate_receipt_id_counts_once(self):
        receipts = [group_receipt("R1", "A", "S1", 10),
                    group_receipt("R1", "A", "S1", 10)]
        roster = build_roster(request_with(
            receipts, segments=[{"segment_id": "S1", "kind": "transfer"}], pool=24))
        self.assertEqual(roster["totals"]["people"], 10)
        self.assertEqual(roster["scan"]["duplicate_receipts"], 1)
        self.assertEqual(roster["scan"]["unique_receipts"], 1)

    def test_duplicate_person_across_receipts_counts_once(self):
        receipts = [person_receipt("R1", "A", "S1", "P-X"),
                    person_receipt("R2", "A", "S1", "P-X")]
        roster = build_roster(request_with(
            receipts, segments=[{"segment_id": "S1", "kind": "transfer"}], pool=4))
        self.assertEqual(roster["totals"]["people"], 1)
        self.assertEqual(roster["scan"]["duplicate_receipts"], 1)

    def test_merge_batches_unions_by_receipt_identity(self):
        base = [group_receipt("R1", "A", "S1", 5), group_receipt("R2", "B", "S1", 2)]
        late = [dict(base[0]), group_receipt("R3", "C", "S1", 7)]
        merged = merge_receipt_batches(base, late)
        self.assertEqual([row["receipt_id"] for row in merged], ["R1", "R2", "R3"])
        roster = build_roster(request_with(
            merged, segments=[{"segment_id": "S1", "kind": "transfer"}], pool=4))
        self.assertEqual(roster["totals"]["people"], 14)  # 5 + 2 + 7，重放 R1 不重复


class ValidationAndAliasTests(unittest.TestCase):
    def test_unknown_priority_rejected(self):
        with self.assertRaises(RosterValidationError):
            build_roster({"priority": "both", "receipts": [], "segments": []})

    def test_bool_size_rejected(self):
        req = request_with(
            [{"receipt_id": "R1", "team_id": "A", "segment_id": "S1",
              "kind": "group", "size": True}],
            segments=[{"segment_id": "S1"}], pool=4)
        with self.assertRaises(RosterValidationError):
            build_roster(req)

    def test_unknown_segment_rejected_when_strict(self):
        req = request_with(
            [group_receipt("R1", "A", "NOPE", 3)],
            segments=[{"segment_id": "S1"}], pool=4)
        with self.assertRaises(RosterValidationError):
            build_roster(req)

    def test_alias_fields_and_chinese_priority_fall_back_to_robust(self):
        payload = {
            "priority": "大团优先",
            "guide_pool": 6,
            "segments": ["A", "B"],
            "receipts": [
                {"id": "r1", "team": "t1", "segment": "A", "count": 12},
                {"id": "r2", "team": "t2", "segment": "B", "count": 2},
            ],
        }
        roster = build_roster(payload)  # 规范快路径 miss -> 通用路径
        self.assertEqual(roster["policy"]["priority"], "large_first")
        self.assertEqual(roster["totals"]["people"], 14)
        self.assertEqual(sum(roster["allocations"].values()), 6)
        self.assertGreater(roster["allocations"]["A"], roster["allocations"]["B"])

    def test_explicit_robust_backend_matches_fast_on_canonical(self):
        req, _ = ShapeInvarianceTests()._group_and_split()
        fast = build_roster(req)
        batch = ingest_batch(req, backend="robust")
        robust = plan_roster(batch)
        self.assertEqual(fast["checksum"], robust["checksum"])


class PipelineTests(unittest.TestCase):
    def test_ingest_then_plan_equals_one_shot_and_overrides_are_pure(self):
        req = request_with([group_receipt("g1", "A", "T01", 18),
                            person_receipt("p1", "B", "T11", "P1")])
        one_shot = build_roster(req)
        batch = ingest_batch(req)
        again = plan_roster(batch)
        self.assertEqual(again["checksum"], one_shot["checksum"])

        flipped = plan_roster(batch, priority="small_first")
        self.assertEqual(flipped["policy"]["priority"], "small_first")
        # 覆盖不修改批次本身：原规划仍是大团口径。
        self.assertEqual(plan_roster(batch)["policy"]["priority"], "large_first")

        closed = plan_roster(batch, closures=["T01"])
        self.assertEqual(closed["allocations"]["T01"], 0)
        self.assertEqual(sum(closed["allocations"].values()), 24)
        self.assertNotIn("T01", {r["segment_id"] for r in
                                 [row for row in plan_roster(batch)["segments"]
                                  if row["status"] == "closed"]})


class DraftBoardTests(unittest.TestCase):
    def _two_requests(self):
        first = request_with([group_receipt("g1", "A", "T01", 12)],
                             batch_id="v1")
        second = request_with(
            [group_receipt("g1", "A", "T01", 12),
             group_receipt("late1", "C", "T03", 15)],
            closures=["T07"], batch_id="v2")
        return first, second

    def test_one_shot_switch_between_previous_and_new(self):
        first, second = self._two_requests()
        board = DraftBoard()
        d1 = board.prepare(first, note="上一稿")
        board.switch()
        self.assertEqual(board.active().draft_id, d1.draft_id)

        d2 = board.prepare(second, note="新稿：补录+封闭")
        self.assertEqual(board.query("active")["checksum"], d1.checksum)
        self.assertEqual(board.query("candidate")["checksum"], d2.checksum)
        old_alloc = board.query("active")["allocations"]
        # 新稿中 T07 封闭、迟到大团进入 T03。
        new_view = board.query("new")
        self.assertEqual(new_view["allocations"]["T07"], 0)
        self.assertEqual(old_alloc["T07"], 1)
        self.assertGreater(new_view["allocations"]["T03"], old_alloc["T03"])

        result = board.switch()
        self.assertEqual(result["event"], "switched")
        self.assertEqual(board.active().draft_id, d2.draft_id)
        self.assertEqual(board.previous().draft_id, d1.draft_id)
        self.assertEqual(board.query("previous")["checksum"], d1.checksum)
        with self.assertRaises(DraftConflict):
            board.switch()  # 同一轮一次性切换不可重复

    def test_keep_previous_is_terminal_choice(self):
        first, second = self._two_requests()
        board = DraftBoard()
        d1 = board.prepare(first)
        board.switch()
        d2 = board.prepare(second)
        result = board.keep_previous()
        self.assertEqual(result["event"], "kept_previous")
        self.assertEqual(board.active().draft_id, d1.draft_id)
        self.assertIsNone(board.candidate())
        with self.assertRaises(DraftConflict):
            board.keep_previous()

    def test_same_batch_replay_returns_same_draft(self):
        first, _ = self._two_requests()
        board = DraftBoard()
        d1 = board.prepare(first)
        d2 = board.prepare(first)
        self.assertIs(d1, d2)
        self.assertEqual(len(board.events()), 2)  # prepared + prepare_replay

    def test_concurrent_prepare_same_request_is_deduplicated(self):
        first, _ = self._two_requests()
        board = DraftBoard()
        results: list[str] = []
        errors: list[Exception] = []

        def worker():
            try:
                results.append(board.prepare(first).draft_id)
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(set(results), {results[0]})

    def test_query_unknown_scope_and_missing_draft_conflict(self):
        board = DraftBoard()
        with self.assertRaises(DraftConflict):
            board.query("active")
        board.prepare(self._two_requests()[0])
        with self.assertRaises(DraftConflict):
            board.query("previous")
        with self.assertRaises(DraftConflict):
            board.query("bogus")


class CliTests(unittest.TestCase):
    def _run_cli(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = roster_cli_main(argv)
        return code, stdout.getvalue()

    def test_demo_command_runs_and_reports_all_invariants(self):
        code, output = self._run_cli(["demo"])
        self.assertEqual(code, 0, output)
        report = json.loads(output)
        self.assertTrue(report["shape_equivalence"]["same_planning"])
        self.assertTrue(report["rerun_idempotent"])
        self.assertTrue(report["switch"]["new_adopted"])
        self.assertTrue(report["switch"]["second_switch_rejected"])
        self.assertTrue(report["keep_previous_path"]["keeps_previous"])
        inv = report["invariants"]
        self.assertEqual(inv["previous_guides_sum"], 24)
        self.assertEqual(inv["new_guides_sum"], 24)
        self.assertEqual(inv["t07_new_guides"], 0)
        self.assertTrue(inv["late_people_counted_once"])

    def test_build_command_from_file(self):
        payload = request_with(
            [group_receipt("g1", "A", "T01", 12), person_receipt("p1", "B", "T10", "P1")]
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "request.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            code, output = self._run_cli(["build", str(path)])
        self.assertEqual(code, 0, output)
        roster = json.loads(output)
        self.assertEqual(roster["totals"]["guides"], 24)
        self.assertEqual(len(roster["segments"]), 18)

    def test_build_stdin_and_compact(self):
        payload = request_with([group_receipt("g1", "A", "T01", 5)])
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        old_stdin = sys.stdin
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
        try:
            code, output = self._run_cli(["build", "-", "--compact"])
        finally:
            sys.stdin = old_stdin
        self.assertEqual(code, 0, output)
        self.assertNotIn("\n  ", output)  # compact 输出无缩进
        self.assertEqual(json.loads(output)["totals"]["guides"], 24)

    def test_bench_memory_probe_command(self):
        code, output = self._run_cli(["bench", "--memory-probe"])
        self.assertEqual(code, 0, output)
        probe = json.loads(output)
        self.assertTrue(probe["rss_pass"])
        self.assertLessEqual(probe["peak_rss_mb"], 128)

    def test_invalid_input_returns_json_error_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"priority": "nope", "receipts": []}', encoding="utf-8")
            code, output = self._run_cli(["build", str(path)])
        self.assertEqual(code, 2)
        error = json.loads(output)
        self.assertEqual(error["error"], "roster_error")

    def test_root_app_roster_builds_shipped_example(self):
        example = REPO_ROOT / "examples" / "roster-request.json"
        proc = subprocess.run(
            [sys.executable, "-m", "app", "roster", str(example)],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        roster = json.loads(proc.stdout)
        self.assertEqual(roster["totals"]["segments"], 18)
        self.assertEqual(roster["totals"]["guides"], 24)


if __name__ == "__main__":
    unittest.main()
