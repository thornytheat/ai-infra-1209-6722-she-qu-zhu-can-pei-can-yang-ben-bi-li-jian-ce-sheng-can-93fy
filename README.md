> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 社区助餐菜品推荐正交实验分流与剩餐熔断 (`elder_meal_ab`)

面向社区长者助餐场景的菜品推荐 A/B 正交实验分流、样本比例偏移 (SRM) 检测与剩餐率自动熔断回切后端系统。全栈仅依赖 Python 3.11 标准库运行，支持离线 CLI、SQLite WAL 事务持久化和多线程 HTTP API 服务。

## 核心能力

- **请求入站与盐值分桶 (`canteen_req_in`)**：基于 SHA-256 盐值哈希对长者助餐请求进行确定性 1000 桶映射，按严格 UTC 半开区间 `[start, end)` 校验供餐时段与版本生效窗口，并识别膳食营养特征分布外信号。
- **正交层与互斥域裁决 (`meal_ortho_slots`)**：通过迭代 Tarjan 环检测校验实验层依赖拓扑，按 `clinical_diet_hold > exclusive_canteen > orthogonal_layer > baseline` 显式优先级仲裁多规则命中，结合最大余额法分配整数分桶配额并记录被覆盖冲突规则。
- **SRM 与 Welford 剩餐监测 (`meal_srm_guard`)**：采用单趟 Welford 在线算法监测剩餐率与退餐率方差（对大常数偏移及零方差安全），结合 Pearson 卡方检验与空桶保护识别流量分配异常。
- **剩餐熔断器与回切凭证 (`waste_breaker`)**：当处理组剩餐率超过安全阈值或 SRM p 值低于下限时触发熔断，签发配置哈希绑定的回切凭证并将流量切回对照组基线。
- **温度校准增益与能量拒识 (`meal_uplift_eval`)**：使用最大值平移的 LogSumExp/Softmax 计算长者菜品偏好概率，基于 `Decimal` 校验概率归一守恒，利用温度缩放降低 ECE 并通过 Helmholtz 自由能拦截 OOD 菜品候选，配合裁剪 IPS 评估净剩餐改善增益。
- **乐观锁实验中枢 (`meal_exp_hub`)**：基于 SQLite WAL + `BEGIN IMMEDIATE` 实施版本号乐观锁发布、熔断与回滚，校验同域实验时段重叠并在变更时向 `meal_ortho_slots`、`waste_breaker` 和 `meal_ab_ledger` 传播 `config_hash` 缓存失效通知。
- **分流裁决与凭证账本 (`meal_ab_ledger`)**：归档绑定 `config_hash` 的分流裁决单与熔断回切凭证，支持原子 JSON 导出与不可写路径降级回退。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 演示与异常退化链路

```bash
PYTHONPATH=src python3 -m elder_meal_ab.cli demo
PYTHONPATH=src python3 -m elder_meal_ab.cli degraded
```

### 启动 HTTP API 服务

```bash
PYTHONPATH=src EMA2_HOST=127.0.0.1 EMA2_PORT=19222 python3 -m elder_meal_ab.server
```

或使用容器编排一键启动：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19222/healthz
```

## HTTP API 路由

- `GET /healthz`：服务健康检查与数据库状态
- `GET /routes`：可用端点索引
- `POST /api/meal/route`：执行长者助餐请求正交分桶、优先级仲裁与分布外安全评估
- `POST /api/meal/guard/eval`：运行 SRM 与 Welford 剩餐监测并在超标时触发熔断回切凭证
- `POST /api/meal/exp/publish`：带版本乐观锁与时段冲突校验的实验发布
- `POST /api/meal/exp/rollback`：带版本乐观锁的实验熔断回滚与凭证签发
- `GET /api/meal/ledger`：查询绑定 `config_hash` 的分流裁决单与回切凭证账本
