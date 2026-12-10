# 数据契约、持久化表结构与接口规范 (`SPEC.md`)

## 1. 核心数据对象契约

### 1.1 `CavityReading` (`shot_cycle_loader.models`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `shot_id` | `str` | 压射模次唯一标识 |
| `event_ts_ms` | `int` | 模具采样事件时间戳（毫秒） |
| `ingest_ts_ms` | `int` | 分片接入时间戳（毫秒） |
| `shard_id` | `str` | 采集分片编号 |
| `zone_id` | `str` | 模具冷却热区编号（如 `zone-fixed-gate`） |
| `channel_id` | `str` | 热电偶通道编号 |
| `cavity_role` | `CavityRole` | 区域类型：`fixed_half` / `moving_half` / `slide_core` / `gate_runner` |
| `flux_kw_m2` | `float` | 型腔表面热流密度（kW/m^2） |
| `mold_temp_c` | `float` | 模具表面温度（摄氏度） |
| `coolant_flow_lpm` | `float` | 对应冷却回路水流量（L/min） |
| `flag` | `ShotFlags` | 模次状态：`normal` / `dry_cycle` / `die_wash` / `warmup_pad` / `missing_sentinel` |
| `rule_version` | `str` | 关联的标定规则版次 |
| `cavity_id` | `str` | 家庭模产品模腔身份（如 `cavity-1`/`C1`）；缺省为 `default`（原单腔语义）。请求体接受 `cavity_id`、`cavity_code`、`cavity`、`mold_cavity`、`cavity_no`、`cavity_index`（数值归一为 `cavity-N`）别名。去重键为 `(cavity_id, shot_id, zone_id, channel_id)` |

### 1.2 `ZoneThermalSummary` (`die_zone_reducer.models`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `zone_id` | `str` | 冷却热区编号 |
| `rule_version` | `str` | 标定规则版次 |
| `count` | `int` | 有效压射样本数 |
| `mean_flux` | `float` | 精确归约热流均值 |
| `variance_flux` | `float` | 精确归约热流总体方差 |
| `std_flux` | `float` | 热流标准差 |
| `mean_temp_c` | `float` | 模温均值 |
| `mean_flow_lpm` | `float` | 冷却水流量均值 |
| `energy_balance_index` | `float` | 相对目标热流的归一化平衡指数 |
| `digest` | `str` | 基于 18 位定点矩生成的 SHA-256 摘要 |

## 2. SQLite WAL 表结构 (`diecast_ckpt_db`)

数据库启用 `PRAGMA foreign_keys = ON`、`PRAGMA busy_timeout = 5000`，文件库启用 `PRAGMA journal_mode = WAL`。

- **`die_rule_versions`**：存储标定规则版本参数（`version` 主键、`target_flux_kw_m2`、`target_temp_c`、`max_grad_norm`、`drift_sigma_limit`、`max_z_clip`、`is_active`、`created_at_ms`、`note`）。
- **`shot_commits`**：记录批次提交台账（`batch_key` 主键、`rule_version`、`watermark_ts_ms`、`shot_count`、`status`、`state_digest`、`payload_digest`、`committed_at_ms`），支撑幂等重放与迟到撤回。
- **`cavity_checkpoints`**：存储按 `(rule_version, revision)` 唯一约束的检查点快照（`zone_summary_json`、`flow_state_json`、`state_digest`、`is_superseded`），用于乐观锁校验与版次回滚恢复。
- **`audit_events`**：按序记录规则注册、批次提交、批次撤回与版次回滚事件；多腔裁定另写 `CAVITY_MIX_ARBITRATED` 事件。

### 2.1 多腔裁定台账表 (`cavity_mix_arbiter.ledger`)

与上表同库（文件库启用 WAL），由 `CavitySampleLedger` 维护：

- **`cavity_sample_ledger`**：内容寻址采样台账，`identity_key` 为主键（`sha256(cavity_id|shot_id|zone_id|channel_id)`），另存 `content_key`、`disposition`（`accepted`/`masked`/`future_fenced`/`stale_expired`）、`logical_batch_id`、全部指标与首见批次/时间。跨批重复身份只折叠不双计，首条规范样本为对账权威。
- **`cavity_batch_fragments`**：乱序拆批分片台账（`batch_key` 主键、`logical_batch_id`、`fragment_seq`、`fragment_total`、`arrival_seq`、计数与摘要）。
- **`cavity_arbitration_receipts`**：裁定凭据回执（`kind=arbitration|reconciliation`、`decision_mode`、`equivalence_passed`、`report_digest`、完整 `report_json`）。

## 3. HTTP 接口契约

服务默认监听 `0.0.0.0:8000`（容器映射宿主机 `18456`），响应统一采用 `application/json; charset=utf-8`。

### 3.1 `GET /healthz`

返回 `200 OK`：

```json
{"active_rule_version": "v1", "service": "diecast-cavity-align", "status": "ok"}
```

### 3.2 `GET /routes`

返回 `200 OK`，包含全部已注册方法、路径与说明列表。

### 3.3 `POST /api/v1/diecast/shots`

请求体：

```json
{
  "batch_key": "hpdc-shift1-b001",
  "watermark_ts_ms": 1700000000500,
  "expected_revision": 0,
  "readings": [
    {
      "shot_id": "shot-0001",
      "event_ts_ms": 1700000000100,
      "shard_id": "shard-a",
      "zone_id": "zone-fixed-gate",
      "channel_id": "tc-01",
      "cavity_role": "gate_runner",
      "flux_kw_m2": 188.5,
      "mold_temp_c": 238.0,
      "coolant_flow_lpm": 19.5
    }
  ]
}
```

- `200 OK`：返回接受/掩码/截断计数、最新 `revision`、`state_digest`、`overall_action`、`zone_summaries`、`gate_report` 与 `flow_state`。
- `400 Bad Request`：JSON 解析失败或缺少必要字段。
- `409 Conflict`：乐观锁修订号冲突或幂等键负载摘要不一致。

### 3.4 `GET /api/v1/diecast/checkpoint`

返回 `200 OK`，包含 `active_rule`、`revision`、`watermark_ts_ms`、`state_digest`、`zone_summaries` 与 `flow_state`。

### 3.5 `GET /api/v1/diecast/audit?limit=30`

返回 `200 OK`，包含 `active_rule_version`、`rule_versions`、`commit_count`、`commits` 与 `audit_events`。

### 3.6 `POST /api/v1/diecast/rollback`

请求体：`{"target_version": "v1", "reason": "revert canary calibration"}`

- `200 OK`：返回 `from_version`、`to_version`、`restored_revision`、`invalidated_batches`、`restored_digest` 与 `current_state_digest`。
- `404 Not Found`：目标规则版次不存在。

### 3.7 `POST /api/v1/diecast/cavity-mix`（别名 `/cavity-arbitrate`）

请求体在 `/shots` 的 `readings` 基础上增加多腔裁定参数：

```json
{
  "batch_key": "family-shift-b001-mixed",
  "logical_batch_id": "LB-20261210-01",
  "packing_mode": "auto",
  "fragment_seq": 0,
  "fragment_total": 4,
  "cavity_order": ["C1", "C2", "C3", "C4"],
  "adjacency": [["C1", "C2"], ["C2", "C3"], ["C3", "C4"]],
  "watermark_ts_ms": 1700000000500,
  "readings": [ {"cavity_id": "C1", "shot_id": "C1-shot-0001", "...": "..."} ]
}
```

- `packing_mode` 归一化：`auto`（默认，按证据裁定）/`mixed`/`split`；`uniform` 视为 mixed 倾向，`ragged_masked` 视为 auto。
- `200 OK`：返回 `MixArbitrationReport`，关键字段：
  - `decision`：`{mode: "mixed"|"split", requested_packing_mode, policy_version, reasons[], cavity_count, mixed_fragment_count, split_batch_count, fragment_delta, thresholds}`；
  - `cross_talk`：相邻腔热流相关对分、节奏画像与发散度、池化门控告警/隔离区、池化阀设定与 `valve_bias_max_delta_lpm`、`cross_talk_risk_score`；
  - `cavities` / `cavity_reports` / `per_cavity`：每腔 `valve_settings`（同义 `water_valve_settings`/`valve_setpoints`）、`valve_steps`、`zone_summaries`、`gate_report`、`coldshut`（`status`/`action`/`coldshut_prob`/`alert_zones`/...）与 `state_digest`；
  - `equivalence[]`：逐腔 `mixed_digest` vs `split_digest`、`digest_match`、`max_flow_delta`、`status_match`、`matched`；`equivalence_passed` 与 `order_invariance_verified`；
  - `counts`、`ledger`（插入/跨批重复计数）、`receipt_id`、`report_digest`。
- 该端点只写多腔台账与回执，不推进 `cavity_checkpoints` 修订号；`POST /shots` 在完成 v1 管线后以相同结构把报告挂在 `cavity_arbitration` 键下，并平铺 `cavity_reports`、`per_cavity`、`cavity_valve_settings`、`cavity_coldshut`、`cavity_decision`、`cavity_equivalence_passed`。
- `400 Bad Request`：缺少 `readings` 或载荷非法。

### 3.8 `GET /api/v1/diecast/cavity-reconcile?logical_batch_id=<id>`

- `200 OK`：返回 `ReconciliationReport`：`reconciled`、`recovered`、`total_ledger_rows`、`accepted_rows`、`disposition_counts`、`cavity_counts`、`cross_batch_duplicates`、`fragments[]`（含 `fragment_seq/total/arrival_seq`）、`fragments_received/expected/complete`、`rebuilt_cavities`/`cavity_reports`（从台账重建的按腔阀设定与冷隔判定）、`rebuilt_digests`、`reference_receipt_batch_key`、`digest_match`、`notes[]`。
- 文件库关闭重开（断电重启）后用同一 `--db` 路径启动服务或新建 `DiecastAlignmentEngine`/`CavityMixArbiter` 即可对账恢复。

## 4. CLI 命令规范

- `python3 -m diecast_cavity_align.cli demo [--db PATH]`：执行合成压铸采样全链路并输出结构化诊断 JSON。
- `python3 -m diecast_cavity_align.cli bench [--items N] [--batches B] [--scaling-check]`：输出吞吐、P95 批时延与 `tracemalloc` 峰值内存。
- `python3 -m diecast_cavity_align.cli fault-replay [--shots N] [--seed S]`（别名 `fuzz`）：执行 6 组数值等价对拍与乐观锁/回滚/撤回故障演练。
- `python3 -m diecast_cavity_align.cli cavity-demo [--db PATH] [--cavities K] [--shots N] [--seed S]`（别名 `family-demo`/`mix-demo`/`cavity-mix-demo`/`family-mold-demo`）：家庭模多腔混排端到端演示，输出裁定报告、七项保证清单与临时文件库乱序分片重启对账结果。
- `python3 -m diecast_cavity_align.cli cavity-replay [--cavities K] [--shots N] [--seed S] [--no-perf]`（别名 `mix-replay`/`cavity-fuzz`/`family-replay`/`cavity-equivalence`/`mix-audit`）：执行混批=逐腔整批、掩码/跨批重复免疫、乱序分片重启恢复、乱序不变性与多腔性能非退化共 8 项检查，任一失败退出码为 1。
- `python3 -m diecast_cavity_align.cli cavity-bench [--items N] [--cavities K] [--batch-size B] [--seed S]`（别名 `mix-bench`/`cavity-perf`/`cavity-scale`）：输出单腔基线与 K 腔路径的耗时、P95 口径批量时延、`tracemalloc` 峰值内存及比值与 `non_regressed` 判定。
- `python3 -m diecast_cavity_align.cli serve [--host H] [--port P] [--db PATH]`：启动多线程 HTTP 服务。

## 5. Phase-2 扩展契约状态

- **混合微批打包接口（已实现）**：`POST /api/v1/diecast/shots` 与 `/cavity-mix` 支持可选 `packing_mode: "auto" | "mixed" | "split" | "uniform" | "ragged_masked"`；读数以 `cavity_id` 分槽，归约前按腔对齐，mixed 与逐腔整批结果做摘要级等价证明。
- **双版次金丝雀影子评估接口（预留）**：`GET /api/v1/diecast/checkpoint?shadow_version=<ver>` 仍为预留查询参数，当前不改变主检查点序列。
- **增量对账快照接口（部分实现）**：`GET /api/v1/diecast/cavity-reconcile?logical_batch_id=<id>` 提供按逻辑批的全量台账重建与核对；`GET /api/v1/diecast/audit?since_watermark_ms=<ts>` 增量水位过滤仍为预留。
