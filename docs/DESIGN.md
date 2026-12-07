# 系统设计文档 · 医药O2O推荐正交实验分流与退单飙升熔断（`pharmacy_ab_arbiter`）

## 1. 系统定位与架构概览

- **项目名称**：医药O2O推荐正交实验分流与退单飙升熔断（`pharmacy_ab_arbiter`）
- **领域**：AI/ML - 搜索与推荐
- **交付形态**：纯 Python 3.11 标准库零第三方依赖后端服务（CLI + ThreadingHTTPServer API + SQLite WAL）
- **业务对象与输出**：对象：医药 O2O 购药推荐请求与正交实验层及退单率护栏；结果：确定性正交分流裁决单与退单飙升自动熔断回切凭证
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 正交盐值分桶映射 | 无状态 SHA-256 盐值分桶映射，严格保持单条与批量分流一致 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/rx_traffic_hasher/__init__.py`, `src/pharmacy_ab_arbiter/rx_traffic_hasher/contracts.py`, `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py`, `src/pharmacy_ab_arbiter/rx_traffic_hasher/service.py` | `tests/test_rx_traffic_hasher.py` |
| 多层正交路由裁决 | 处方合规/冷链/医保等规则显式优先级裁决，绑定配置哈希 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/ortho_layer_router/__init__.py`, `src/pharmacy_ab_arbiter/ortho_layer_router/contracts.py`, `src/pharmacy_ab_arbiter/ortho_layer_router/layer_router.py`, `src/pharmacy_ab_arbiter/ortho_layer_router/service.py` | `tests/test_ortho_layer_router.py` |
| SRM 拟合优度检测 | 卡方拟合优度样本偏移检验、Welford 方差归约与空分桶保护 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/srm_chi_inspector/__init__.py`, `src/pharmacy_ab_arbiter/srm_chi_inspector/contracts.py`, `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py`, `src/pharmacy_ab_arbiter/srm_chi_inspector/service.py` | `tests/test_srm_chi_inspector.py` |
| 退单飙升熔断状态机 | 局部极值平移 Softmax 决策概率评估，触发自动熔断切回基线 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/refund_spike_breaker/__init__.py`, `src/pharmacy_ab_arbiter/refund_spike_breaker/contracts.py`, `src/pharmacy_ab_arbiter/refund_spike_breaker/circuit_breaker.py`, `src/pharmacy_ab_arbiter/refund_spike_breaker/service.py` | `tests/test_refund_spike_breaker.py` |
| 万分位基点槽位分配 | 10,000 基点流量槽位最大余额法分配与总槽位守恒校验 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/bucket_budget_splitter/__init__.py`, `src/pharmacy_ab_arbiter/bucket_budget_splitter/contracts.py`, `src/pharmacy_ab_arbiter/bucket_budget_splitter/budget_allocator.py`, `src/pharmacy_ab_arbiter/bucket_budget_splitter/service.py` | `tests/test_bucket_budget_splitter.py` |
| 实验状态 WAL 仓储 | SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版切换与配置哈希广播 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/rx_exp_state_store/__init__.py`, `src/pharmacy_ab_arbiter/rx_exp_state_store/contracts.py`, `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py`, `src/pharmacy_ab_arbiter/rx_exp_state_store/service.py` | `tests/test_rx_exp_state_store.py` |
| 裁决账本与原子导出 | 分流裁决单、SRM 报警、熔断回切凭证持久化及原子 JSON 导出 | 模块门面 `service.py` | `src/pharmacy_ab_arbiter/rx_ab_audit_trail/__init__.py`, `src/pharmacy_ab_arbiter/rx_ab_audit_trail/contracts.py`, `src/pharmacy_ab_arbiter/rx_ab_audit_trail/ab_audit_ledger.py`, `src/pharmacy_ab_arbiter/rx_ab_audit_trail/service.py` | `tests/test_rx_ab_audit_trail.py` |

### 模块调用关系


- 基础层（无跨模块依赖）：`M1 rx_traffic_hasher`、`M3 srm_chi_inspector`、`M5 bucket_budget_splitter`
- 状态层：`M6 rx_exp_state_store` -> `{M5}`（及 `core/rx_wal_db.py`）
- 裁决与护栏层：`M2 ortho_layer_router` -> `{M1, M5, M6}`；`M4 refund_spike_breaker` -> `{M3, M6}`
- 账本层：`M7 rx_ab_audit_trail` -> `{M2, M4, M6}`（及 `core/rx_wal_db.py`）
- 所有跨模块调用仅通过 `__init__.py`、`contracts.py` 或 `service.py` 公开门面。


## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 规则顺序依赖 | 裁决前按 `(priority_rank, -specificity_score, rule_id)` 规范化排序，确保规则输入任意打乱后冲突胜出方与最终分流完全一致 | `src/pharmacy_ab_arbiter/ortho_layer_router/layer_router.py:36` | `tests/test_ortho_layer_router.py::TestOrthoLayerRouter::test_rule_permutation_invariance` |
| 离散配额舍入守恒分配 | 流量槽位分配不守恒 | 使用 `Decimal` 与 Hamilton 最大余额法分配 10,000 基点槽位，并强制校验连续半开区间总和严格等于 10,000 | `src/pharmacy_ab_arbiter/bucket_budget_splitter/budget_allocator.py:78` | `tests/test_bucket_budget_splitter.py::TestBucketBudgetSplitter::test_non_divisible_weights_strict_ten_thousand_bps_conservation` |
| 并发更新乐观锁冲突拦截 | 并发发版写锁冲突与脏覆盖 | 基于 SQLite WAL `BEGIN IMMEDIATE` 与 `WHERE current_version = ?` 乐观锁保护实验发版、熔断与回滚 | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:168` | `tests/test_rx_exp_state_store.py::TestRxExpStateStore::test_concurrent_optimistic_lock_only_one_winner` |
| 并发发版盐值/层占用冲突 | 不同层复用盐值破坏正交性、同层多实验互相挤压 | 发版校验置于 `BEGIN IMMEDIATE` 事务内，串行化后拒绝 `SALT_COLLISION` / `LAYER_OCCUPIED` 并保留旧版，HTTP 返回 `409` | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:132` | `tests/test_rx_exp_state_store.py::TestRxExpStateStore::test_concurrent_conflicting_deploys_serialized_and_rejected` |
| 分桶单位按层可选 | 夜间推荐按患者分桶导致两组争抢同店运力 | 每层声明 `bucket_unit`（`patient`/`pharmacy`），按药店分桶时以 `pharmacy_id` 为哈希键，同店自然流量落同一组 | `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py:82` | `tests/test_rx_traffic_hasher.py::TestRxTrafficHasher::test_pharmacy_bucket_unit_same_store_same_group` |
| 分桶规则更新指纹失效 | 旧配置指纹在分桶规则变更后仍被接受 | `bucket_unit` 参与 `config_hash` 计算，变更即生成新指纹，持旧 `expected_global_config_hash` 的请求被路由层拒绝 | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:23` | `tests/test_ortho_layer_router.py::TestOrthoLayerRouterPharmacyBucket::test_bucket_unit_update_invalidates_old_fingerprint` |
| 偏移检验跟随分桶单位 | 按店分桶时大店订单翻倍误触 SRM 告警 | 药店单位层以不同药店簇计数做卡方检验，订单/曝光波动不进入统计量，单一大店翻倍无法单独触发告警 | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:128` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_pharmacy_unit_big_store_order_doubling_no_alert` |
| 少药店场景结论时机 | 药店过少难以检出偏移，无限延长观察耽误扩量 | 有效单位数低于下限时 `KEEP_OBSERVING`，达到 `max_observe_windows` 后系统强制低功效出结论（`FORCED_CONCLUSION_LOW_POWER`） | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:128` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_pharmacy_unit_few_stores_keep_observing_then_forced_conclusion` |
| 极端得分数值溢出稳定性 | 极端 Logits Softmax 溢出与下溢 | 计算 Softmax 前对 logits 执行局部最大值平移 `x - max(logits)`，避免正溢出与 `0/0` NaN | `src/pharmacy_ab_arbiter/refund_spike_breaker/circuit_breaker.py:11` | `tests/test_refund_spike_breaker.py::TestRefundSpikeBreaker::test_extreme_logits_max_shifted_softmax_stability` |
| 单趟方差归约与零方差保护 | 大基数精度灾难与零方差除零 | 采用 Welford 在线均值与二阶矩归约抗 `1e9` 大基数偏移，并对零方差/空序列显式返回 `z_score=0.0` | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:77` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_welford_large_offset_resistance` |
| 空集与零正样本安全评测 | 空分桶 `0/0` 除零异常 | 暴露量或订单数为 0 时经 `safe_ratio` 返回 `0.0` 并标记空分桶及 `NO_TRAFFIC`，避免 `ZeroDivisionError` 或 `NaN` | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:16` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_all_empty_buckets_zero_over_zero_safe` |
| 单条与拼批推理结果一致性 | 批大小不一致导致分流漂移 | `assign_single` 与 `assign_batch` 共用无状态每请求 SHA-256 映射函数，确保 `batch=1` 与 `batch=N` 结果逐字一致 | `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py:117` | `tests/test_rx_traffic_hasher.py::TestRxTrafficHasher::test_batch_one_vs_batch_n_strict_parity` |
| 版本与参数变更缓存自动失效 | 状态版本升级后下游配置哈希失步 | M6 WAL 提交后同步广播 `config_hash` 与 `global_config_hash` 至 M2 路由、M4 熔断器与 M7 账本 | `src/pharmacy_ab_arbiter/rx_exp_state_store/service.py:43` | `tests/test_end_to_end.py::TestEndToEndArbiter::test_full_workflow_and_three_module_hash_propagation` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存；`bucket_unit` 参与指纹计算，分桶规则更新后旧指纹立即失效。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码；发版时的盐值跨层冲突与层占用冲突同样在事务内校验，并发发版串行化后拒绝冲突方并保留旧版。
- **分桶单位一致性**：每层分桶单位（患者/药店）在发版时确定并持久化，分流哈希键与 SRM 检验计数单位均跟随该声明，杜绝按店分桶却以订单量误判偏移。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
