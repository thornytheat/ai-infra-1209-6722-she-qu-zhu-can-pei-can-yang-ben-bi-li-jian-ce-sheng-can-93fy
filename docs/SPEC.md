# 社区助餐正交实验与剩餐熔断技术规范 (`SPEC.md`)

## 1. 核心数据契约

### 1.1 助餐推荐请求 (`MealRecommendRequest`)
- `request_id`: `str`（非空唯一请求标识）
- `diner_id`: `str`（长者脱敏标识，用于 SHA-256 盐值哈希分桶）
- `canteen_id`: `str`（社区助餐点编号，如 `canteen_changshou_01`）
- `meal_slot`: `str`（餐次：`breakfast` | `lunch` | `dinner`）
- `requested_at`: `str`（严格带时区 UTC ISO-8601 时间戳）
- `dietary_tag`: `str`（`standard_balanced` | `soft_low_sodium` | `diabetic_low_gi` | `purine_controlled` | `dysphagia_puree`）
- `sodium_mg`: `float`（餐食钠含量估算值）
- `glycemic_load`: `float`（升糖负荷估算值）
- `texture_grade`: `str`（`regular` | `soft` | `minced` | `puree`）

### 1.2 生效时段与半开区间契约
- 所有供餐与实验生效区间均定义为左闭右开 `[window_start, window_end)`（UTC）。
- 任意两区间 `A` 与 `B` 判定重叠的充要条件为 `A.start < B.end and B.start < A.end`。
- 相邻衔接区间 `[06:00, 11:00)` 与 `[11:00, 14:00)` 不发生重叠，边界时刻 `11:00` 唯一归属后一区间。

### 1.3 分流裁决单 (`SlotAllocationVerdict`) & 回切凭证 (`RollbackVoucher`)
- `verdict_id`: `str`，包含 `exp_id`、`layer_id`、`bucket_id`、`winning_rule_id`、`winning_priority`、`assigned_variant`、`conflict_records`、`config_hash`。
- `voucher_id`: `str`，包含 `exp_id`、`from_version`、`to_version`、`trigger_reason`、`waste_rate`、`srm_p_value`、`fallback_variant`、`config_hash`、`issued_at`。

## 2. 核心算法与数值不变量

### 2.1 正交层优先级与配额守恒
- 规则优先级显式排序：
  `clinical_diet_hold (400) > exclusive_canteen (300) > orthogonal_layer (200) > baseline (100)`，同优先级按 `rule_id` 字典序决胜。调整输入规则列表顺序不改变胜出规则，所有被压制规则均写入 `conflict_records`。
- 桶配额采用最大余额法 (Hamilton Method) 分配至 `bucket_total = 1000` 个整数桶，保证各分组桶数之和严格等于 `1000`。
- 层间依赖图采用非递归 Tarjan SCC 检测环路，若存在环路则抛出 `LayerCycleError` 并返回完整环节点路径。

### 2.2 Welford 在线归约与 SRM 检验
- 剩餐率流式统计采用 Welford 单趟递推：
  `delta = x - mean; mean += delta / n; delta2 = x - mean; m2 += delta * delta2`。
- 样本标准差计算为 `sqrt(max(0.0, m2 / (n - 1)) + eps)`（`eps = 1e-9`），彻底消除大常数偏移（如 `1e5 + 1e-4`）下的方差抵消负值与零方差除零异常。
- 卡方 SRM 检验使用正则化不完全伽马函数计算右尾 `p_value`；当存在流量期望为 0 或全零剩餐基线桶时，返回显式空集状态码与空桶计数而不发生 `0/0` 除零崩溃。

### 2.3 平移 Softmax、温度校准与 Helmholtz 能量 OOD
- 对数概率归约：`m = max(logits)`，`lse = m + log(sum(exp(x_i - m)))`，确保 `±500` 极端输入不产生 `NaN`/`Inf`，并与 `Decimal` 高精度参考值偏差 `< 1e-6`。
- 概率数组经过 `Decimal` 六位量化与余数微调后严格满足 `sum(probs) == Decimal("1.000000")`。
- 温度缩放 `z / T` 后评估期望校准误差 (ECE)，并计算 Helmholtz 自由能 `E(x) = -T * logsumexp(z / T)`；当 `E(x) > helmholtz_energy_ood_threshold` 时标记 `ood_rejected = True` 并拒绝推荐探索变体。

## 3. 状态传播与缓存失效协议
- 实验版本每次发布、更新或熔断回滚均在 SQLite `BEGIN IMMEDIATE` 事务中验证 `expected_version == current_version`。
- 每次状态迁移重新生成规范化 `config_hash = sha256(canonical_json(active_config))`，并在 `StageCacheRegistry` 中立即作废 `meal_ortho_slots`、`waste_breaker` 与 `meal_ab_ledger` 的旧版本缓存条目。
