> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 医药O2O推荐正交实验分流与退单飙升熔断 (`pharmacy_ab_arbiter`)

面向医药 O2O 购药搜索与推荐场景的纯 Python 3.11 标准库正交实验分流裁决与退单率护栏系统。系统提供多正交实验层 SHA-256 盐值分桶、万分位基点槽位守恒分配、处方/冷链/医保策略显式优先级裁决、SRM 卡方偏移检验与 Welford 方差归约、退单率飙升自动熔断回切基线及 SQLite WAL 审计账本。

## 核心能力与架构

- **零第三方依赖**：全部代码与测试仅使用 Python 3.11 标准库（`hashlib`、`sqlite3`、`http.server`、`decimal`、`math`、`dataclasses`、`unittest` 等）。
- **七个独立物理子包（严格 DAG）**：
  1. `rx_traffic_hasher`：SHA-256 盐值正交分桶，每层可选按患者或药店分桶（`bucket_unit`），保证 `batch=1` 与 `batch=N` 分流严格一致。
  2. `ortho_layer_router`：多层正交路由与多策略冲突显式优先级裁决，规则顺序任意调整结果不变。
  3. `srm_chi_inspector`：卡方拟合优度 SRM 检验（计数单位跟随分桶单位，按店分桶时以药店簇计数）、Welford 在线均值方差归约与 `0/0` 空分桶安全保护。
  4. `refund_spike_breaker`：退单飙升四态熔断机与局部极值平移 Softmax 概率校准，触发自动切回基线。
  5. `bucket_budget_splitter`：10,000 基点流量槽位 Hamilton 最大余额分配与总槽位守恒断言。
  6. `rx_exp_state_store`：SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版/熔断切换，事务内拒绝盐值跨层冲突与同层占用并保留旧版，向路由、熔断器与账本广播 `config_hash`。
  7. `rx_ab_audit_trail`：分流裁决单、SRM 报警与熔断回切凭证落账及 `tempfile + os.replace` 原子 JSON 导出。
- **分桶单位与偏移检验联动**：按药店分桶时同店自然流量落同一组，避免两组争抢同店运力；SRM 检验以药店簇计数，大店订单翻倍不单独触发告警；药店过少时先继续观察，窗口预算耗尽由系统强制低功效出结论，不耽误扩量。
- **分桶规则指纹失效**：`bucket_unit` 参与 `config_hash` 计算，分桶规则更新后旧配置指纹即刻失效。

## 本地运行与验证

### 1. 运行全部单元测试（69 项）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化边界诊断

```bash
PYTHONPATH=src python3 -m pharmacy_ab_arbiter.cli demo
PYTHONPATH=src python3 -m pharmacy_ab_arbiter.cli degraded
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src RX_AB_DB_PATH=./var/pharmacy_ab.db python3 -m pharmacy_ab_arbiter.server --host 127.0.0.1 --port 18716
```

### 4. 容器化启动（Compose）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18716/healthz
```
