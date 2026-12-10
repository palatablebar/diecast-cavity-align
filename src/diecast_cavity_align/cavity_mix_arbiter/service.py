"""Cavity-aware mixed-batch arbitration: per-cavity valves/cold-shut, ruling, proof.

The central invariant is *packing invariance*: a family-mold workload is always
reduced through independent per-cavity quantized kernels. Whether the readings
arrive interleaved in one mixed batch (同批混排), are delivered one cavity per
whole batch (逐腔拆开), are cut into out-of-order fragments, or are replayed
after a restart, every cavity's valve settings and cold-shut ruling are computed
from exactly the same deduplicated, masked sample set and therefore agree at the
SHA-256 digest level.

The arbiter additionally measures adjacent-cavity heat cross-talk and spray-rhythm
divergence as evidence, rules ``mixed`` vs ``split`` with a deterministic policy,
and persists a receipt (凭据) plus the durable ledger used for reconciliation.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from diecast_cavity_align.coldshut_drift_gate import ColdShutDriftGate, DriftGateConfig
from diecast_cavity_align.cooling_grad_sched import CoolingGradientScheduler, CoolingLoopRule
from diecast_cavity_align.die_zone_reducer import DieZoneReducer, ZoneThermalSummary
from diecast_cavity_align.shot_cycle_loader import (
    CavityReading,
    LoadedShotBatch,
    ShotCycleLoader,
    WatermarkWindow,
)

from .ledger import CavitySampleLedger
from .models import (
    ArbitrationDecisionRecord,
    ArbiterConfig,
    CavityControlVerdict,
    CavityEquivalence,
    CavityColdShutVerdict,
    CrossTalkMetrics,
    MixArbitrationReport,
    MixDecisionMode,
    PackingPreference,
    POLICY_VERSION,
    ReconciliationReport,
    RhythmProfile,
)

EQUIV_TOL = 1e-9
_ORDER_CHECK_SEED = 0xC0FFEE


@dataclass
class _KernelOutcome:
    cavity_id: str
    readings: tuple[CavityReading, ...]
    summaries: dict[str, ZoneThermalSummary]
    flows: dict[str, float]
    steps: dict[str, Any]
    gate_report: Any
    verdict: CavityControlVerdict


class CavityMixArbiter:
    """Arbitrate family-mold mixed batches and reconcile durable cavity samples."""

    def __init__(
        self,
        config: ArbiterConfig | Any | str | None = None,
        *,
        rule: Any | None = None,
        ledger: CavitySampleLedger | None = None,
        db_path: str | None = None,
        loader: ShotCycleLoader | None = None,
    ) -> None:
        # Tolerate alternative construction conventions: a rule record or a
        # database path may be supplied as the first positional argument.
        if isinstance(config, str):
            db_path = db_path or config
            config = None
        if isinstance(config, ArbiterConfig):
            self._config = config
        elif config is not None:
            self._config = ArbiterConfig.from_rule(config)
        else:
            self._config = ArbiterConfig.from_rule(rule)
        self._loader = loader or ShotCycleLoader()
        self._owned_ledger = False
        if ledger is not None:
            self._ledger = ledger
        elif db_path is not None:
            self._ledger = CavitySampleLedger(db_path=db_path)
            self._owned_ledger = True
        else:
            self._ledger = None

    @property
    def config(self) -> ArbiterConfig:
        return self._config

    @property
    def ledger(self) -> CavitySampleLedger | None:
        return self._ledger

    def close(self) -> None:
        if self._owned_ledger and self._ledger is not None:
            self._ledger.close()
            self._ledger = None
            self._owned_ledger = False

    def __enter__(self) -> "CavityMixArbiter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ----------------------------------------------------------------- kernels

    def _cooling_rule(self) -> CoolingLoopRule:
        c = self._config
        return CoolingLoopRule(
            rule_version=c.rule_version,
            target_flux_kw_m2=c.target_flux_kw_m2,
            target_temp_c=c.target_temp_c,
            base_lr=c.base_lr,
            decay_rate=c.decay_rate,
            max_grad_norm=c.max_grad_norm,
            min_flow_lpm=c.min_flow_lpm,
            max_flow_lpm=c.max_flow_lpm,
            flux_gain=c.flux_gain,
            temp_gain=c.temp_gain,
        )

    def _gate_config(self) -> DriftGateConfig:
        c = self._config
        return DriftGateConfig(
            rule_version=c.rule_version,
            target_flux_kw_m2=c.target_flux_kw_m2,
            target_temp_c=c.target_temp_c,
            drift_sigma_limit=c.drift_sigma_limit,
        )

    def _tag(self, readings: Iterable[CavityReading]) -> list[CavityReading]:
        target = self._config.rule_version
        items = list(readings)
        if all(r.rule_version == target for r in items):
            return items
        return [replace(r, rule_version=target) for r in items]

    def _build_verdict(
        self,
        cavity_id: str,
        readings: Sequence[CavityReading],
        summaries: Mapping[str, ZoneThermalSummary],
        flows: Mapping[str, float],
        steps: Mapping[str, Any],
        gate_report: Any,
    ) -> CavityControlVerdict:
        zone_ids = tuple(sorted(summaries))
        total_n = sum(int(s.count) for s in summaries.values())
        weight = total_n or 1
        mean_flux = sum(float(s.mean_flux) * int(s.count) for s in summaries.values()) / weight
        mean_temp = sum(float(s.mean_temp_c) * int(s.count) for s in summaries.values()) / weight
        coldshut = self._aggregate_coldshut(cavity_id, gate_report)
        valve_settings = {z: float(flows.get(z, self._config.default_flow_lpm)) for z in zone_ids}
        valve_steps = {z: st.to_dict() if hasattr(st, "to_dict") else dict(st) for z, st in steps.items()}
        return CavityControlVerdict(
            cavity_id=cavity_id,
            rule_version=self._config.rule_version,
            sample_count=total_n,
            shot_count=len({r.shot_id for r in readings}),
            zone_ids=zone_ids,
            valve_settings=valve_settings,
            valve_steps=valve_steps,
            zone_summaries={z: s.to_dict() for z, s in summaries.items()},
            gate_report=gate_report.to_dict(),
            coldshut=coldshut,
            state_digest=self._digest_of(summaries, self._config.rule_version),
            mean_flux_kw_m2=mean_flux,
            mean_temp_c=mean_temp,
        )

    @staticmethod
    def _digest_of(summaries: Mapping[str, ZoneThermalSummary], rule_version: str) -> str:
        """Global per-cavity state digest built from the per-zone summary digests."""
        payload = {
            "rule_version": rule_version,
            "zones": {z: s.digest for z, s in summaries.items()},
        }
        return hashlib.sha256(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _aggregate_coldshut(self, cavity_id: str, report: Any) -> CavityColdShutVerdict:
        alert = tuple(report.alert_zones)
        watch = tuple(report.watch_zones)
        isolated = tuple(report.isolated_zones)
        action = report.overall_action.value if hasattr(report.overall_action, "value") else str(report.overall_action)
        if alert:
            status = "coldshut_alert"
        elif isolated:
            status = "isolated_outlier"
        elif watch:
            status = "watch"
        elif report.active_zone_count > 0:
            status = "nominal"
        else:
            status = "empty"
        max_zone_prob = max(
            (float(v.coldshut_prob) for v in report.verdicts.values() if int(v.sample_count) > 0),
            default=0.0,
        )
        return CavityColdShutVerdict(
            cavity_id=cavity_id,
            rule_version=self._config.rule_version,
            status=status,
            action=action,
            coldshut_prob=float(report.max_risk_prob),
            max_zone_prob=float(max_zone_prob),
            weighted_mean_risk=float(report.weighted_mean_risk),
            alert_zones=alert,
            watch_zones=watch,
            isolated_zones=isolated,
            verdict_count=len(report.verdicts),
        )

    def run_cavity_kernel(self, cavity_id: str, readings: Sequence[CavityReading]) -> _KernelOutcome:
        """Run the canonical standalone whole-batch kernel for one cavity."""
        tagged = self._tag(readings)
        reducer = DieZoneReducer(self._config.rule_version, self._config.target_flux_kw_m2)
        summaries = reducer.ingest_readings(tagged)
        scheduler = CoolingGradientScheduler(rule=self._cooling_rule())
        steps = scheduler.step_once(summaries)
        flows = scheduler.snapshot_state().zone_flows
        gate = ColdShutDriftGate(self._gate_config())
        gate_report = gate.evaluate_zones(summaries)
        verdict = self._build_verdict(cavity_id, tagged, summaries, flows, steps, gate_report)
        return _KernelOutcome(cavity_id, tuple(tagged), summaries, flows, steps, gate_report, verdict)

    def run_mixed_stream(self, accepted: Sequence[CavityReading]) -> dict[str, _KernelOutcome]:
        """Run the actual mixed-batch runtime: one interleaved pass, per-cavity kernels.

        The scan routes each reading to its cavity's persistent quantized
        accumulator (single-point adds, no per-point summarization); after the
        pass each cavity is finalized once through its own scheduler and gate.
        """
        tagged = self._tag(accepted)
        reducers: dict[str, DieZoneReducer] = {}
        groups: dict[str, list[CavityReading]] = {}
        for reading in tagged:
            cid = str(reading.cavity_id)
            groups.setdefault(cid, []).append(reading)
            reducer = reducers.get(cid)
            if reducer is None:
                reducer = DieZoneReducer(self._config.rule_version, self._config.target_flux_kw_m2)
                reducers[cid] = reducer
            reducer.add_reading(reading)
        outcomes: dict[str, _KernelOutcome] = {}
        for cid in sorted(reducers):
            summaries = reducers[cid].summarize_all()
            scheduler = CoolingGradientScheduler(rule=self._cooling_rule())
            steps = scheduler.step_once(summaries)
            flows = scheduler.snapshot_state().zone_flows
            gate_report = ColdShutDriftGate(self._gate_config()).evaluate_zones(summaries)
            verdict = self._build_verdict(cid, groups[cid], summaries, flows, steps, gate_report)
            outcomes[cid] = _KernelOutcome(cid, tuple(groups[cid]), summaries, flows, steps, gate_report, verdict)
        return outcomes

    # ------------------------------------------------------------- evidence

    @staticmethod
    def natural_order_key(cavity_id: str) -> tuple[int, str]:
        digits = "".join(ch for ch in str(cavity_id) if ch.isdigit())
        return (int(digits) if digits else 1 << 30, str(cavity_id))

    def _ordered_cavities(self, accepted: Sequence[CavityReading], cavity_order: Sequence[str] | None) -> list[str]:
        present = sorted({str(r.cavity_id) for r in accepted}, key=self.natural_order_key)
        if not cavity_order:
            return present
        requested = [str(c) for c in cavity_order]
        ordered = [c for c in requested if c in present]
        ordered.extend(c for c in present if c not in ordered)
        return ordered

    @staticmethod
    def _normalize_adjacency(
        adjacency: Any,
        cavity_order: Sequence[str],
    ) -> tuple[tuple[str, str], ...]:
        pairs: set[tuple[str, str]] = set()
        if adjacency is None:
            chain = list(cavity_order)
            for i in range(len(chain) - 1):
                pairs.add(tuple(sorted((chain[i], chain[i + 1]))))  # type: ignore[arg-type]
            return tuple(sorted(pairs))
        if isinstance(adjacency, Mapping):
            for node, neighbors in adjacency.items():
                for nb in neighbors or ():
                    pairs.add(tuple(sorted((str(node), str(nb)))))  # type: ignore[arg-type]
        elif isinstance(adjacency, Sequence) and adjacency and isinstance(adjacency[0], (tuple, list)):
            for pair in adjacency:
                if len(pair) >= 2:
                    pairs.add(tuple(sorted((str(pair[0]), str(pair[1])))))  # type: ignore[arg-type]
        elif isinstance(adjacency, Sequence):
            chain = [str(c) for c in adjacency]
            for i in range(len(chain) - 1):
                pairs.add(tuple(sorted((chain[i], chain[i + 1]))))  # type: ignore[arg-type]
        return tuple(sorted(pairs))

    def _rhythm_profiles(
        self, accepted: Sequence[CavityReading], cavity_order: Sequence[str]
    ) -> dict[str, RhythmProfile]:
        shot_times: dict[str, dict[str, int]] = {cid: {} for cid in cavity_order}
        for reading in accepted:  # accepted is canonically time-sorted
            cid = str(reading.cavity_id)
            if cid in shot_times:
                shot_times[cid].setdefault(reading.shot_id, int(reading.event_ts_ms))
        profiles: dict[str, RhythmProfile] = {}
        for cid in cavity_order:
            times = sorted(shot_times[cid].values())
            intervals = [b - a for a, b in zip(times, times[1:]) if b >= a]
            if intervals:
                cadence = float(statistics.median(intervals))
                mean_iv = sum(intervals) / len(intervals)
                var_iv = sum((x - mean_iv) ** 2 for x in intervals) / len(intervals)
                cv = math.sqrt(var_iv) / mean_iv if mean_iv > 0 else 0.0
            else:
                cadence, cv = 0.0, 0.0
            profiles[cid] = RhythmProfile(
                cavity_id=cid,
                shot_count=len(times),
                cadence_ms=cadence,
                interval_cv=cv,
                first_ts_ms=times[0] if times else 0,
                last_ts_ms=times[-1] if times else 0,
            )
        return profiles

    @staticmethod
    def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
        n = len(xs)
        if n < 4 or len(ys) != n:
            return 0.0
        mx = sum(xs) / n
        my = sum(ys) / n
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        if sxx <= 0.0 or syy <= 0.0:
            return 0.0
        return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))

    def _thermal_series(self, accepted: Sequence[CavityReading]) -> dict[str, list[tuple[int, float, float]]]:
        by_cavity_shot: dict[str, dict[str, list[CavityReading]]] = {}
        for reading in accepted:
            by_cavity_shot.setdefault(str(reading.cavity_id), {}).setdefault(reading.shot_id, []).append(reading)
        series: dict[str, list[tuple[int, float, float]]] = {}
        for cid, shots in by_cavity_shot.items():
            points: list[tuple[int, float, float]] = []
            for shot_id, rows in shots.items():
                ts = min(int(r.event_ts_ms) for r in rows)
                flux = sum(r.flux_kw_m2 for r in rows) / len(rows)
                temp = sum(r.mold_temp_c for r in rows) / len(rows)
                points.append((ts, flux, temp))
            points.sort(key=lambda p: p[0])
            series[cid] = points
        return series

    def _compute_cross_talk(
        self,
        accepted: Sequence[CavityReading],
        cavity_order: Sequence[str],
        adjacency_spec: Any,
        split_outcomes: Mapping[str, _KernelOutcome],
    ) -> CrossTalkMetrics:
        adjacency = self._normalize_adjacency(adjacency_spec, cavity_order)
        profiles = self._rhythm_profiles(accepted, cavity_order)
        cadences = [p.cadence_ms for p in profiles.values() if p.cadence_ms > 0]
        if cadences:
            med_cadence = statistics.median(cadences)
            rhythm_divergence = min(2.0, max(abs(c - med_cadence) for c in cadences) / max(med_cadence, 1e-9))
        else:
            rhythm_divergence = 0.0

        series = self._thermal_series(accepted)
        pair_scores: dict[str, float] = {}
        for a, b in adjacency:
            pa = series.get(a, [])
            pb = series.get(b, [])
            length = min(len(pa), len(pb))
            if length < 4:
                pair_scores[f"{a}~{b}"] = 0.0
                continue
            xa = [p[1] for p in pa[:length]]
            xb = [p[1] for p in pb[:length]]
            ta = [p[2] for p in pa[:length]]
            tb = [p[2] for p in pb[:length]]
            corr_flux = max(0.0, self._pearson(xa, xb))
            corr_temp = max(0.0, self._pearson(ta, tb))
            pair_scores[f"{a}~{b}"] = round(0.5 * corr_flux + 0.5 * corr_temp, 6)

        score_values = list(pair_scores.values())
        max_pair = max(score_values) if score_values else 0.0
        mean_pair = sum(score_values) / len(score_values) if score_values else 0.0

        # Naive pooled gate across ALL cavities' zones — the legacy single-pool
        # statistic that couples neighbors and produces 串腔 mis-rulings.
        pooled_summaries: dict[str, ZoneThermalSummary] = {}
        for outcome in split_outcomes.values():
            for zone_id, summary in outcome.summaries.items():
                pooled_summaries.setdefault(zone_id, summary)
        pooled_gate = ColdShutDriftGate(self._gate_config())
        pooled_report = pooled_gate.evaluate_zones(pooled_summaries)

        # Naive pooled valve control: one shared scheduler/L2 norm/step across
        # every cavity's loops — the path that lets neighbor heat bias valves.
        pooled_scheduler = CoolingGradientScheduler(rule=self._cooling_rule())
        pooled_scheduler.step_once(pooled_summaries)
        pooled_valve_settings = dict(pooled_scheduler.snapshot_state().zone_flows)

        per_cavity_alert = {
            cid: tuple(o.gate_report.alert_zones) for cid, o in sorted(split_outcomes.items())
        }
        per_cavity_status = {
            z: o.verdict.coldshut.status
            for o in split_outcomes.values()
            for z in o.verdict.zone_ids
        }
        per_cavity_valves = {
            z: flow for o in split_outcomes.values() for z, flow in o.verdict.valve_settings.items()
        }

        misclassified: list[str] = []
        status_divergent: list[str] = []
        for zone_id, pv in pooled_report.verdicts.items():
            own_status = per_cavity_status.get(zone_id)
            if own_status is None or int(pv.sample_count) <= 0:
                continue
            pooled_status = pv.status.value if hasattr(pv.status, "value") else str(pv.status)
            if pooled_status != own_status:
                status_divergent.append(zone_id)
            if pv.status == "isolated_outlier" and own_status in ("coldshut_alert", "watch", "nominal"):
                misclassified.append(zone_id)
            elif pv.status == "coldshut_alert" and own_status != "coldshut_alert":
                misclassified.append(zone_id)
        pooled_contamination = bool(misclassified)

        valve_bias = max(
            (
                abs(float(pooled_valve_settings.get(z, 0.0)) - float(per_cavity_valves.get(z, 0.0)))
                for z in per_cavity_valves
            ),
            default=0.0,
        )

        # A single strongly coupled adjacent pair is enough evidence of 邻腔互串;
        # blend the worst pair with the pair mean and strict pooled-gate distortion.
        risk_score = min(
            1.0,
            0.55 * max_pair
            + 0.25 * mean_pair
            + 0.20 * (1.0 if pooled_contamination else 0.0),
        )
        return CrossTalkMetrics(
            pair_scores=pair_scores,
            adjacency_pairs=adjacency,
            max_pair_score=max_pair,
            mean_pair_score=mean_pair,
            rhythm_profiles=profiles,
            rhythm_divergence=rhythm_divergence,
            pooled_alert_zones=tuple(pooled_report.alert_zones),
            pooled_watch_zones=tuple(pooled_report.watch_zones),
            pooled_isolated_zones=tuple(pooled_report.isolated_zones),
            per_cavity_alert_zones=per_cavity_alert,
            pooled_contamination=pooled_contamination,
            status_divergent_zones=tuple(sorted(status_divergent)),
            pooled_valve_settings={z: float(v) for z, v in sorted(pooled_valve_settings.items())},
            valve_bias_max_delta=float(valve_bias),
            risk_score=round(risk_score, 6),
        )

    def _decide(
        self,
        preference: PackingPreference,
        cross: CrossTalkMetrics,
        cavity_count: int,
        fragment_total: int,
    ) -> ArbitrationDecisionRecord:
        c = self._config
        reasons: list[str] = []
        if preference == PackingPreference.MIXED:
            mode = MixDecisionMode.MIXED.value
            reasons.append("packing_preference=mixed_requested_by_caller")
        elif preference == PackingPreference.SPLIT:
            mode = MixDecisionMode.SPLIT.value
            reasons.append("packing_preference=split_requested_by_caller")
        elif cavity_count <= 1:
            mode = MixDecisionMode.MIXED.value
            reasons.append("single_cavity_workload_no_cross_cavity_tradeoff")
        else:
            if cross.risk_score >= c.cross_talk_split_threshold:
                mode = MixDecisionMode.SPLIT.value
                reasons.append(
                    f"cross_talk_risk={cross.risk_score:.3f}>="
                    f"threshold_{c.cross_talk_split_threshold:.2f};_neighbor_heat_coupling_evidence"
                )
            elif cross.pooled_contamination and cross.mean_pair_score >= c.cross_talk_contamination_floor:
                mode = MixDecisionMode.SPLIT.value
                reasons.append(
                    "pooled_cross_cavity_gate_misclassification="
                    f"{len(cross.pooled_alert_zones) + len(cross.pooled_isolated_zones)}_zones;"
                    f"pair_score={cross.mean_pair_score:.3f}"
                )
            elif (
                cross.rhythm_divergence >= c.rhythm_divergence_split_threshold
                and cross.mean_pair_score >= c.cross_talk_contamination_floor
            ):
                mode = MixDecisionMode.SPLIT.value
                reasons.append(
                    f"spray_rhythm_divergence={cross.rhythm_divergence:.3f}>="
                    f"threshold_{c.rhythm_divergence_split_threshold:.2f}_with_coupling"
                )
            else:
                mode = MixDecisionMode.MIXED.value
                reasons.append(
                    f"cross_talk_risk={cross.risk_score:.3f}_below_split_threshold;"
                    "cavity_routed_kernels_keep_per_cavity_conclusions_equivalent"
                )

        return ArbitrationDecisionRecord(
            mode=mode,
            requested_packing_mode=preference.value,
            policy_version=POLICY_VERSION,
            reasons=tuple(reasons),
            cavity_count=cavity_count,
            mixed_batch_count=1,
            mixed_fragment_count=max(1, int(fragment_total)),
            split_batch_count=cavity_count,
            fragment_delta=max(0, cavity_count - 1),
            thresholds={
                "cross_talk_split_threshold": c.cross_talk_split_threshold,
                "cross_talk_contamination_floor": c.cross_talk_contamination_floor,
                "rhythm_divergence_split_threshold": c.rhythm_divergence_split_threshold,
                "equivalence_tol": c.equivalence_tol,
            },
        )

    # ------------------------------------------------------------- equivalence

    @staticmethod
    def _compare_outcomes(
        cavity_id: str, mixed: _KernelOutcome, split: _KernelOutcome, tol: float
    ) -> CavityEquivalence:
        zones = sorted(set(mixed.verdict.zone_ids) | set(split.verdict.zone_ids))
        max_mean = max_temp = max_flow = max_prob = 0.0
        for zone_id in zones:
            ms = mixed.summaries.get(zone_id)
            ss = split.summaries.get(zone_id)
            if ms is None or ss is None:
                max_mean = float("inf")
                continue
            max_mean = max(max_mean, abs(ms.mean_flux - ss.mean_flux))
            max_temp = max(max_temp, abs(ms.mean_temp_c - ss.mean_temp_c))
            max_flow = max(max_flow, abs(mixed.flows.get(zone_id, 0.0) - split.flows.get(zone_id, 0.0)))
            mp = mixed.gate_report.verdicts.get(zone_id)
            sp = split.gate_report.verdicts.get(zone_id)
            if mp is not None and sp is not None:
                max_prob = max(max_prob, abs(mp.coldshut_prob - sp.coldshut_prob))
        digest_match = mixed.verdict.state_digest == split.verdict.state_digest
        status_match = mixed.verdict.coldshut.status == split.verdict.coldshut.status
        matched = (
            digest_match
            and status_match
            and max_mean <= tol
            and max_temp <= tol
            and max_flow <= tol
            and max_prob <= tol
        )
        return CavityEquivalence(
            cavity_id=cavity_id,
            mixed_digest=mixed.verdict.state_digest,
            split_digest=split.verdict.state_digest,
            digest_match=digest_match,
            max_mean_delta=max_mean,
            max_temp_delta=max_temp,
            max_flow_delta=max_flow,
            max_prob_delta=max_prob,
            status_match=status_match,
            matched=matched,
        )

    @staticmethod
    def _report_digest(
        *,
        batch_key: str,
        logical_batch_id: str,
        rule_version: str,
        watermark_ts_ms: int,
        packing_mode: str,
        decision: ArbitrationDecisionRecord,
        verdicts: Mapping[str, CavityControlVerdict],
        equivalence: Sequence[CavityEquivalence],
        counts: Mapping[str, int],
        order_ok: bool,
    ) -> str:
        payload = {
            "batch_key": batch_key,
            "logical_batch_id": logical_batch_id,
            "rule_version": rule_version,
            "watermark_ts_ms": watermark_ts_ms,
            "packing_mode": packing_mode,
            "decision_mode": decision.mode,
            "reasons": list(decision.reasons),
            "order_invariance": order_ok,
            "counts": dict(sorted(counts.items())),
            "cavities": {
                cid: {
                    "state_digest": v.state_digest,
                    "coldshut_status": v.coldshut.status,
                    "action": v.coldshut.action,
                    "coldshut_prob": f"{v.coldshut.coldshut_prob:.12g}",
                    "valve_settings": {z: f"{f:.12g}" for z, f in sorted(v.valve_settings.items())},
                }
                for cid, v in sorted(verdicts.items())
            },
            "equivalence": [
                {
                    "cavity_id": e.cavity_id,
                    "digest_match": e.digest_match,
                    "matched": e.matched,
                    "max_flow_delta": e.max_flow_delta,
                    "max_prob_delta": e.max_prob_delta,
                }
                for e in equivalence
            ],
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # ------------------------------------------------------------- streaming

    def evaluate_readings(
        self,
        readings: Iterable[CavityReading | Mapping[str, Any]],
        *,
        batch_key: str = "cavity-stream",
        watermark_ts_ms: int | None = None,
    ) -> dict[str, CavityControlVerdict]:
        """Single-pass cavity-routed evaluation for streaming/perf paths.

        This is the steady-state multi-cavity kernel: one canonical load plus one
        interleaved dispatch into independent per-cavity reducers/schedulers/
        gates. It performs no dual packing proof and no SQLite writes, so its
        per-sample cost is the direct multi-cavity analog of the single-cavity
        baseline pipeline.
        """
        raw_list = list(readings)
        if watermark_ts_ms is None:
            ts_values = [
                r.event_ts_ms if isinstance(r, CavityReading) else int(r["event_ts_ms"])
                for r in raw_list
            ]
            watermark_ts_ms = max(ts_values) if ts_values else 0
        window = WatermarkWindow(int(watermark_ts_ms), active_rule_version=self._config.rule_version)
        loaded = self._loader.load_batch(raw_list, window=window, batch_key=batch_key)
        outcomes = self.run_mixed_stream(loaded.accepted)
        return {cid: outcome.verdict for cid, outcome in outcomes.items()}

    # ------------------------------------------------------------------ public

    def arbitrate(
        self,
        readings: Iterable[CavityReading | Mapping[str, Any]],
        *,
        batch_key: str = "cavity-batch",
        logical_batch_id: str = "",
        watermark_ts_ms: int | None = None,
        packing_mode: str | PackingPreference = PackingPreference.AUTO,
        fragment_seq: int = 0,
        fragment_total: int = 1,
        cavity_order: Sequence[str] | None = None,
        adjacency: Any = None,
        persist: bool = True,
        verify_equivalence: bool = True,
    ) -> MixArbitrationReport:
        """Load raw readings through the canonical loader and arbitrate the batch."""
        raw_list = list(readings)
        if watermark_ts_ms is None:
            ts_values = [
                r.event_ts_ms if isinstance(r, CavityReading) else int(r["event_ts_ms"])
                for r in raw_list
            ]
            watermark_ts_ms = max(ts_values) if ts_values else 0
        window = WatermarkWindow(
            int(watermark_ts_ms), active_rule_version=self._config.rule_version
        )
        loaded = self._loader.load_batch(raw_list, window=window, batch_key=batch_key)
        return self.arbitrate_loaded(
            loaded,
            batch_key=batch_key,
            logical_batch_id=logical_batch_id,
            packing_mode=packing_mode,
            fragment_seq=fragment_seq,
            fragment_total=fragment_total,
            cavity_order=cavity_order,
            adjacency=adjacency,
            persist=persist,
            verify_equivalence=verify_equivalence,
        )

    def arbitrate_loaded(
        self,
        loaded: LoadedShotBatch,
        *,
        batch_key: str | None = None,
        logical_batch_id: str = "",
        packing_mode: str | PackingPreference = PackingPreference.AUTO,
        fragment_seq: int = 0,
        fragment_total: int = 1,
        cavity_order: Sequence[str] | None = None,
        adjacency: Any = None,
        persist: bool = True,
        verify_equivalence: bool = True,
    ) -> MixArbitrationReport:
        """Arbitrate an already loaded/masked/watermarked ``LoadedShotBatch``."""
        batch_key = batch_key or loaded.batch_key
        preference = (
            packing_mode
            if isinstance(packing_mode, PackingPreference)
            else PackingPreference.normalize(packing_mode)
        )
        accepted = tuple(loaded.accepted)
        order = self._ordered_cavities(accepted, cavity_order)

        # Reference truth: every cavity as its own standalone whole batch.
        groups: dict[str, list[CavityReading]] = {cid: [] for cid in order}
        for reading in accepted:
            cid = str(reading.cavity_id)
            groups.setdefault(cid, []).append(reading)
        split_outcomes = {
            cid: self.run_cavity_kernel(cid, tuple(groups.get(cid, ()))) for cid in order
        }

        cross = self._compute_cross_talk(accepted, order, adjacency, split_outcomes)
        decision = self._decide(preference, cross, len(order), fragment_total)

        # Mixed-batch runtime proof: interleaved single-pass dispatch.
        mixed_outcomes = self.run_mixed_stream(accepted)
        equivalence: list[CavityEquivalence] = []
        order_ok = True
        if verify_equivalence:
            for cid in order:
                equivalence.append(
                    self._compare_outcomes(
                        cid, mixed_outcomes[cid], split_outcomes[cid], self._config.equivalence_tol
                    )
                )
            # Deterministic arrival-order shuffle must not move any digest.
            shuffled = list(accepted)
            random.Random(_ORDER_CHECK_SEED ^ (len(accepted) * 104729 + len(order))).shuffle(shuffled)
            shuffled_outcomes = self.run_mixed_stream(tuple(shuffled))
            for cid in order:
                if (
                    shuffled_outcomes[cid].verdict.state_digest
                    != split_outcomes[cid].verdict.state_digest
                ):
                    order_ok = False
        else:
            for cid in order:
                equivalence.append(
                    self._compare_outcomes(
                        cid, mixed_outcomes[cid], split_outcomes[cid], self._config.equivalence_tol
                    )
                )

        equivalence_passed = bool(order_ok and all(e.matched for e in equivalence))
        verdicts = {cid: split_outcomes[cid].verdict for cid in order}
        counts = {
            "received": loaded.total_received,
            "accepted": loaded.effective_count,
            "masked": len(loaded.masked_out),
            "future_fenced": len(loaded.future_fenced),
            "stale_expired": len(loaded.stale_expired),
            "duplicate_dropped": loaded.duplicate_dropped,
            "cavity_count": len(order),
        }
        digest = self._report_digest(
            batch_key=batch_key,
            logical_batch_id=logical_batch_id,
            rule_version=self._config.rule_version,
            watermark_ts_ms=loaded.watermark_ts_ms,
            packing_mode=preference.value,
            decision=decision,
            verdicts=verdicts,
            equivalence=tuple(equivalence),
            counts=counts,
            order_ok=order_ok,
        )
        report = MixArbitrationReport(
            batch_key=batch_key,
            logical_batch_id=logical_batch_id,
            rule_version=self._config.rule_version,
            watermark_ts_ms=loaded.watermark_ts_ms,
            packing_mode=preference.value,
            decision=decision,
            cross_talk=cross,
            cavities=verdicts,
            equivalence=tuple(equivalence),
            equivalence_passed=equivalence_passed,
            order_invariance_verified=order_ok,
            counts=counts,
            report_digest=digest,
            created_at_ms=int(time.time() * 1000),
        )

        ledger_info: dict[str, Any] = {}
        receipt_id: int | None = None
        if persist and self._ledger is not None:
            ledger_info = self._ledger.persist_arbitration(
                loaded=loaded,
                report=report,
                fragment_seq=fragment_seq,
                fragment_total=fragment_total,
            )
            receipt_id = ledger_info.pop("receipt_id", None)
            report = replace(report, receipt_id=receipt_id, ledger=ledger_info)
        return report

    # ----------------------------------------------------------- reconciliation

    def reconcile(
        self,
        logical_batch_id: str = "",
        *,
        persist_receipt: bool = True,
    ) -> ReconciliationReport:
        """Rebuild per-cavity conclusions from durable samples and verify the ledger."""
        if self._ledger is None:
            raise RuntimeError("CavityMixArbiter.reconcile requires a CavitySampleLedger")
        lid = str(logical_batch_id or "")
        readings = self._ledger.load_readings(disposition="accepted", logical_batch_id=lid or None)
        order = self._ordered_cavities(readings, None)
        groups: dict[str, list[CavityReading]] = {cid: [] for cid in order}
        for reading in readings:
            groups.setdefault(str(reading.cavity_id), []).append(reading)
        rebuilt = {cid: self.run_cavity_kernel(cid, tuple(groups.get(cid, ()))).verdict for cid in order}
        rebuilt_digests = {cid: v.state_digest for cid, v in rebuilt.items()}

        fragments = self._ledger.list_fragments(lid or None)
        received = len(fragments)
        seq_seen = {int(f.get("fragment_seq", 0)) for f in fragments}
        totals = [int(f.get("fragment_total", 1)) for f in fragments]
        expected_total = max(totals) if totals else None
        fragments_complete = expected_total is None or (
            received >= expected_total and set(range(max(0, expected_total))) <= seq_seen
        )

        disposition_counts = self._ledger.disposition_counts(lid or None)
        cavity_counts = self._ledger.cavity_counts(lid or None)
        cross_dups = sum(int(f.get("cross_batch_duplicates", 0)) for f in fragments)

        # Reference credential = an arbitration receipt covering the FULL rebuilt
        # accepted set (typically the complete logical whole-batch ruling). Partial
        # fragment receipts are evidence of transport but not the reconciliation
        # target; the ledger rebuild itself is the recovered truth.
        reference_key: str | None = None
        ref_digests: dict[str, str] = {}
        for receipt in self._ledger.list_receipts(lid or None, kind="arbitration"):
            data = self._ledger.receipt_report(receipt)
            if not data:
                continue
            accepted_n = int((data.get("counts") or {}).get("accepted", 0))
            if accepted_n == len(readings) and not ref_digests:
                reference_key = str(receipt["batch_key"])
                ref_digests = {
                    cid: str(cv.get("state_digest", ""))
                    for cid, cv in (data.get("cavities") or {}).items()
                }
        if ref_digests:
            digest_match = all(ref_digests.get(cid) == digest for cid, digest in rebuilt_digests.items())
            digest_match = digest_match and set(ref_digests.keys()) == set(rebuilt_digests.keys())
        else:
            digest_match = True

        notes: list[str] = []
        if not fragments_complete:
            missing = sorted(set(range(expected_total or 0)) - seq_seen)
            notes.append(f"missing_fragment_sequences={missing}")
        if cross_dups:
            notes.append(f"cross_batch_duplicate_identities_collapsed={cross_dups}")
        if not digest_match:
            notes.append("rebuilt_digest_differs_from_reference_receipt")

        report = ReconciliationReport(
            db_path=self._ledger.db_path,
            logical_batch_id=lid,
            reconciled=True,
            recovered=True,
            total_ledger_rows=sum(disposition_counts.values()),
            accepted_rows=int(disposition_counts.get("accepted", len(readings))),
            disposition_counts=disposition_counts,
            cavity_counts=cavity_counts,
            cross_batch_duplicates=cross_dups,
            fragments=[
                {
                    "batch_key": f["batch_key"],
                    "fragment_seq": int(f["fragment_seq"]),
                    "fragment_total": int(f["fragment_total"]),
                    "arrival_seq": int(f["arrival_seq"]),
                    "accepted_count": int(f["accepted_count"]),
                    "cross_batch_duplicates": int(f["cross_batch_duplicates"]),
                    "report_digest": f["report_digest"],
                    "decision_mode": f["decision_mode"],
                }
                for f in fragments
            ],
            fragments_received=received,
            fragments_expected=expected_total,
            fragments_complete=bool(fragments_complete),
            rebuilt_cavities=rebuilt,
            rebuilt_digests=rebuilt_digests,
            reference_receipt_batch_key=reference_key,
            digest_match=bool(digest_match),
            notes=tuple(notes),
        )
        if persist_receipt:
            self._ledger.persist_reconciliation(report)
        return report

    @classmethod
    def recover_file(cls, db_path: str, logical_batch_id: str = "") -> ReconciliationReport:
        """Open a file-backed ledger after power restart and reconcile received samples."""
        arbiter = cls(db_path=db_path)
        try:
            return arbiter.reconcile(logical_batch_id)
        finally:
            arbiter.close()


def arbitrate_mixed_batch(
    readings: Iterable[CavityReading | Mapping[str, Any]],
    *,
    db_path: str | None = None,
    **kwargs: Any,
) -> MixArbitrationReport:
    """One-shot convenience: arbitrate a mixed family-mold batch with a fresh arbiter."""
    arbiter = CavityMixArbiter(db_path=db_path)
    try:
        return arbiter.arbitrate(readings, **kwargs)
    finally:
        arbiter.close()
