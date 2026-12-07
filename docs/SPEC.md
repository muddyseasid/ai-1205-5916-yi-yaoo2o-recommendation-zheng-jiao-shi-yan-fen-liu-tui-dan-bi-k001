# 接口与状态机规范（SPEC）

## 1. HTTP API 契约

服务监听端口默认 `8000`（容器映射宿主机 `${PORT:-18716}:8000`），所有响应均为 `application/json; charset=utf-8`。

| 方法 | 路径 | 用途 | 状态码 |
| :--- | :--- | :--- | :--- |
| `GET` | `/healthz` | 探活 SQLite WAL 模式、表计数与 `global_config_hash` | `200` |
| `GET` | `/routes` | 返回接口清单、当前 `global_config_hash` 与活跃实验配置 | `200` |
| `POST` | `/api/v1/rxab/assign` | 对单条或批量医药 O2O 请求执行多层正交分流并落账 | `200` / `400` |
| `POST` | `/api/v1/rxab/guardrail/evaluate` | 执行 SRM 卡方检测与退单率飙升状态机，触发熔断即自动回切基线 | `200` / `400` / `409` |
| `POST` | `/api/v1/rxab/experiment/deploy` | 带 `expected_version` 乐观锁发版实验并广播新 `config_hash`；盐值跨层冲突或层被占用返回 `409` 并保留旧版 | `200` / `400` / `409` |
| `GET` | `/api/v1/rxab/audit/recent` | 查询最近分流裁决单、SRM 报警与熔断回切凭证 | `200` |

## 1.1 分桶单位（bucket_unit）与发版冲突

- 每个实验层可声明 `bucket_unit`：`patient`（默认，按患者分桶）或 `pharmacy`（按药店分桶，同一药店全部自然流量落入同一组，避免两组争抢同店运力）。
- `bucket_unit` 参与 `config_hash` 计算：分桶规则更新（如 `patient` → `pharmacy`）后旧配置指纹即刻失效，持旧 `expected_global_config_hash` 的分流请求被拒绝。
- 发版冲突在 `BEGIN IMMEDIATE` 事务内校验，并发发版串行化后拒绝冲突方并保留旧版：
  - `SALT_COLLISION`：不同层复用同一 `layer_salt`，HTTP `409`；
  - `LAYER_OCCUPIED`：目标层已被其他实验占用，HTTP `409`。

## 1.2 SRM 偏移检验与结论状态机

- 偏移检验跟随分桶单位：按患者分桶时检验曝光请求数；按药店分桶时检验不同药店（簇）计数，单一大店订单翻倍不会单独触发告警。
- 观测请求可携带 `window_seq`（1 起）与 `clusters`（各组药店数）；当有效单位数低于下限（患者 `min_sample_size`，药店 `min_cluster_count`）时：
  - `window_seq < max_observe_windows`：`srm_status=INSUFFICIENT_CLUSTERS`（或 `BELOW_MIN_SAMPLE`），`conclusion=KEEP_OBSERVING`，继续观察；
  - `window_seq >= max_observe_windows`：系统强制以低功效出结论（`conclusion=FORCED_CONCLUSION_LOW_POWER`），避免无限延长观察耽误扩量；
  - 达到下限即正常检验，`conclusion=CONCLUSIVE`。

## 2. CLI 子命令规范

入口：`PYTHONPATH=src python3 -m pharmacy_ab_arbiter.cli <subcommand>`

- `demo`：初始化 WAL 数据库，部署 3 个正交层实验（夜间重排层按药店分桶），路由样本请求，评估正常窗与退单飙升窗，触发自动熔断并验证 `config_hash` 同步传播与原子 JSON 导出。
- `degraded`：执行脏数据与退化边界自检，验证 `0/0` 空分桶、大基数零方差 Welford、极端 Softmax logits、非整除万分位槽位、单条/批量分流一致性、规则乱序不变性、乐观锁冲突拒绝与发版盐值/层占用冲突拒绝。
- `assign-traffic`：针对命令行参数或 `--input-file` 请求生成正交分流裁决单。
- `check-guardrail`：读取观测窗口 `--input-file` 执行护栏判定，可选 `--export-path` 原子导出快照。

## 3. 退单飙升熔断状态机

- `CLOSED`：正常分流状态，若治疗组退单率增量或 Welford Z-score 达到预警阈值，进入 `PROBATION`；若单窗增量达到严重阈值（`>= 1.4 * trip_refund_delta`），直接跃迁至 `OPEN_TRIPPED`。
- `PROBATION`：连续窗口持续超阈值或 Softmax 熔断概率达标时跃迁至 `OPEN_TRIPPED`；恢复正常则回到 `CLOSED`。
- `OPEN_TRIPPED`：调用 `RxExpStateService.trip_to_baseline` 将目标实验 10,000 基点槽位全量切回基线对照组，写入 `TRIPPED` 新版本并广播新 `config_hash` 至 M2、M4、M7，同时生成 `BREAKER_ROLLBACK_VOUCHER` 凭证。
- `HALF_OPEN`：冷却窗口归零且无预警后进入试探态，探测通过恢复 `CLOSED`，失败再次 `OPEN_TRIPPED`。
