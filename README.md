# 点径站·触觉步行换乘导引

展馆交通口按无台阶与触觉标线要求推荐换乘路径，用核验回执校准到达率。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `TG-COVER`。异常样例结果为空或需澄清。

## 业务流程

- 按入口出口和导引需求查找路线
- 记录已核验的抵达回执与失败回执
- 校准下一版路线得分
- 临停路线立即停止推荐

## 晚高峰值守清单（18:00–18:30）

`app/roster/` 实现十八个换乘段分配二十四名引导员的值守清单：整团/拆分
回执按队伍归一、形态等价；封闭（临停）段不排人且名额重分配；大团优先/
小团优先由调度策略切换；草稿支持上一稿/新稿的一次性原子切换，同批回执
重跑幂等、不重复计数。80k 回执/520 段下清单规划 p95 ≪ 30ms、峰值
RSS ≈ 62–67MB（上限 128MB）。

```sh
python3 -m app.roster demo                 # 完整业务演练与自检
python3 -m app.roster build examples/roster-request.json
python3 -m app.roster bench                # 性能/内存 SLO 核验（退出码 0 即达标）
python3 -m app roster examples/roster-request.json
```

字段契约、API 与性能口径见 [值守清单说明](docs/roster.md)。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
