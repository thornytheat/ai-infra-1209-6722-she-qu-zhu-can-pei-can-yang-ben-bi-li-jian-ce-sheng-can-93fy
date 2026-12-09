# 社区助餐菜品推荐正交实验分流与剩餐熔断系统设计 (`elder_meal_ab`)

## 1. 系统定位与核心目标

`elder_meal_ab` 面向社区长者助餐食堂的在线菜品推荐链路，承担两个核心职责：
1. 在高龄、慢病、吞咽分级等膳食安全约束下，执行确定性正交实验分流与互斥槽位仲裁，避免策略规则按书写顺序互相覆盖。
2. 持续监测各实验分组的剩餐率、退餐率与样本比例偏移 (SRM)，在指标异常恶化时自动触发熔断、签发版本可追溯的回切凭证，并将受影响流量稳定切回对照组基线。

## 2. 模块划分与单向依赖图

系统采用物理隔离的 7 个业务子包与 1 个共享持久化内核 (`core/meal_wal_store.py`)，严格保持无环有向图 (DAG) 依赖：

- `canteen_req_in`：入站助餐请求校验、SHA-256 盐值确定性 1000 桶哈希、严格 UTC 半开区间 `[start, end)` 供餐时段与窗口重叠判定、长者膳食信号预检。
- `meal_ortho_slots`：依赖 `canteen_req_in`。执行实验层拓扑非递归 Tarjan 环检测、显式优先级 (`clinical_diet_hold > exclusive_canteen > orthogonal_layer > baseline`) 仲裁、最大余额法桶配额守恒分配与冲突日志生成。
- `meal_srm_guard`：叶子监测模块。采用单趟 Welford 在线均值/方差归约规避大常数抵消与零方差除零，运行 Pearson 卡方 SRM 检验并对空桶/全负样本桶输出结构化空集状态。
- `waste_breaker`：依赖 `meal_srm_guard`。结合剩餐率上限、超对照增量、退餐率与 SRM p 值评估熔断状态，签发回切凭证并切回基线。
- `meal_uplift_eval`：依赖 `canteen_req_in` 与 `meal_ortho_slots`。实现最大值平移 LogSumExp/Softmax、温度缩放 ECE 校准、`Decimal` 概率和守恒校验、Helmholtz 自由能 OOD 拒识及裁剪 IPS 净增益估算。
- `meal_exp_hub`：依赖 `canteen_req_in`、`meal_ortho_slots`、`waste_breaker`。基于 SQLite WAL + `BEGIN IMMEDIATE` 实现乐观锁实验发布/熔断/回滚，检测同域生效区间重叠，并在策略变更时向关联模块传播 `config_hash` 缓存失效通知。
- `meal_ab_ledger`：依赖 `meal_ortho_slots`、`waste_breaker`、`meal_uplift_eval`、`meal_exp_hub`。归档绑定 `config_hash` 的正交分流裁决单与剩餐熔断回切凭证，支持原子 JSON 导出及只读路径降级容错。

## 3. 持久化与并发一致性

- **SQLite WAL 模式**：启用 `PRAGMA journal_mode=WAL` 与 `busy_timeout=5000`，写入事务使用 `BEGIN IMMEDIATE` 获取写锁并校验 `expected_version`，冲突时抛出明确错误码拒绝陈旧提交。
- **原子导出与降级回退**：账本导出先写入同目录临时文件并 `fsync`，再通过 `os.replace` 原子替换目标文件；若目标父路径不可写，捕获 `OSError` 并返回带诊断信息的回退结构。
- **配置哈希缓存失效**：上游实验规则、盐值或护栏阈值每次变更均重新计算规范化 SHA-256 `config_hash`，与阶段缓存键强绑定，保证配置更新后下游阶段不复用过期分流或熔断状态。

## 4. 异常护栏与退化路径

- **正常与退化样本同链路执行**：无论正常供餐请求还是含极端 logits、大偏移遥测、空样本桶、重叠供餐窗口或陈旧版本号的退化输入，全部经过同一套核心引擎路径，输出显式诊断码与裁决字段。
- **膳食安全优先**：当请求触发 `clinical_diet_hold` 或 Helmholtz 自由能超过 OOD 阈值时，系统立即阻断激进探索变体并回退至临床安全基线菜单。

## 5. 部署与运维接口

- **CLI 入口**：`python3 -m elder_meal_ab.cli {demo,degraded,route,guard,publish,rollback,ledger}`，全命令输出结构化 JSON。
- **HTTP 服务**：基于 `ThreadingHTTPServer` 监听配置端口（默认容器内 `8000`、宿主机映射 `19222`），提供 `/healthz`、`/routes` 及分流/护栏/实验/账本 REST 接口。
