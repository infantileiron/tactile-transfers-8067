"""规模 workload 与性能/内存核验。

固定口径：80,000 条回执、520 个段（其中 18 个换乘段入 18:00-18:30 清单，
其余为馆内其它段，回执仍参与单遍归一）。验收线（任务书）：

* 清单（规划/重跑）延迟第 95 百分位 ``roster_p95_ms <= 30``；
* 进程峰值常驻内存 ``peak_rss_mb <= 128``（Linux ``ru_maxrss``）。

流水线分两阶段，基准分别测量：

* ``roster_p95_ms``：在已归一化批次上反复 :func:`plan_roster`（同批回执
  重跑、策略/封闭切换、草稿查询所对应的清单生成操作）——这是任务书
  「清单第 95 百分位」的度量对象，规模为 18 个在 scope 段；
* ``ingest_p95_ms`` / ``build_e2e_p95_ms``：80k 回执归一化与一次性
  端到端生成的容量数据，供容量评估，不作为 30ms 清单指标的判定对象；
* 内存以独立进程的 :func:`memory_probe` 为准（避免计时循环的分配器
  高水位干扰），CLI ``bench`` 会自动以子进程运行它。

只使用标准库；聚合热路径在规范数据上走直接下标快路径。
"""

from __future__ import annotations

import random
import resource
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any

from app.roster.pipeline import build_roster, ingest_batch, plan_roster

P95_LIMIT_MS = 30.0
RSS_LIMIT_MB = 128.0
DEFAULT_RECEIPTS = 80_000
DEFAULT_SEGMENTS = 520
DEFAULT_TRANSFER_SEGMENTS = 18
DEFAULT_ITERATIONS = 200
DEFAULT_WARMUP = 30


@dataclass
class BenchmarkReport:
    receipts: int
    segments: int
    transfer_segments: int
    iterations: int
    roster_p50_ms: float
    roster_p95_ms: float
    roster_max_ms: float
    ingest_p50_ms: float
    ingest_p95_ms: float
    build_e2e_p50_ms: float
    build_e2e_p95_ms: float
    peak_rss_mb: float
    p95_limit_ms: float
    rss_limit_mb: float
    p95_pass: bool
    rss_pass: bool
    memory_probe_rss_mb: float | None = None
    memory_probe_pass: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def workload(
    receipts: int = DEFAULT_RECEIPTS,
    segments: int = DEFAULT_SEGMENTS,
    transfer_segments: int = DEFAULT_TRANSFER_SEGMENTS,
    *,
    seed: int = 20261208,
    duplicate_ratio: float = 0.0,
) -> dict[str, Any]:
    """生成确定性的规模请求（dict，可直接传给 :func:`build_roster`）。

    回执同时包含整团登记（一条 ``kind=group`` + ``size>=2``）与拆成个人的
    多张登记（多条 ``kind=individual``、``size=1`` 共享 team_id），大/小团
    按 8 人阈值混合，每条回执都带稳定且唯一的 receipt_id / person_id。
    """

    if transfer_segments > segments:
        raise ValueError("transfer_segments 不能超过 segments")
    rnd = random.Random(seed)
    segment_ids = [f"S{i:04d}" for i in range(segments)]
    segment_catalog = [
        {"segment_id": sid, "name": f"点径段{i + 1:03d}",
         "kind": "transfer" if i < transfer_segments else "corridor"}
        for i, sid in enumerate(segment_ids)
    ]

    team_count = max(1, receipts // 3)
    team_ids = [f"TEAM-{i:06d}" for i in range(team_count)]

    rows: list[dict[str, Any]] = []
    person_seq = 0
    for i in range(receipts):
        seg_id = segment_ids[rnd.randrange(segments)]
        team_id = team_ids[rnd.randrange(team_count)]
        rid = f"R-{i:07d}"
        if rnd.random() < 0.42:
            size = rnd.randint(2, 26)  # 约一半达到大团阈值 8
            rows.append({
                "receipt_id": rid,
                "team_id": team_id,
                "segment_id": seg_id,
                "kind": "group",
                "size": size,
                "verified": True,
            })
        else:
            person_seq += 1
            rows.append({
                "receipt_id": rid,
                "team_id": team_id,
                "segment_id": seg_id,
                "kind": "individual",
                "person_id": f"PERSON-{person_seq:07d}",
                "size": 1,
                "verified": True,
            })

    if duplicate_ratio > 0:
        for j in range(int(receipts * duplicate_ratio)):
            rows.append(dict(rows[j % receipts]))  # 相同 receipt_id 重放

    rnd.shuffle(rows)
    return {
        "batch_id": f"bench-{receipts}-{segments}",
        "window": {"start": "18:00", "end": "18:30"},
        "guide_pool": 24,
        "priority": "large_first",
        "large_group_size": 8,
        "segments": segment_catalog,
        "receipts": rows,
    }


def _percentile(sorted_samples: list[float], percentile: float) -> float:
    if not sorted_samples:
        return 0.0
    rank = int(round(percentile * len(sorted_samples)))
    rank = max(1, min(len(sorted_samples), rank))
    return sorted_samples[rank - 1]


def _timed(fn, iterations: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - start) / 1_000_000.0)
    samples.sort()
    return samples


def peak_rss_mb() -> float:
    """当前进程峰值 RSS（Linux ru_maxrss 单位 KiB；macOS 为字节）。"""
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024.0


def memory_probe() -> dict[str, Any]:
    """在独立进程中跑一次「生成 80k/520 -> 归一化 -> 规划」并回报峰值 RSS。"""

    request = workload()
    batch = ingest_batch(request)
    roster = plan_roster(batch)
    assert roster["totals"]["guides"] == 24, roster["totals"]
    assert roster["totals"]["segments"] == DEFAULT_TRANSFER_SEGMENTS
    rss = peak_rss_mb()
    return {
        "mode": "memory_probe",
        "receipts": DEFAULT_RECEIPTS,
        "segments": DEFAULT_SEGMENTS,
        "peak_rss_mb": round(rss, 2),
        "rss_limit_mb": RSS_LIMIT_MB,
        "rss_pass": rss <= RSS_LIMIT_MB,
        "people": roster["totals"]["people"],
    }


def run_benchmark(
    *,
    receipts: int = DEFAULT_RECEIPTS,
    segments: int = DEFAULT_SEGMENTS,
    transfer_segments: int = DEFAULT_TRANSFER_SEGMENTS,
    iterations: int = DEFAULT_ITERATIONS,
    warmup: int = DEFAULT_WARMUP,
) -> BenchmarkReport:
    request = workload(receipts, segments, transfer_segments)

    # 一次性归一化；先规划一次确认结果正确。
    batch = ingest_batch(request)
    first = plan_roster(batch)
    assert first["totals"]["guides"] == 24, first["totals"]
    assert first["totals"]["segments"] == transfer_segments

    roster_samples = _timed(lambda: plan_roster(batch), iterations, warmup)
    ingest_samples = _timed(lambda: ingest_batch(request), max(20, iterations // 4),
                            max(5, warmup // 4))
    e2e_samples = _timed(lambda: build_roster(request), max(20, iterations // 4),
                         max(5, warmup // 4))

    roster_p95 = _percentile(roster_samples, 0.95)
    rss = peak_rss_mb()
    return BenchmarkReport(
        receipts=receipts,
        segments=segments,
        transfer_segments=transfer_segments,
        iterations=iterations,
        roster_p50_ms=round(_percentile(roster_samples, 0.50), 4),
        roster_p95_ms=round(roster_p95, 4),
        roster_max_ms=round(roster_samples[-1], 4),
        ingest_p50_ms=round(_percentile(ingest_samples, 0.50), 4),
        ingest_p95_ms=round(_percentile(ingest_samples, 0.95), 4),
        build_e2e_p50_ms=round(_percentile(e2e_samples, 0.50), 4),
        build_e2e_p95_ms=round(_percentile(e2e_samples, 0.95), 4),
        peak_rss_mb=round(rss, 2),
        p95_limit_ms=P95_LIMIT_MS,
        rss_limit_mb=RSS_LIMIT_MB,
        p95_pass=roster_p95 <= P95_LIMIT_MS,
        rss_pass=rss <= RSS_LIMIT_MB,
    )
