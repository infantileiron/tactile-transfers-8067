"""``python3 -m app.roster`` 命令行入口。

子命令：

* ``demo``       跑通 18 段 / 24 人、团登记与拆分等价、补录+封闭、一次性切换；
* ``build FILE``  从 JSON 请求文件生成清单（``FILE=-`` 读标准输入）；
* ``bench``      80,000 回执 / 520 段规模的 p95 与内存核验；
* ``gen-sample FILE``  写出一份可直接 build 的样例请求。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from app.roster.benchmark import memory_probe, run_benchmark
from app.roster.board import DraftBoard
from app.roster.errors import DraftConflict, RosterError
from app.roster.planner import build_roster, planning_signature

REPO_ROOT = Path(__file__).resolve().parents[2]


def _emit(value: Any, *, pretty: bool = True) -> None:
    if pretty:
        text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    sys.stdout.write(text + "\n")


def _read_request(path: str) -> dict[str, Any]:
    if path == "-":
        raw = sys.stdin.buffer.read()
    else:
        raw = Path(path).read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RosterError(f"请求 JSON 解析失败：{error}") from error
    if not isinstance(payload, dict):
        raise RosterError("请求必须是 JSON 对象")
    return payload


def _demo_requests() -> tuple[dict[str, Any], dict[str, Any]]:
    """构造基线批次与「补录迟到回执 + 封闭 T07」后的新批次。"""

    segments = [
        {"segment_id": f"T{i:02d}", "name": f"换乘段 {i:02d}", "kind": "transfer"}
        for i in range(1, 19)
    ]

    def base_receipts() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        rid = 0

        def add(row: dict[str, Any]) -> None:
            nonlocal rid
            rid += 1
            row.setdefault("receipt_id", f"D-R{rid:04d}")
            rows.append(row)

        # 大团整团登记（每段若干），T01/T02/T03 大团最密集。
        big_groups = {
            "T01": [("TEAM-A1", 18), ("TEAM-A2", 12), ("TEAM-A3", 10)],
            "T02": [("TEAM-B1", 16), ("TEAM-B2", 9)],
            "T03": [("TEAM-C1", 20), ("TEAM-C2", 11), ("TEAM-C3", 8)],
            "T04": [("TEAM-D1", 14)],
            "T05": [("TEAM-E1", 10)],
            "T06": [("TEAM-F1", 9)],
            "T08": [("TEAM-H1", 12)],
            "T09": [("TEAM-I1", 8)],
        }
        for seg, teams in big_groups.items():
            for team, size in teams:
                add({"team_id": team, "segment_id": seg, "kind": "group", "size": size})

        # 小团：以拆成个人的多张登记呈现（每队 2..6 张 1 人回执），
        # 集中在 T10..T15，体现「小团多的段」。
        small_split = {
            "T10": [("TEAM-J1", 6), ("TEAM-J2", 4), ("TEAM-J3", 3)],
            "T11": [("TEAM-K1", 5), ("TEAM-K2", 2), ("TEAM-K3", 2), ("TEAM-K4", 3)],
            "T12": [("TEAM-L1", 4), ("TEAM-L2", 3), ("TEAM-L3", 2)],
            "T13": [("TEAM-M1", 3), ("TEAM-M2", 2)],
            "T14": [("TEAM-N1", 2), ("TEAM-N2", 2), ("TEAM-N3", 2)],
            "T15": [("TEAM-O1", 3)],
            "T16": [("TEAM-P1", 2)],
            "T17": [("TEAM-Q1", 2)],
            "T18": [("TEAM-R1", 2)],
            "T07": [("TEAM-G1", 3), ("TEAM-G2", 2)],
        }
        for seg, teams in small_split.items():
            for team, members in teams:
                for person in range(1, members + 1):
                    add({
                        "team_id": team,
                        "segment_id": seg,
                        "kind": "individual",
                        "person_id": f"{team}-P{person}",
                        "size": 1,
                    })

        # 再给 T01 补一支以拆分形态登记的同规模队伍，供形态等价对照
        # （等价对照在 demo 中用独立请求完成，这里保持基线单一形态）。
        return rows

    base = {
        "batch_id": "demo-base-1800",
        "window": {"start": "18:00", "end": "18:30"},
        "guide_pool": 24,
        "priority": "large_first",
        "large_group_size": 8,
        "segments": segments,
        "receipts": base_receipts(),
    }

    # 形态等价请求：把所有整团回执逐条展开为 size=1 的个人回执。
    split_receipts: list[dict[str, Any]] = []
    split_seq = 0
    for row in base["receipts"]:
        if row.get("kind") == "group":
            for person in range(1, int(row["size"]) + 1):
                split_seq += 1
                split_receipts.append({
                    "receipt_id": f"SPLIT-{split_seq:05d}",
                    "team_id": row["team_id"],
                    "segment_id": row["segment_id"],
                    "kind": "individual",
                    "person_id": f"{row['team_id']}-G{person}",
                    "size": 1,
                })
        else:
            split_receipts.append(dict(row))
    shape_request = {**base, "batch_id": "demo-shape-split", "receipts": split_receipts}

    # 新稿：全量批次 = 基线 + 迟到回执（T03 再来一个大团、T11 补两张个人），
    # 并临时封闭 T07。
    late = [
        {"receipt_id": "LATE-0001", "team_id": "TEAM-C9", "segment_id": "T03",
         "kind": "group", "size": 15},
        {"receipt_id": "LATE-0002", "team_id": "TEAM-K9", "segment_id": "T11",
         "kind": "individual", "person_id": "TEAM-K9-P1", "size": 1},
        {"receipt_id": "LATE-0003", "team_id": "TEAM-K9", "segment_id": "T11",
         "kind": "individual", "person_id": "TEAM-K9-P2", "size": 1},
        # 重放一条基线回执，验证同批重跑不重复计数。
        dict(base["receipts"][0]),
    ]
    new_request = {
        **base,
        "batch_id": "demo-new-1820",
        "closures": ["T07"],
        "receipts": base["receipts"] + late,
    }
    return base, shape_request, new_request


def _cmd_demo(_args: argparse.Namespace) -> int:
    base, shape_request, new_request = _demo_requests()

    group_roster = build_roster(base)
    split_roster = build_roster(shape_request)
    group_plan = planning_signature(group_roster)
    split_plan = planning_signature(split_roster)
    shape_equal = group_plan == split_plan and (
        group_roster["allocations"] == split_roster["allocations"]
    )

    # 重跑同一批：幂等。
    rerun = build_roster(base)
    rerun_equal = rerun["checksum"] == group_roster["checksum"]

    board = DraftBoard()
    draft_old = board.prepare(base, note="18:00 基线稿")
    board.switch()  # 首稿采纳为在役稿
    draft_new = board.prepare(new_request, note="补录迟到回执 + 封闭 T07")

    old_view = board.query("previous") if board.previous() else board.query("active")
    # 首稿切换后 active=旧稿；新候选出现时，沿用上一稿即当前 active。
    previous_roster = board.query("active")
    new_roster = board.query("candidate")

    switch_result = board.switch()
    after_active = board.query("active")

    second_switch_error: str | None = None
    try:
        board.switch()
    except DraftConflict as error:
        second_switch_error = str(error)

    # 另一条决策路径：新稿选择「沿用上一稿」。
    board_keep = DraftBoard()
    keep_old = board_keep.prepare(base)
    board_keep.switch()
    board_keep.prepare(new_request)
    keep_result = board_keep.keep_previous()
    keep_active = board_keep.query("active")

    def compact(roster: dict[str, Any]) -> dict[str, Any]:
        return {
            "checksum": roster["checksum"],
            "batch_id": roster["batch_id"],
            "totals": roster["totals"],
            "allocations": roster["allocations"],
            "segments": [
                {k: row[k] for k in ("segment_id", "status", "guides", "teams", "people",
                                     "large_teams", "small_teams", "demand_score")}
                for row in roster["segments"]
            ],
        }

    report = {
        "title": "点径站 18:00-18:30 值守清单演练",
        "window": {"start": "18:00", "end": "18:30"},
        "policy": group_roster["policy"],
        "shape_equivalence": {
            "group_checksum": group_roster["checksum"],
            "split_checksum": split_roster["checksum"],
            "group_plan_signature": group_plan,
            "split_plan_signature": split_plan,
            "same_allocation": group_roster["allocations"] == split_roster["allocations"],
            "same_planning": shape_equal,
        },
        "rerun_idempotent": rerun_equal,
        "previous_draft": {
            "draft_id": draft_old.draft_id,
            **compact(previous_roster),
        },
        "new_draft": {
            "draft_id": draft_new.draft_id,
            "changes": ["补录 3 条迟到回执（含 1 条基线重放）", "临时封闭 T07"],
            **compact(new_roster),
        },
        "query_before_switch": {
            "previous_checksum": previous_roster["checksum"],
            "new_checksum": new_roster["checksum"],
            "note": "查询可任选上一稿或新稿；切换为一次性原子决策",
        },
        "switch": {
            "event": switch_result["event"],
            "from_draft": switch_result["from_draft"],
            "to_draft": switch_result["to_draft"],
            "active_checksum_after": after_active["checksum"],
            "new_adopted": after_active["checksum"] == new_roster["checksum"],
            "second_switch_rejected": second_switch_error is not None,
            "second_switch_message": second_switch_error,
        },
        "keep_previous_path": {
            "event": keep_result["event"],
            "active_checksum": keep_active["checksum"],
            "keeps_previous": keep_active["checksum"] == previous_roster["checksum"],
        },
        "invariants": {
            "previous_guides_sum": sum(previous_roster["allocations"].values()),
            "new_guides_sum": sum(new_roster["allocations"].values()),
            "t07_previous_guides": previous_roster["allocations"].get("T07"),
            "t07_new_guides": new_roster["allocations"].get("T07"),
            "closed_segments_have_zero": all(
                row["guides"] == 0 for row in new_roster["segments"] if row["status"] == "closed"
            ),
            "all_24_assigned_when_open": new_roster["totals"]["guides"] == 24,
            "late_people_counted_once": new_roster["totals"]["people"]
                == group_roster["totals"]["people"]
                + 15  # TEAM-C9 大团
                + 2,  # TEAM-K9 两张个人
        },
    }
    _emit(report)
    ok = (
        shape_equal and rerun_equal
        and report["switch"]["new_adopted"]
        and report["switch"]["second_switch_rejected"]
        and report["keep_previous_path"]["keeps_previous"]
        and report["invariants"]["t07_new_guides"] == 0
        and report["invariants"]["all_24_assigned_when_open"]
        and report["invariants"]["late_people_counted_once"]
    )
    return 0 if ok else 3


def _cmd_build(args: argparse.Namespace) -> int:
    payload = _read_request(args.input)
    roster = build_roster(payload)
    _emit(roster, pretty=not args.compact)
    return 0


def _run_memory_probe_subprocess() -> dict[str, Any] | None:
    """在干净子进程中运行内存探针，取得可信的峰值 RSS。"""

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "app.roster", "bench", "--memory-probe"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        print(proc.stderr.strip(), file=sys.stderr)
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def _cmd_bench(args: argparse.Namespace) -> int:
    if getattr(args, "memory_probe", False):
        probe = memory_probe()
        _emit(probe)
        return 0 if probe["rss_pass"] else 1

    report = run_benchmark(
        receipts=args.receipts,
        segments=args.segments,
        transfer_segments=args.transfer,
        iterations=args.iterations,
        warmup=args.warmup,
    )

    probe = None
    if not args.no_memory_probe:
        probe = _run_memory_probe_subprocess()
        if probe is not None:
            report.memory_probe_rss_mb = probe.get("peak_rss_mb")
            report.memory_probe_pass = bool(probe.get("rss_pass"))

    _emit(report.to_dict())

    rss_ok = report.memory_probe_pass if report.memory_probe_pass is not None else report.rss_pass
    if report.p95_pass and rss_ok:
        print(
            f"BENCH OK: roster plan p95={report.roster_p95_ms}ms <= {report.p95_limit_ms}ms "
            f"(e2e build p95={report.build_e2e_p95_ms}ms, ingest p95={report.ingest_p95_ms}ms); "
            f"peak RSS probe={report.memory_probe_rss_mb or report.peak_rss_mb}MB "
            f"<= {report.rss_limit_mb}MB",
            file=sys.stderr,
        )
        return 0
    print(
        f"BENCH FAIL: roster p95={report.roster_p95_ms}ms (limit {report.p95_limit_ms}); "
        f"rss probe={report.memory_probe_rss_mb} in-process={report.peak_rss_mb}MB "
        f"(limit {report.rss_limit_mb}); p95_pass={report.p95_pass} rss_ok={rss_ok}",
        file=sys.stderr,
    )
    return 1


def _cmd_gen_sample(args: argparse.Namespace) -> int:
    base, _, _ = _demo_requests()
    Path(args.output).write_text(
        json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"wrote {args.output} ({len(base['receipts'])} receipts)", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m app.roster",
        description="点径站 18:00-18:30 换乘段值守清单生成与草稿切换",
    )
    sub = parser.add_subparsers(dest="roster_command", required=True)

    sub.add_parser("demo", help="演练完整业务流程并输出核验报告")

    build = sub.add_parser("build", help="从 JSON 请求生成值守清单")
    build.add_argument("input", help="请求 JSON 路径，- 表示标准输入")
    build.add_argument("--compact", action="store_true", help="输出紧凑 JSON")
    build.set_defaults(handler=_cmd_build)

    bench = sub.add_parser("bench", help="80k 回执 / 520 段性能与内存核验")
    bench.add_argument("--receipts", type=int, default=80_000)
    bench.add_argument("--segments", type=int, default=520)
    bench.add_argument("--transfer", type=int, default=18)
    bench.add_argument("--iterations", type=int, default=200)
    bench.add_argument("--warmup", type=int, default=30)
    bench.add_argument("--memory-probe", action="store_true",
                       help="只运行干净进程的峰值内存探针")
    bench.add_argument("--no-memory-probe", action="store_true",
                       help="跳过子进程内存探针")
    bench.set_defaults(handler=_cmd_bench)

    sample = sub.add_parser("gen-sample", help="写出样例请求 JSON")
    sample.add_argument("output")
    sample.set_defaults(handler=_cmd_gen_sample)

    demo = sub.choices["demo"]
    demo.set_defaults(handler=_cmd_demo)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except RosterError as error:
        _emit({"error": "roster_error", "message": str(error)}, pretty=True)
        return 2
    except (OSError, json.JSONDecodeError) as error:
        _emit({"error": "io_error", "message": str(error)}, pretty=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
