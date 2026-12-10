> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 压铸铝合金模具型腔热平衡微批分片聚合与数值对齐 (`diecast_cavity_align`)

面向高压铝合金压铸（HPDC）多通道型腔热电偶与水冷回路的纯 Python 3.11 标准库后端服务。系统针对逐条、微批、合批、乱序与多分片压射采样执行精确数值对齐归约，结合因果时间水位截断、高基线热流中心化缩放、冷却水流量梯度累积与冷隔风险裁决，并通过 SQLite WAL 事务检查点保证规则版次切换与回滚隔离。

## 本机纯 Python 快速验证与 CLI 探测

项目零第三方依赖，仅依赖 Python 3.11 标准库，可在本机直接运行全量单元测试与 CLI 诊断命令：

```bash
# 1. 运行全量单元测试（unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 若本机已安装 pytest，也可直接执行
pytest -q

# 3. 运行压铸型腔热平衡合成流端到端演示
PYTHONPATH=src python3 -m diecast_cavity_align.cli demo

# 4. 执行多切批 / 乱序 / 分片 / 掩码 / 回滚等价对拍
PYTHONPATH=src python3 -m diecast_cavity_align.cli fault-replay --shots 64 --seed 9907

# 5. 运行流式吞吐、P95 时延与 O(N) 内存基线测试
PYTHONPATH=src python3 -m diecast_cavity_align.cli bench --items 600 --batches 20 --scaling-check

# 6. 家庭模多腔混排：端到端裁定演示（含乱序拆批 + 断电重启对账）
PYTHONPATH=src python3 -m diecast_cavity_align.cli cavity-demo --cavities 4 --shots 18 --seed 2611

# 7. 七项保证对抗对拍（混批=逐腔整批、干打/洗模/跨批重复免疫、乱序分片重启恢复、性能非退化）
PYTHONPATH=src python3 -m diecast_cavity_align.cli cavity-replay --cavities 4 --shots 18 --seed 2611

# 8. 多腔 vs 原单腔基线耗时/峰值内存对比
PYTHONPATH=src python3 -m diecast_cavity_align.cli cavity-bench --items 600 --cavities 4 --batch-size 30
```

### 家庭模多腔混排裁定契约（`cavity_mix_arbiter`）

- 压射采样入口的每条读数可携带 `cavity_id`（或 `cavity_code`/`mold_cavity`/`cavity_index` 等别名）；缺失时归入 `default` 单腔，v1 载荷与数值契约完全不变。
- 每个腔拥有独立的量化归约器、水冷梯度调度器（按该腔冷却回路做 L2 限幅与阀设定）和冷隔门控（仅用本腔区域做中位/MAD 漂移与风险归一），因此邻腔热流互串不会通过共享统计量带偏水阀或制造跨腔误报。
- 裁定策略（`packing_mode: auto|mixed|split`，也接受 SPEC 预留的 `uniform`/`ragged_masked`）：`auto` 依据相邻腔热流相关、池化门控/阀控失真证据与喷涂节奏发散度确定性裁决 `mixed`（顺应节拍、碎片最少）或 `split`（逐腔独立整批、证据隔离最干净）；调用方也可强制任一模式。
- 无论裁定结果如何，报告内置 **mixed 交错流式 vs 各腔单独整批** 的逐腔 SHA-256 摘要、均值/阀流/风险概率对比与确定性乱序复检，`equivalence_passed=true` 才会产出凭据；裁定、证据、等价证明与报告摘要写入 SQLite `cavity_arbitration_receipts` 并追加 `audit_events`（`CAVITY_MIX_ARBITRATED`）。
- 内容寻址台账 `cavity_sample_ledger` 以 `(cavity_id, shot_id, zone_id, channel_id)` 为身份键折叠跨批重复采样；`cavity_batch_fragments` 记录乱序分片序号；文件库在关闭重开（断电重启）后由 `CavityMixArbiter.reconcile(logical_batch_id)` / `GET /api/v1/diecast/cavity-reconcile` 重建全部已收采样并核对逐腔摘要。
- 干打（`dry_cycle`）、洗模填充（`die_wash`）、预热垫、缺失哨兵、非有限值与超量程值仍由 `shot_cycle_loader` 掩码隔离，对计数/矩/阀设定/冷隔结论零贡献。

## 系统架构与七大独立业务模块

核心包位于 `src/diecast_cavity_align/`，采用严格单向无环依赖（DAG），跨模块仅通过公开契约文件 `models.py` 与服务入口 `service.py` 交互：

| 独立子包 | 核心职责 |
| --- | --- |
| `shot_cycle_loader` | 压射模次型腔热电偶分片接入、因果时间水位截断、空模/清洗/填充掩码剥离与规范序排序；`CavityReading` 新增 `cavity_id` 模腔身份维度（兼容 `cavity_code`/`mold_cavity`/`cavity_index` 等别名），去重键与摘要按 `(cavity_id, shot_id, zone_id, channel_id)` 收敛 |
| `cavity_flux_norm` | 高基线模具热流密度锚点中心化缩放、零方差与空型腔通道防除零保护、版次裁剪边界 |
| `die_zone_reducer` | 定动模多冷却回路 24 位定点 `Decimal` 分片归约、逐条/微批/合批/乱序/分片精确合并与迟到模次撤回；新增单点评分 `add_reading` 流式入口 |
| `cooling_grad_sched` | 模温机水冷流量梯度微批累积、全局 L2 范数限幅、指数学习率衰减与规则版次切换缓冲清理 |
| `coldshut_drift_gate` | 冷隔/缩孔异常热区漂移检测、极端风险分防上下溢权重归一与离群热电偶通道隔离 |
| `diecast_ckpt_db` | SQLite WAL 标定库（`die_rule_versions`、`shot_commits`、`cavity_checkpoints`、`audit_events`）、`BEGIN IMMEDIATE` 乐观锁、幂等重放与回滚隔离 |
| `cavity_replay_bench` | 多切批/乱序/掩码/撤回等价对拍器与 `tracemalloc` O(N) 时延及内存伸缩基线 |
| `cavity_mix_arbiter` | **家庭模多腔混排裁定层**：按腔独立量化归约/水阀梯度/冷隔门控，混排 vs 逐腔整批摘要级等价证明；邻腔互串与喷涂节奏证据驱动的 `mixed`/`split` 裁定与回执；SQLite 内容寻址采样台账、乱序分片与断电重启对账恢复；多腔对单腔基线耗时/峰值内存非退化对拍（兼容别名包 `cavity_mix_arbitrator`、`cavity_batch_arbitration` 与顶层模块 `family_mold_mixer`、`family_cavity_arbiter`、`multi_cavity_align`、`mixed_batch_arbiter`） |

顶层 `engine.py` 负责串联上述模块并将当前激活标定规则版次同步至归一化、分片归约、冷却梯度调度与冷隔裁决门控；`process_shot_batch` 在保持 v1 响应契约不变的前提下，于同一压射采样入口附加 `cavity_reports`（按腔水阀设定 + 冷隔判定）与 `cavity_arbitration`（裁定、证据、等价凭据、台账计数）。

## HTTP 诊断与控制接口

启动本机纯 Python HTTP 服务：

```bash
PYTHONPATH=src python3 -m diecast_cavity_align.cli serve --host 127.0.0.1 --port 8000
```

已注册路由（前缀 `/api/v1/diecast/`）：

- `GET /healthz`：存活探针与当前激活规则版次
- `GET /routes`：列出全部已注册路由清单
- `POST /api/v1/diecast/shots`：提交压射热电偶采样批，执行水位过滤、掩码剥离、精确分片归约、冷却流梯度更新与检查点落盘；当读数携带 `cavity_id` 时，响应额外包含 `cavity_reports`（按腔 `valve_settings`/`water_valve_settings` 与 `coldshut` 冷隔判定）、`cavity_arbitration`（`decision` 裁定、`cross_talk` 证据、`equivalence` 等价凭据、`report_digest`/`receipt_id`）；请求体可选 `packing_mode`、`logical_batch_id`、`fragment_seq`、`fragment_total`、`cavity_order`、`adjacency`
- `POST /api/v1/diecast/cavity-mix`（别名 `/cavity-arbitrate`）：仅执行家庭模多腔混排裁定、等价证明与台账留痕，不推进 v1 全局检查点修订号
- `GET /api/v1/diecast/cavity-reconcile?logical_batch_id=<id>`：从 SQLite 台账重建已收采样与逐腔结论，返回分片齐套性、跨批重复计数、重建摘要与参考回执核对结果
- `GET /api/v1/diecast/checkpoint`：查询当前规则版次下的最新检查点修订号、型腔热平衡摘要与各冷却回路设定流量
- `GET /api/v1/diecast/audit?limit=30`：查询标定版次列表、批次提交台账与审计事件流（含 `CAVITY_MIX_ARBITRATED`）
- `POST /api/v1/diecast/rollback`：原子回滚激活标定规则版次，作废新版次脏提交并恢复目标版次状态摘要

详细架构说明与接口契约见 [docs/DESIGN.md](docs/DESIGN.md) 与 [docs/SPEC.md](docs/SPEC.md)。

## Phase-2 演进预留挂点

在保持当前 v1 数值与接口契约不变的前提下，设计与规范文档中预留了三类可扩展演进方向：

1. **动态混合微批打包对齐（已落地为 `cavity_mix_arbiter`）**：支持同一提交窗口内不同模穴数模具的变长微批打包，按 `cavity_id` 分槽独立归约，并以 mixed-vs-split 摘要等价证明与裁定回执保证混批结果等于各腔单独整批；`packing_mode` 已在 `/shots` 与 `/cavity-mix` 生效。后续可继续扩展按型腔掩码长度自动对齐的传输分片。
2. **双版次金丝雀影子回滚隔离**：允许在主规则版次运行的同时挂载只读影子版次并行评估冷隔风险，不污染主检查点序列。
3. **离群分片自适应降权与增量对账快照**：对持续漂移的热电偶分片引入平滑衰减权重，并支持按时间水位导出增量对账快照；`cavity_reconcile` 已提供按 `logical_batch_id` 的全量重建对账基础。

## 可选容器化部署

如需在隔离容器中启动 HTTP 服务（映射宿主机端口 `18456` 至容器 `8000`）：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18456/healthz
docker compose down
```
