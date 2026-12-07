# 数据字典（DATA-DICTIONARY）

## 1. SQLite WAL 核心表结构

数据库文件默认由环境变量 `RX_AB_DB_PATH` 指定（容器内 `/app/var/pharmacy_ab.db`），开启 `PRAGMA journal_mode=WAL` 与 `BEGIN IMMEDIATE` 写事务。

### 1.1 `rx_experiment_head`（实验当前头指针表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `experiment_id` | `TEXT` | `PRIMARY KEY` | 实验唯一标识（如 `exp_rx_recall_v3`） |
| `layer_id` | `TEXT` | `NOT NULL` | 正交实验层标识（如 `L_RX_RECALL`） |
| `layer_salt` | `TEXT` | `NOT NULL` | SHA-256 分桶盐值（跨层唯一，发版事务内强制校验） |
| `baseline_variant` | `TEXT` | `NOT NULL` | 熔断回切目标基线对照组标识 |
| `current_version` | `INTEGER` | `NOT NULL` | 乐观锁当前单调递增版本号 |
| `state` | `TEXT` | `NOT NULL` | `ACTIVE` / `TRIPPED` / `ROLLED_BACK` |
| `config_hash` | `TEXT` | `NOT NULL` | 当前层配置规范化 SHA-256 摘要（含 `bucket_unit`） |
| `allocations_json` | `TEXT` | `NOT NULL` | 10,000 基点槽位连续区间 JSON |
| `guardrail_json` | `TEXT` | `NOT NULL` | 退单飙升护栏阈值 JSON |
| `updated_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 更新时间戳 |
| `bucket_unit` | `TEXT` | `NOT NULL DEFAULT 'patient'` | 分桶单位：`patient`（按患者）/ `pharmacy`（按药店，同店流量落同组） |

### 1.2 `rx_experiment_epochs`（实验不可变版本历史表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `epoch_pk` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | 自增主键 |
| `experiment_id` | `TEXT` | `NOT NULL` | 实验 ID |
| `version_num` | `INTEGER` | `NOT NULL, UNIQUE(experiment_id, version_num)` | 历史版本号 |
| `layer_id` | `TEXT` | `NOT NULL` | 实验层 ID |
| `state` | `TEXT` | `NOT NULL` | 该版本状态 |
| `config_hash` | `TEXT` | `NOT NULL` | 该版本配置摘要 |
| `allocations_json` | `TEXT` | `NOT NULL` | 槽位分配快照 |
| `guardrail_json` | `TEXT` | `NOT NULL` | 护栏阈值快照 |
| `operator` | `TEXT` | `NOT NULL` | 变更发起方 |
| `reason` | `TEXT` | `NOT NULL` | 变更原因 |
| `created_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 创建时间 |
| `bucket_unit` | `TEXT` | `NOT NULL DEFAULT 'patient'` | 该版本分桶单位快照（`patient` / `pharmacy`） |

### 1.3 `rx_breaker_state`（退单熔断状态表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `experiment_id` | `TEXT` | `PRIMARY KEY` | 实验 ID |
| `breaker_state` | `TEXT` | `NOT NULL` | `CLOSED` / `PROBATION` / `OPEN_TRIPPED` / `HALF_OPEN` |
| `consecutive_spikes` | `INTEGER` | `NOT NULL` | 连续超阈窗口计数 |
| `cooldown_remaining` | `INTEGER` | `NOT NULL` | 剩余冷却窗口数 |
| `last_z_score` | `REAL` | `NOT NULL` | 最近 Welford Z-score |
| `last_refund_delta` | `REAL` | `NOT NULL` | 最近退单率增量 |
| `last_trip_prob` | `REAL` | `NOT NULL` | 最近 Softmax 熔断概率 |
| `active_config_hash` | `TEXT` | `NOT NULL` | 已同步的实验配置哈希 |
| `updated_at` | `TEXT` | `NOT NULL` | 更新时间 |

### 1.4 `rx_ab_audit_ledger`（分流与熔断账本表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `audit_id` | `TEXT` | `PRIMARY KEY` | 唯一审计单号（如 `rbv-...`） |
| `record_kind` | `TEXT` | `NOT NULL` | `ASSIGNMENT_VERDICT` / `SRM_ALERT` / `GUARDRAIL_CHECK` / `BREAKER_ROLLBACK_VOUCHER` / `CONFIG_EPOCH_SYNC` |
| `experiment_id` | `TEXT` | `NOT NULL` | 关联实验 ID |
| `layer_id` | `TEXT` | `NOT NULL` | 关联实验层 ID |
| `config_hash` | `TEXT` | `NOT NULL` | 生效配置哈希 |
| `state_version` | `INTEGER` | `NOT NULL` | 关联状态版本号 |
| `payload_json` | `TEXT` | `NOT NULL` | 完整裁决单或凭证 JSON |
| `created_at` | `TEXT` | `NOT NULL` | 记录时间戳 |
