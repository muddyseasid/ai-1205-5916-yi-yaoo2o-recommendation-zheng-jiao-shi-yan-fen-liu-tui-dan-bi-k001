# 接口与状态机规范（SPEC）

## 1. HTTP API 契约

服务监听端口默认 `8000`（容器映射宿主机 `${PORT:-18716}:8000`），所有响应均为 `application/json; charset=utf-8`。

| 方法 | 路径 | 用途 | 状态码 |
| :--- | :--- | :--- | :--- |
| `GET` | `/healthz` | 探活 SQLite WAL 模式、表计数与 `global_config_hash` | `200` |
| `GET` | `/routes` | 返回接口清单、当前 `global_config_hash` 与活跃实验配置 | `200` |
| `POST` | `/api/v1/rxab/assign` | 对单条或批量医药 O2O 请求执行多层正交分流并落账 | `200` / `400` |
| `POST` | `/api/v1/rxab/guardrail/evaluate` | 执行 SRM 卡方检测与退单率飙升状态机，触发熔断即自动回切基线 | `200` / `400` / `409` |
| `POST` | `/api/v1/rxab/experiment/deploy` | 带 `expected_version` 乐观锁发版实验并广播新 `config_hash` | `200` / `400` / `409` |
| `GET` | `/api/v1/rxab/audit/recent` | 查询最近分流裁决单、SRM 报警与熔断回切凭证 | `200` |

## 2. CLI 子命令规范

入口：`PYTHONPATH=src python3 -m pharmacy_ab_arbiter.cli <subcommand>`

- `demo`：初始化 WAL 数据库，部署 3 个正交层实验，路由样本请求，评估正常窗与退单飙升窗，触发自动熔断并验证 `config_hash` 同步传播与原子 JSON 导出。
- `degraded`：执行脏数据与退化边界自检，验证 `0/0` 空分桶、大基数零方差 Welford、极端 Softmax logits、非整除万分位槽位、单条/批量分流一致性、规则乱序不变性与乐观锁冲突拒绝。
- `assign-traffic`：针对命令行参数或 `--input-file` 请求生成正交分流裁决单。
- `check-guardrail`：读取观测窗口 `--input-file` 执行护栏判定，可选 `--export-path` 原子导出快照。

## 3. 退单飙升熔断状态机

- `CLOSED`：正常分流状态，若治疗组退单率增量或 Welford Z-score 达到预警阈值，进入 `PROBATION`；若单窗增量达到严重阈值（`>= 1.4 * trip_refund_delta`），直接跃迁至 `OPEN_TRIPPED`。
- `PROBATION`：连续窗口持续超阈值或 Softmax 熔断概率达标时跃迁至 `OPEN_TRIPPED`；恢复正常则回到 `CLOSED`。
- `OPEN_TRIPPED`：调用 `RxExpStateService.trip_to_baseline` 将目标实验 10,000 基点槽位全量切回基线对照组，写入 `TRIPPED` 新版本并广播新 `config_hash` 至 M2、M4、M7，同时生成 `BREAKER_ROLLBACK_VOUCHER` 凭证。
- `HALF_OPEN`：冷却窗口归零且无预警后进入试探态，探测通过恢复 `CLOSED`，失败再次 `OPEN_TRIPPED`。
