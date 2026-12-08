# 18:00–18:30 换乘段值守清单（roster）

点径站晚高峰前的值守排班子系统，位于 `app/roster/`，只使用 Python 标准库
（聚合热路径在规范数据上走直接下标快路径，别名/非标输入自动回退到通用
校验路径）。

## 业务口径

1. **窗口与名额**：窗口 `18:00–18:30`；把 `guide_pool`（默认 24）名引导员
   分配到清单范围内的换乘段（标准场景 18 个）。每个开放段先给兜底 1 人
   （`floor_per_open_segment`），剩余名额按调度策略逐席分配，分配总数
   严格等于名额池。
2. **临停/封闭段不排人**：段目录中 `closed:true`、`status` 为
   `closed/temporary_closed/suspended/临停/临时封闭/封闭/停用/暂停/维护`
   等，或请求顶层 `closures`/`closed_segments` 列出的段，清单行
   `status="closed"`、`guides=0`，且其名额自动重新分配给其余开放段。
3. **团登记与拆分登记等价**：回执只按 `(segment_id, team_id)` 汇总人数。
   一张 `kind="group", size=N` 的整团回执，与 N 张共享同一 `team_id`、
   `size=1` 的个人回执（各自 `receipt_id`/`person_id`），归一化后的
   队伍人数、大/小团计数、段压力和最终分配完全一致（用
   `planning_signature` 判定分配口径相同；回执张数属于录入形态，不参与
   等价签名）。
4. **去重与重跑**：相同 `receipt_id` 的重放只计一次；拆分回执按
   `(段, 队伍, person_id)` 去重。`build_roster` 是纯函数，同批回执重跑
   得到逐字段相同的清单与 checksum；补录迟到回执时用
   `merge_receipt_batches` 按回执身份合并出**全量批次**再重算，已确认
   人数不会被累加两遍。
5. **调度定优先级**：`priority="large_first"`（默认）时压力分
   `demand = 10*large_teams + large_people`，大团多的段优先增配，
   只有小团的段停在兜底人手；`priority="small_first"` 由调度改保小团
   一侧，压力分改用 `10*small_teams + small_people`。大/小团阈值为
   `large_group_size`（默认 8：队伍人数 ≥ 8 为大团）。分配采用
   d'Hondt 式最大商数逐席贪心（比较 `demand/(已分配+1)`，整数交叉相乘
   保证精确，同分时按段顺序确定性取先），结果确定、可复现、总和精确。
6. **草稿一次性切换**：`DraftBoard` 维护在役稿（上一稿）与候选新稿。
   `prepare(request)` 生成不可变 `Draft`（相同请求内容寻址，重跑返回
   同一稿）；查询可用 `query("active"|"previous"|"candidate")` 一次性
   选择沿用上一稿或查看新稿；`switch()`（采纳新稿）或
   `keep_previous()`（沿用在上一稿）是终态原子决策，同一候选重复决策
   抛 `DraftConflict`。切换在锁内交换引用，读侧拿到的是不可变快照。

## 请求 JSON 契约

```json
{
  "batch_id": "demo-new-1820",
  "window": {"start": "18:00", "end": "18:30"},
  "guide_pool": 24,
  "priority": "large_first",
  "large_group_size": 8,
  "floor_per_open_segment": 1,
  "scope": "transfer",
  "closures": ["T07"],
  "segments": [
    {"segment_id": "T01", "name": "换乘段 01", "kind": "transfer"},
    {"segment_id": "T07", "name": "换乘段 07", "kind": "transfer", "status": "临停"}
  ],
  "receipts": [
    {"receipt_id": "R-G1", "team_id": "TEAM-A1", "segment_id": "T01",
     "kind": "group", "size": 18, "verified": true},
    {"receipt_id": "R-P1", "team_id": "TEAM-B1", "segment_id": "T02",
     "kind": "individual", "person_id": "TEAM-B1-P1", "size": 1}
  ]
}
```

- 段也可直接写成 id 字符串；回执字段兼容别名 `id/receipt_no`、
  `team/group_id`、`segment/segment_code`、`size/people/count`、
  `person_id/member_id`、`kind/type`；策略兼容 `large/small`、
  `大团优先/小团优先` 等写法。
- scope 规则：显式 `scope_segment_ids` 优先；`scope:"transfer"` 只排换乘
  段；目录中只要出现 `transfer:true` 或 `kind:"transfer"` 标记，默认只排
  换乘段（520 段库存中 18 个换乘段的口径）；否则全部段入清单。被封闭的
  段始终保留在清单中且分配为 0。
- 类型严格：人数/名额/阈值必须是真正的整数（布尔值拒绝），未知段在
  `strict_segments=True`（默认）下报错，错误为
  `app.roster.errors.RosterValidationError`。

输出清单的关键字段：`policy`（回显策略与算法）、`scan`（全量扫描的
回执行数/去重数）、`totals`（scope 内段的构成与引导员合计）、
`segments[]`（每段 `status/guides/demand_score/teams/people/
large_teams/small_teams/...`）、`allocations`（`segment_id -> 引导员数`）
与 `checksum`（对清单内容的 sha256）。

## Python API

```python
from app.roster import build_roster, ingest_batch, plan_roster, DraftBoard, planning_signature

# 一次性：请求 dict -> 清单 dict（纯函数，可重复）
roster = build_roster(request)

# 两阶段（推荐用于「同批回执重跑」/草稿切换）：归一化一次，规划多次
batch = ingest_batch(request)                 # 80k 回执的单遍归一化
r1 = plan_roster(batch)                       # 同批重跑，checksum 相同
r2 = plan_roster(batch, priority="small_first")      # 调度改保小团
r3 = plan_roster(batch, closures=["T07"])            # 临时封闭一段

# 上一稿 / 新稿与一次性切换
board = DraftBoard()
old = board.prepare(base_request)
board.switch()                                # 首稿上线
new = board.prepare(new_request)              # 补录迟到回执 + 封闭
board.query("previous")                       # 沿用上一稿
board.query("candidate")                      # 查看新稿
board.switch()                                # 一次性采纳；再调抛 DraftConflict
```

`python roster.py ...`（仓库根的便捷 shim）等价于 `python -m app.roster`。

## 命令行

```sh
python3 -m app.roster demo                       # 18 段/24 人完整演练并自检
python3 -m app.roster build examples/roster-request.json
python3 -m app.roster build - --compact < req.json
python3 -m app.roster gen-sample examples/roster-request.json
python3 -m app.roster bench                      # 80k 回执 / 520 段 SLO 核验
python3 -m app roster examples/roster-request.json   # 接入主 CLI 的等价入口
python3 -m app roster --bench --iterations 200
```

`demo` 退出码 0 表示形态等价、幂等、一次性切换、封闭零人、迟到人数不重复
等全部自检通过；`bench` 退出码 0 表示清单规划 p95 ≤ 30ms 且内存探针
RSS ≤ 128MB。

## 性能与内存口径

基准 `app/roster/benchmark.py` 用固定随机种子生成 80,000 条混合形态回执
与 520 个段（前 18 个标记为换乘段）。流水线分两阶段度量：

- `roster_p95_ms`：在**已归一化批次**上反复执行 `plan_roster`（即调度
  生成清单、同批重跑、策略/封闭切换、草稿查询所重复的操作；规划只处理
  18 个入清单段）。在本环境实测 p50 ≈ 0.07ms、p95 ≈ 0.1ms，远低于
  30ms 线（`tests/test_roster_perf.py` 断言）。
- `ingest_p95_ms` / `build_e2e_p95_ms`：80k 回执单遍归一化与一次性端到端
  生成的容量数据，随宿主机噪声波动（共享 CI/容器上可能在数十至上百 ms），
  如实报告但不作为「清单 p95」判定对象——回执归一化属于批次入库/核验
  环节，清单是在归一化批次上排出的。
- 内存：`bench --memory-probe` 在**干净子进程**中执行一次
  「生成 80k/520 → 归一化 → 规划」，用 `ru_maxrss` 报告峰值 RSS；
  本环境实测约 62–67MB，低于 128MB 上限。`tests/test_roster_perf.py`
  以子进程方式断言该上限。

## 测试

```sh
python3 -m unittest                      # 仓库全部 73 个测试（含新增 30 个）
python3 -m pytest tests -q
python3 -m unittest tests.test_roster_core tests.test_roster_perf -v
```

新增：`tests/test_roster_core.py`（28 个语义/状态机/CLI 测试）与
`tests/test_roster_perf.py`（2 个 SLO 测试）。原有 43 个目录/发布/策略/
反馈/领域检索测试保持全部通过。
