# 系统架构与数值对齐设计 (`DESIGN.md`)

## 1. 业务背景与工程目标

高压铝合金压铸生产线上，定模、动模、滑块与浇道周边埋设多组热电偶与水冷流量计。由于多条 PLC 采集分片网络抖动、空模预热、喷涂清洗以及离线重算批大小差异，朴素的浮点流式聚合常出现以下失真：

- 不同批切分、乱序到达或分片并行归约后均值与方差产生显著数值漂移；
- 空模、清洗、填充占位和缺失哨兵值混入有效压射统计，拉偏模温均值；
- 高基线热流密度（例如叠加偏置后的传感器读数）直接计算二阶矩导致有效数字抵消；
- 晚到或时钟超前的采样越界进入当前统计窗口，造成时间线泄漏；
- 微批梯度累积若在归一化前提前裁剪范数，导致不同切批步长更新不等价；
- 标定版次切换或回滚时，未清理的旧缓冲与残余分片污染新规则状态。

本工程通过纯 Python 3.11 标准库实现一套确定性数值对齐管线，确保逐条、微批、合批、乱序、多分片及带掩码运行结果保持一致。

## 2. 模块依赖 DAG

七个独立业务子包位于 `src/diecast_cavity_align/`，严格维持单向无环依赖，跨模块仅允许导入公开契约（`models.py`、`service.py`、`__init__.py`）：

```text
Level 0:  shot_cycle_loader          diecast_ckpt_db          cavity_mix_arbiter/ledger
                 |                          |                          |
Level 1:  cavity_flux_norm                  |                          |
                 |                          |                          |
Level 2:  die_zone_reducer                  |                          |
               /    \                       |                          |
Level 3: cooling_grad_sched  coldshut_drift_gate                     |
               \        |       /           |                          |
Level 4:       cavity_replay_bench <--------+                          |
                        |                                               |
Level 5:               cavity_mix_arbiter (models/service/scenario/perf/replay)
                        |  (depends on Level 0-3; owns cavity_sample_ledger)
Top:                engine.py -> cli.py / http_api.py
```

`cavity_mix_arbiter` 是家庭模多腔混排的裁定层：它只通过公开契约复用 loader/reducer/scheduler/gate，不修改 v1 数值路径；`engine.py` 在原管线之外附加运行该层并把结果挂到既有 `/shots` 响应。

## 3. 核心数值不变量设计

### 3.1 因果时间水位与掩码零贡献隔离 (`shot_cycle_loader`, `cavity_flux_norm`)

- 所有原始读数按 `(event_ts_ms, shot_id, zone_id, channel_id, shard_id)` 规范序重排后去重，保证任意分片到达顺序对应同一去重决策。
- 严格执行 `event_ts_ms <= watermark_ts_ms` 因果边界；超前样本统一归入 `future_fenced`，绝不参与当前窗口的均值、方差与梯度计算。
- `dry_cycle`、`die_wash`、`warmup_pad`、`missing_sentinel`、非有限浮点及超物理量程哨兵值被隔离至 `masked_out`，在归一化阶段输出 `active_mask=False`、`z_score=0.0`，对有效计数与二阶矩贡献恒为零。

### 3.2 高基线热流中心化与零方差保护 (`cavity_flux_norm`)

- 针对高偏置热流样本，在 34 位精度 `Decimal` 上下文内以同区规范最小值作为平移锚点，先计算相对锚点偏移再求中心化二阶矩，避免直接平方差引起的精度塌缩。
- 当型腔有效样本数为 0 时标记 `is_empty_zone=True`；当方差不大于 `variance_eps` 时标记 `is_zero_variance=True` 并返回有界 `z_score=0.0`，杜绝除零与 `NaN` 传播。

### 3.3 24 位定点 `Decimal` 精确分片归约与撤回 (`die_zone_reducer`)

- 每条有效读数在 56 位高精度上下文中量化为 24 位固定小数（`ROUND_HALF_EVEN`），再以共享最小锚点执行精确代数平移合并：
  - 若累加器 `(n, a, S1, S2)` 平移至新锚点 `a'`，令 `d = a - a'`，则 `S1' = S1 + n*d`，`S2' = S2 + 2*d*S1 + n*d^2`。
- 该运算满足精确交换律与结合律，使逐条流式、任意不等长微批、全量合批、随机乱序及多分片 Map-Reduce 产出完全一致的均值、方差与 SHA-256 状态摘要。
- 迟到或故障样本撤回直接扣除对应 24 位定点贡献，摘要基于最终规范矩生成，撤回后状态与从未写入该样本的基线严格一致。

### 3.4 切批不变冷却梯度累积与版次隔离 (`cooling_grad_sched`)

- 各微批按有效样本权重 `count` 累加线性热流/模温梯度（`Decimal` 40 位精度），在 `apply_accumulated_step` 时先按总样本权重归一化，再执行全局 L2 范数限幅与指数学习率衰减，确保 4 个微批累积与 1 个合批步进结果一致。
- 切换或回滚标定版次时显式清空未提交梯度缓冲并重置步号，阻断跨版次梯度泄漏。

### 3.5 防上下溢冷隔门控与离群通道隔离 (`coldshut_drift_gate`)

- 区域风险权重计算采用最大值平移后的指数归一化，概率映射采用分段稳定逻辑斯蒂变换，面对 `+1200` 或 `-1500` 等极端风险 logit 均保持有限值且权重和为 `1.0`。
- 基于跨区中位数与 MAD 尺度识别漂移超过 `drift_sigma_limit` 或极端偏离目标热流的传感器通道，将其标记为 `isolated_outlier` 并移出健康权重池。

### 3.6 SQLite WAL 乐观锁与跨模块规则版次传播 (`diecast_ckpt_db`, `engine.py`)

- 持久化层启用 `WAL`、`FOREIGN KEYS` 与 `BEGIN IMMEDIATE` 写事务。
- 每次提交校验当前激活版次及 `expected_revision`，并发过期写立即抛出 `OptimisticLockError` 并回滚内存快照；同键同摘要重放返回 `idempotent_replay=True`，同键异摘要拒绝提交。
- `rollback_rule_version` 在单事务内切换激活版次、标记新版次提交为 `superseded`，并同步通知 `cavity_flux_norm`、`die_zone_reducer`、`cooling_grad_sched` 与 `coldshut_drift_gate` 恢复目标版次检查点。

### 3.7 有界 O(N) 流式内存控制 (`cavity_replay_bench`)

- 归约器与调度器仅维护按型腔区数 `Z` 缩放的常量累加器，不保留历史全量样本列表。`benchmark_memory_scaling` 通过 `tracemalloc` 验证 `N` 与 `2N` 规模下峰值内存呈有界线性/近常量增长。

### 3.8 家庭模多腔混排的按腔隔离、裁定等价与对账恢复 (`cavity_mix_arbiter`)

针对“各腔喷涂节奏不同、邻腔热流互串、冷隔误报、水阀被带偏”，裁定层立下四条不变量：

1. **腔槽隔离归约（cavity-routed kernel）**：所有有效读数先经同一 loader 完成水位截断、掩码剥离与规范排序，再按 `cavity_id` 分槽；每腔拥有独立的 24 位定点 `DieZoneReducer`、独立 `CoolingGradientScheduler`（该腔回路单独做加权梯度与全局 L2 限幅）和独立 `ColdShutDriftGate`（跨区中位/MAD 只在本腔区域内计算）。池化的跨腔统计仅作为“串腔证据”计算，绝不进入按腔结论，从结构上消除邻腔共享归一化、共享风险权重与共享阀范数导致的误报/带偏。
2. **混批=逐腔整批的摘要级等价**：同一份样本集分别走“全局规范序交错流式分发（mixed runtime）”与“每腔独立整批内核（split reference）”两条代码路径，逐腔比较 `DieZoneReducer.global_state_digest()`、各区域均值/方差、阀流与冷隔概率；并以固定种子对到达顺序做一次确定性洗牌复检。只有全部腔 `digest_match && max_delta<=1e-9 && status_match` 时 `equivalence_passed=True`，报告 `report_digest` 与 SQLite 回执共同构成凭据。任意传输切分（微批/分片/乱序）因底层矩运算的交换结合律与调度加权累积不变量而得到同一结论。
3. **污染免疫**：`dry_cycle`/`die_wash`/`warmup_pad`/`missing_sentinel`/非有限值/超量程在 loader 阶段零贡献隔离；跨批重复以 `(cavity_id, shot_id, zone_id, channel_id)` 身份键在 `cavity_sample_ledger` 内容寻址折叠，首条规范样本为对账权威，重复投递只增加 `cross_batch_duplicates` 计数，不改变重建摘要。
4. **乱序分片与断电重启对账**：逻辑批可切为带 `fragment_seq/total` 的乱序分片，分片表记录到达序；文件库（WAL）落盘全部已收采样与回执。重启后新建 `CavityMixArbiter(db_path=...)`/`DiecastAlignmentEngine(db_path=...)` 调用 `reconcile(logical_batch_id)`，从台账重建规范 `CavityReading` 并运行同一按腔内核，输出分片齐套性、逐腔重建摘要与全量覆盖回执的核对结果；恢复结果与首次整批裁定严格一致。

**裁定策略（系统裁定并留凭据）**：`auto` 模式先计算相邻腔（默认按自然序链式相邻，亦可由 `adjacency` 显式给定）热流/模温序列的正相关对分、喷涂节奏中位间隔发散度、池化门控相对按腔门控的状态分歧与池化阀控相对按腔阀设定的最大偏差；当最强相邻对风险 `risk_score>=0.55`、或严格池化误分类且对分均值≥0.25、或节奏发散≥0.45 且存在耦合时裁决 `split`（逐腔独立整批，证据隔离最干净但批碎片数=腔数），否则裁决 `mixed`（一次混装顺应节拍、碎片最少，且腔槽内核已保证等价）。调用方可用 `packing_mode=mixed|split` 强制；裁定原因码、阈值、指标与等价证明全部进入报告与 `cavity_arbitration_receipts`/`audit_events`。

**性能非退化**：多腔流式路径复用同一单点评分与定点归约，每样本 Decimal 工作量与原单腔基线相同，额外状态仅为 `O(K)` 个腔级累加器/调度器；`benchmark_cavity_vs_single` 以相同读数总量、相同分块口径对比 `CavityReplayBench.benchmark_streaming`，默认阈值时间比≤3.0、峰值内存比≤2.35（K=1 同拓扑时间比≤2.0），`cavity-replay` 将其作为必过检查。

## 4. Phase-2 演进预留挂点

1. **动态混合微批打包对齐（已实现：`cavity_mix_arbiter`）**：在 `shot_cycle_loader` 扩展 `cavity_id` 身份位与别名解析，支持单次提交混装多腔变长序列并按腔分槽归约；配套 mixed-vs-split 摘要等价证明、`mixed`/`split` 证据裁定、SQLite 台账对账恢复与多腔性能对拍。
2. **双版次金丝雀影子评估（Canary Dual-Version Shadowing）**：在 `engine.py` 扩展只读影子版次管线，对新标定规则并行运行 `coldshut_drift_gate` 评估而不推进主表 `cavity_checkpoints` 修订号。
3. **离群分片自适应降权与增量对账快照（Adaptive Outlier Downweighting）**：在 `die_zone_reducer` 与 `coldshut_drift_gate` 之间增加连续漂移衰减因子接口，结合 `diecast_ckpt_db` 支持按水位区间导出增量对账快照。
