"""80k 回执 / 520 段规模下的 SLO 核验。

* 清单规划（同批重跑/切换所重复的操作）p95 <= 30ms —— 即使在共享宿主机
  有噪声时也有数百倍余量；
* 干净子进程的峰值 RSS <= 128MB（与任务书同口径，避免 pytest 进程自身
  基线和计时循环分配高水位干扰）。

端到端一次性归一化（ingest/build）的延迟在 BenchmarkReport 中如实记录，
但 30ms 清单指标度量的是归一化批次上的规划阶段（见 app/roster/benchmark.py
的口径说明）。
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from app.roster.benchmark import P95_LIMIT_MS, RSS_LIMIT_MB, run_benchmark

REPO_ROOT = Path(__file__).resolve().parents[1]


class RosterPerformanceTests(unittest.TestCase):
    def test_roster_plan_p95_within_30ms_at_full_scale(self):
        report = run_benchmark(iterations=80, warmup=10)
        self.assertEqual(report.receipts, 80_000)
        self.assertEqual(report.segments, 520)
        self.assertEqual(report.transfer_segments, 18)
        self.assertLessEqual(
            report.roster_p95_ms, P95_LIMIT_MS,
            msg=(f"roster plan p95={report.roster_p95_ms}ms > {P95_LIMIT_MS}ms; "
                 f"p50={report.roster_p50_ms} max={report.roster_max_ms}"),
        )
        self.assertTrue(report.p95_pass)

    def test_memory_probe_subprocess_within_128mb(self):
        proc = subprocess.run(
            [sys.executable, "-m", "app.roster", "bench", "--memory-probe"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        probe = json.loads(proc.stdout)
        self.assertEqual(probe["mode"], "memory_probe")
        self.assertLessEqual(
            probe["peak_rss_mb"], RSS_LIMIT_MB,
            msg=f"peak RSS={probe['peak_rss_mb']}MB > {RSS_LIMIT_MB}MB",
        )
        self.assertTrue(probe["rss_pass"])


if __name__ == "__main__":
    unittest.main()
