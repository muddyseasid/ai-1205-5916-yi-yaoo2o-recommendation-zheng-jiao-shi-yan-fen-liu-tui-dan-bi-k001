# 架构与核心设计 · 医药O2O推荐正交实验分流与退单飙升熔断 (`pharmacy_ab_arbiter`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 正交盐值分桶映射 | 正交盐值分桶映射；无状态 SHA-256 盐值分桶映射，严格保持单条与批量分流一致 | `src/pharmacy_ab_arbiter/rx_traffic_hasher/__init__.py` `src/pharmacy_ab_arbiter/rx_traffic_hasher/contracts.py` `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py` `src/pharmacy_ab_arbiter/rx_traffic_hasher/service.py` | `tests/test_rx_traffic_hasher.py` |
| 多层正交路由裁决 | 多层正交路由裁决；处方合规/冷链/医保等规则显式优先级裁决，绑定配置哈希 | `src/pharmacy_ab_arbiter/ortho_layer_router/__init__.py` `src/pharmacy_ab_arbiter/ortho_layer_router/contracts.py` `src/pharmacy_ab_arbiter/ortho_layer_router/layer_router.py` `src/pharmacy_ab_arbiter/ortho_layer_router/service.py` | `tests/test_ortho_layer_router.py` |
| SRM 拟合优度检测 | SRM 拟合优度检测；卡方拟合优度样本偏移检验、Welford 方差归约与空分桶保护 | `src/pharmacy_ab_arbiter/srm_chi_inspector/__init__.py` `src/pharmacy_ab_arbiter/srm_chi_inspector/contracts.py` `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py` `src/pharmacy_ab_arbiter/srm_chi_inspector/service.py` | `tests/test_srm_chi_inspector.py` |
| 退单飙升熔断状态机 | 退单飙升熔断状态机；局部极值平移 Softmax 决策概率评估，触发自动熔断切回基线 | `src/pharmacy_ab_arbiter/refund_spike_breaker/__init__.py` `src/pharmacy_ab_arbiter/refund_spike_breaker/contracts.py` `src/pharmacy_ab_arbiter/refund_spike_breaker/circuit_breaker.py` `src/pharmacy_ab_arbiter/refund_spike_breaker/service.py` | `tests/test_refund_spike_breaker.py` |
| 万分位基点槽位分配 | 万分位基点槽位分配；10,000 基点流量槽位最大余额法分配与总槽位守恒校验 | `src/pharmacy_ab_arbiter/bucket_budget_splitter/__init__.py` `src/pharmacy_ab_arbiter/bucket_budget_splitter/contracts.py` `src/pharmacy_ab_arbiter/bucket_budget_splitter/budget_allocator.py` `src/pharmacy_ab_arbiter/bucket_budget_splitter/service.py` | `tests/test_bucket_budget_splitter.py` |
| 实验状态 WAL 仓储 | 实验状态 WAL 仓储；SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版切换与配置哈希广播 | `src/pharmacy_ab_arbiter/rx_exp_state_store/__init__.py` `src/pharmacy_ab_arbiter/rx_exp_state_store/contracts.py` `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py` `src/pharmacy_ab_arbiter/rx_exp_state_store/service.py` | `tests/test_rx_exp_state_store.py` |
| 裁决账本与原子导出 | 裁决账本与原子导出；分流裁决单、SRM 报警、熔断回切凭证持久化及原子 JSON 导出 | `src/pharmacy_ab_arbiter/rx_ab_audit_trail/__init__.py` `src/pharmacy_ab_arbiter/rx_ab_audit_trail/contracts.py` `src/pharmacy_ab_arbiter/rx_ab_audit_trail/ab_audit_ledger.py` `src/pharmacy_ab_arbiter/rx_ab_audit_trail/service.py` | `tests/test_rx_ab_audit_trail.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 规则顺序依赖：裁决前按 `(priority_rank, -specificity_score, rule_id)` 规范化排序，确保规则输入任意打乱后冲突胜出方与最终分流完全一致 | `src/pharmacy_ab_arbiter/ortho_layer_router/layer_router.py:36` | `tests/test_ortho_layer_router.py::TestOrthoLayerRouter::test_rule_permutation_invariance` |
| INV-02 | 流量槽位分配不守恒：使用 `Decimal` 与 Hamilton 最大余额法分配 10,000 基点槽位，并强制校验连续半开区间总和严格等于 10,000 | `src/pharmacy_ab_arbiter/bucket_budget_splitter/budget_allocator.py:78` | `tests/test_bucket_budget_splitter.py::TestBucketBudgetSplitter::test_non_divisible_weights_strict_ten_thousand_bps_conservation` |
| INV-03 | 并发发版写锁冲突与脏覆盖：基于 SQLite WAL `BEGIN IMMEDIATE` 与 `WHERE current_version = ?` 乐观锁保护实验发版、熔断与回滚 | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:168` | `tests/test_rx_exp_state_store.py::TestRxExpStateStore::test_concurrent_optimistic_lock_only_one_winner` |
| INV-04 | 极端 Logits Softmax 溢出与下溢：计算 Softmax 前对 logits 执行局部最大值平移 `x - max(logits)`，避免正溢出与 `0/0` NaN | `src/pharmacy_ab_arbiter/refund_spike_breaker/circuit_breaker.py:11` | `tests/test_refund_spike_breaker.py::TestRefundSpikeBreaker::test_extreme_logits_max_shifted_softmax_stability` |
| INV-05 | 大基数精度灾难与零方差除零：采用 Welford 在线均值与二阶矩归约抗 `1e9` 大基数偏移，并对零方差/空序列显式返回 `z_score=0.0` | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:77` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_welford_large_offset_resistance` |
| INV-06 | 空分桶 `0/0` 除零异常：暴露量或订单数为 0 时经 `safe_ratio` 返回 `0.0` 并标记空分桶及 `NO_TRAFFIC`，避免 `ZeroDivisionError` 或 `NaN` | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:16` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_all_empty_buckets_zero_over_zero_safe` |
| INV-07 | 批大小不一致导致分流漂移：`assign_single` 与 `assign_batch` 共用无状态每请求 SHA-256 映射函数，确保 `batch=1` 与 `batch=N` 结果逐字一致 | `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py:117` | `tests/test_rx_traffic_hasher.py::TestRxTrafficHasher::test_batch_one_vs_batch_n_strict_parity` |
| INV-08 | 状态版本升级后下游配置哈希失步：M6 WAL 提交后同步广播 `config_hash` 与 `global_config_hash` 至 M2 路由、M4 熔断器与 M7 账本 | `src/pharmacy_ab_arbiter/rx_exp_state_store/service.py:43` | `tests/test_end_to_end.py::TestEndToEndArbiter::test_full_workflow_and_three_module_hash_propagation` |
| INV-09 | 分桶单位按层可选：每层 `bucket_unit` 为 `patient` 或 `pharmacy`，按药店分桶时以 `pharmacy_id` 为哈希键，同店自然流量落同一组，避免两组争抢同店运力 | `src/pharmacy_ab_arbiter/rx_traffic_hasher/salt_hasher.py:82` | `tests/test_rx_traffic_hasher.py::TestRxTrafficHasher::test_pharmacy_bucket_unit_same_store_same_group` |
| INV-10 | 分桶规则更新指纹失效：`bucket_unit` 参与 `config_hash` 计算，规则更新后旧配置指纹失效，持旧指纹请求被路由层拒绝 | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:23` | `tests/test_ortho_layer_router.py::TestOrthoLayerRouterPharmacyBucket::test_bucket_unit_update_invalidates_old_fingerprint` |
| INV-11 | 偏移检验跟随分桶单位：药店单位层以药店簇计数做卡方检验，大店订单翻倍不能单独触发告警；有效单位不足时 `KEEP_OBSERVING`，窗口预算耗尽由系统强制低功效出结论 | `src/pharmacy_ab_arbiter/srm_chi_inspector/srm_detector.py:128` | `tests/test_srm_chi_inspector.py::TestSrmChiInspector::test_pharmacy_unit_big_store_order_doubling_no_alert` |
| INV-12 | 并发发版冲突拒绝：盐值跨层冲突（`SALT_COLLISION`）与同层占用（`LAYER_OCCUPIED`）在 `BEGIN IMMEDIATE` 事务内校验，串行化后拒绝冲突方并保留旧版，HTTP 返回 `409` | `src/pharmacy_ab_arbiter/rx_exp_state_store/exp_wal_store.py:132` | `tests/test_rx_exp_state_store.py::TestRxExpStateStore::test_concurrent_conflicting_deploys_serialized_and_rejected` |
