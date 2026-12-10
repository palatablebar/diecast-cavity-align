"""Contracts for family-mold multi-cavity mixed-batch arbitration.

A family mold (家庭模) injects several product cavities in one production run,
but each cavity has its own spray rhythm, cooling loops, and thermal envelope.
This module defines the per-cavity control verdicts (water-valve settings and
cold-shut rulings), the packing arbitration decision with its evidence receipt,
the mixed-vs-split equivalence proof, and the durable reconciliation report.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


POLICY_VERSION = "cavity-mix-arbiter/v1"


class PackingPreference(str, Enum):
    """Client-supplied packing preference; the arbiter always makes the final ruling."""

    AUTO = "auto"
    MIXED = "mixed"
    SPLIT = "split"
    # Compatibility aliases reserved by the Phase-2 SPEC draft.
    UNIFORM = "uniform"
    RAGGED_MASKED = "ragged_masked"

    @classmethod
    def normalize(cls, raw: str | None) -> "PackingPreference":
        if raw is None:
            return cls.AUTO
        text = str(raw).strip().lower().replace("-", "_")
        mapping = {
            "": cls.AUTO,
            "auto": cls.AUTO,
            "mixed": cls.MIXED,
            "mix": cls.MIXED,
            "mixed_batch": cls.MIXED,
            "same_batch": cls.MIXED,
            "uniform": cls.MIXED,
            "split": cls.SPLIT,
            "split_per_cavity": cls.SPLIT,
            "per_cavity": cls.SPLIT,
            "separate": cls.SPLIT,
            "ragged_masked": cls.AUTO,
            "ragged": cls.AUTO,
        }
        return mapping.get(text, cls.AUTO)


class MixDecisionMode(str, Enum):
    """The system's final packing ruling."""

    MIXED = "mixed"  # 同批混排：一次提交窗口内混装各腔采样，顺应节拍、碎片最少
    SPLIT = "split"  # 逐腔拆开：每腔独立整批，隔离最干净但批次碎片增多


class CavityColdShutStatus(str, Enum):
    """Per-cavity cold-shut ruling, aligned with the zone gate status vocabulary."""

    NOMINAL = "nominal"
    WATCH = "watch"
    COLDSHUT_ALERT = "coldshut_alert"
    ISOLATED_OUTLIER = "isolated_outlier"
    EMPTY = "empty"


class LedgerDisposition(str, Enum):
    ACCEPTED = "accepted"
    MASKED = "masked"
    FUTURE_FENCED = "future_fenced"
    STALE_EXPIRED = "stale_expired"


@dataclass(frozen=True)
class ArbiterConfig:
    """Rule parameters and arbitration policy thresholds."""

    rule_version: str = "v1"
    target_flux_kw_m2: float = 185.0
    target_temp_c: float = 235.0
    max_grad_norm: float = 1.5
    drift_sigma_limit: float = 3.5
    max_z_clip: float = 6.0
    default_flow_lpm: float = 18.0
    base_lr: float = 0.25
    decay_rate: float = 0.96
    min_flow_lpm: float = 4.0
    max_flow_lpm: float = 48.0
    flux_gain: float = 0.04
    temp_gain: float = 0.03
    # Policy thresholds (deterministic, overridable per call).
    cross_talk_split_threshold: float = 0.55
    cross_talk_contamination_floor: float = 0.25
    rhythm_divergence_split_threshold: float = 0.45
    equivalence_tol: float = 1e-9

    @classmethod
    def from_rule(cls, rule: Any | None = None, **overrides: Any) -> "ArbiterConfig":
        """Build config from a DieRuleRecord-like object, allowing explicit overrides."""
        params: dict[str, Any] = {}
        if rule is not None:
            for key in (
                "version",
                "target_flux_kw_m2",
                "target_temp_c",
                "max_grad_norm",
                "drift_sigma_limit",
                "max_z_clip",
            ):
                if hasattr(rule, key):
                    value = getattr(rule, key)
                    params["rule_version" if key == "version" else key] = value
        params.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**params)


@dataclass(frozen=True)
class RhythmProfile:
    """Spray/acquisition rhythm observed for one cavity."""

    cavity_id: str
    shot_count: int
    cadence_ms: float
    interval_cv: float
    first_ts_ms: int
    last_ts_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cavity_id": self.cavity_id,
            "shot_count": self.shot_count,
            "cadence_ms": round(self.cadence_ms, 3),
            "interval_cv": round(self.interval_cv, 6),
            "first_ts_ms": self.first_ts_ms,
            "last_ts_ms": self.last_ts_ms,
        }


@dataclass(frozen=True)
class CrossTalkMetrics:
    """Evidence quantifying adjacent-cavity heat-flow cross-talk and rhythm mismatch."""

    pair_scores: dict[str, float]
    adjacency_pairs: tuple[tuple[str, str], ...]
    max_pair_score: float
    mean_pair_score: float
    rhythm_profiles: dict[str, RhythmProfile]
    rhythm_divergence: float
    pooled_alert_zones: tuple[str, ...]
    pooled_watch_zones: tuple[str, ...]
    pooled_isolated_zones: tuple[str, ...]
    per_cavity_alert_zones: dict[str, tuple[str, ...]]
    pooled_contamination: bool
    status_divergent_zones: tuple[str, ...]
    pooled_valve_settings: dict[str, float]
    valve_bias_max_delta: float
    risk_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_scores": {k: round(v, 6) for k, v in sorted(self.pair_scores.items())},
            "adjacency_pairs": [list(p) for p in self.adjacency_pairs],
            "max_pair_score": round(self.max_pair_score, 6),
            "mean_pair_score": round(self.mean_pair_score, 6),
            "rhythm_profiles": {c: p.to_dict() for c, p in sorted(self.rhythm_profiles.items())},
            "rhythm_divergence": round(self.rhythm_divergence, 6),
            "pooled_alert_zones": list(self.pooled_alert_zones),
            "pooled_watch_zones": list(self.pooled_watch_zones),
            "pooled_isolated_zones": list(self.pooled_isolated_zones),
            "per_cavity_alert_zones": {
                c: list(z) for c, z in sorted(self.per_cavity_alert_zones.items())
            },
            "pooled_contamination": self.pooled_contamination,
            "status_divergent_zones": list(self.status_divergent_zones),
            "pooled_valve_settings": {
                z: round(v, 6) for z, v in sorted(self.pooled_valve_settings.items())
            },
            "valve_bias_max_delta_lpm": round(self.valve_bias_max_delta, 6),
            "cross_talk_risk_score": round(self.risk_score, 6),
        }


@dataclass(frozen=True)
class ArbitrationDecisionRecord:
    """The system ruling plus the auditable rationale and fragmentation trade-off."""

    mode: str
    requested_packing_mode: str
    policy_version: str
    reasons: tuple[str, ...]
    cavity_count: int
    mixed_batch_count: int
    mixed_fragment_count: int
    split_batch_count: int
    fragment_delta: int
    thresholds: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "decision_mode": self.mode,
            "chosen_mode": self.mode,
            "requested_packing_mode": self.requested_packing_mode,
            "policy_version": self.policy_version,
            "reasons": list(self.reasons),
            "rationale": "; ".join(self.reasons),
            "cavity_count": self.cavity_count,
            "mixed_batch_count": self.mixed_batch_count,
            "mixed_fragment_count": self.mixed_fragment_count,
            "split_batch_count": self.split_batch_count,
            "fragment_delta": self.fragment_delta,
            "fragment_saving": max(0, self.fragment_delta),
            "thresholds": dict(self.thresholds),
        }


@dataclass(frozen=True)
class CavityColdShutVerdict:
    """Per-cavity cold-shut ruling aggregating its cooling-zone gate verdicts."""

    cavity_id: str
    rule_version: str
    status: str
    action: str
    coldshut_prob: float
    max_zone_prob: float
    weighted_mean_risk: float
    alert_zones: tuple[str, ...]
    watch_zones: tuple[str, ...]
    isolated_zones: tuple[str, ...]
    verdict_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cavity_id": self.cavity_id,
            "rule_version": self.rule_version,
            "status": self.status,
            "coldshut_status": self.status,
            "action": self.action,
            "overall_action": self.action,
            "coldshut_prob": round(self.coldshut_prob, 12),
            "max_coldshut_prob": round(self.max_zone_prob, 12),
            "weighted_mean_risk": round(self.weighted_mean_risk, 12),
            "alert_zones": list(self.alert_zones),
            "watch_zones": list(self.watch_zones),
            "isolated_zones": list(self.isolated_zones),
            "verdict_count": self.verdict_count,
        }


@dataclass(frozen=True)
class CavityControlVerdict:
    """The required per-cavity output: water-valve settings + cold-shut judgment."""

    cavity_id: str
    rule_version: str
    sample_count: int
    shot_count: int
    zone_ids: tuple[str, ...]
    valve_settings: dict[str, float]
    valve_steps: dict[str, dict[str, Any]]
    zone_summaries: dict[str, dict[str, Any]]
    gate_report: dict[str, Any]
    coldshut: CavityColdShutVerdict
    state_digest: str
    mean_flux_kw_m2: float
    mean_temp_c: float

    def to_dict(self) -> dict[str, Any]:
        coldshut = self.coldshut.to_dict()
        valve_view = {z: float(v) for z, v in sorted(self.valve_settings.items())}
        return {
            "cavity_id": self.cavity_id,
            "rule_version": self.rule_version,
            "sample_count": self.sample_count,
            "shot_count": self.shot_count,
            "zone_ids": list(self.zone_ids),
            # Primary contract name requested by the shop-floor entry.
            "valve_settings": valve_view,
            # Explicit Chinese-domain / setpoint aliases for integrators.
            "water_valve_settings": dict(valve_view),
            "water_valve_setpoints": dict(valve_view),
            "valve_setpoints": dict(valve_view),
            "flow_setpoints_lpm": dict(valve_view),
            "recommended_flow_lpm": dict(valve_view),
            "valve_steps": {z: st for z, st in sorted(self.valve_steps.items())},
            "zone_summaries": {z: s for z, s in sorted(self.zone_summaries.items())},
            "gate_report": self.gate_report,
            "coldshut": coldshut,
            "coldshut_verdict": coldshut,
            "cold_shut_verdict": coldshut,
            "state_digest": self.state_digest,
            "mean_flux_kw_m2": round(self.mean_flux_kw_m2, 9),
            "mean_temp_c": round(self.mean_temp_c, 9),
        }


@dataclass(frozen=True)
class CavityEquivalence:
    """Proof that mixed packing and per-cavity whole-batch packing agree for one cavity."""

    cavity_id: str
    mixed_digest: str
    split_digest: str
    digest_match: bool
    max_mean_delta: float
    max_temp_delta: float
    max_flow_delta: float
    max_prob_delta: float
    status_match: bool
    matched: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cavity_id": self.cavity_id,
            "mixed_digest": self.mixed_digest,
            "split_digest": self.split_digest,
            "digest_match": self.digest_match,
            "max_mean_delta": self.max_mean_delta,
            "max_temp_delta": self.max_temp_delta,
            "max_flow_delta": self.max_flow_delta,
            "max_prob_delta": self.max_prob_delta,
            "status_match": self.status_match,
            "matched": self.matched,
        }


@dataclass(frozen=True)
class MixArbitrationReport:
    """Complete arbitration credential for one submitted logical mixed batch."""

    batch_key: str
    logical_batch_id: str
    rule_version: str
    watermark_ts_ms: int
    packing_mode: str
    decision: ArbitrationDecisionRecord
    cross_talk: CrossTalkMetrics
    cavities: dict[str, CavityControlVerdict]
    equivalence: tuple[CavityEquivalence, ...]
    equivalence_passed: bool
    order_invariance_verified: bool
    counts: dict[str, int]
    ledger: dict[str, Any] = field(default_factory=dict)
    receipt_id: int | None = None
    report_digest: str = ""
    created_at_ms: int = 0

    def cavity_reports(self) -> dict[str, dict[str, Any]]:
        return {cid: verdict.to_dict() for cid, verdict in sorted(self.cavities.items())}

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_key": self.batch_key,
            "logical_batch_id": self.logical_batch_id,
            "rule_version": self.rule_version,
            "watermark_ts_ms": self.watermark_ts_ms,
            "packing_mode": self.packing_mode,
            "decision": self.decision.to_dict(),
            "arbitration_decision": self.decision.to_dict(),
            "cross_talk": self.cross_talk.to_dict(),
            "evidence": {
                "policy_version": self.decision.policy_version,
                "decision": self.decision.to_dict(),
                "cross_talk": self.cross_talk.to_dict(),
                "equivalence": [e.to_dict() for e in self.equivalence],
                "order_invariance_verified": self.order_invariance_verified,
                "report_digest": self.report_digest,
                "receipt_id": self.receipt_id,
            },
            "cavity_count": len(self.cavities),
            "cavity_order": sorted(self.cavities.keys()),
            "cavities": self.cavity_reports(),
            "cavity_reports": self.cavity_reports(),
            "cavity_results": self.cavity_reports(),
            "cavity_verdicts": self.cavity_reports(),
            "per_cavity": self.cavity_reports(),
            "cavity_valve_settings": {
                cid: v.to_dict()["valve_settings"] for cid, v in sorted(self.cavities.items())
            },
            "cavity_coldshut": {
                cid: v.coldshut.to_dict() for cid, v in sorted(self.cavities.items())
            },
            "equivalence": [e.to_dict() for e in self.equivalence],
            "equivalence_passed": self.equivalence_passed,
            "order_invariance_verified": self.order_invariance_verified,
            "counts": dict(sorted(self.counts.items())),
            "ledger": dict(self.ledger),
            "receipt_id": self.receipt_id,
            "report_digest": self.report_digest,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """Ledger reconciliation and restart-recovery outcome."""

    db_path: str
    logical_batch_id: str
    reconciled: bool
    recovered: bool
    total_ledger_rows: int
    accepted_rows: int
    disposition_counts: dict[str, int]
    cavity_counts: dict[str, int]
    cross_batch_duplicates: int
    fragments: list[dict[str, Any]]
    fragments_received: int
    fragments_expected: int | None
    fragments_complete: bool
    rebuilt_cavities: dict[str, CavityControlVerdict]
    rebuilt_digests: dict[str, str]
    reference_receipt_batch_key: str | None
    digest_match: bool
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "logical_batch_id": self.logical_batch_id,
            "reconciled": self.reconciled,
            "recovered": self.recovered,
            "total_ledger_rows": self.total_ledger_rows,
            "accepted_rows": self.accepted_rows,
            "disposition_counts": dict(sorted(self.disposition_counts.items())),
            "cavity_counts": dict(sorted(self.cavity_counts.items())),
            "cross_batch_duplicates": self.cross_batch_duplicates,
            "fragments": self.fragments,
            "fragments_received": self.fragments_received,
            "fragments_expected": self.fragments_expected,
            "fragments_complete": self.fragments_complete,
            "rebuilt_cavities": {c: v.to_dict() for c, v in sorted(self.rebuilt_cavities.items())},
            "cavity_reports": {c: v.to_dict() for c, v in sorted(self.rebuilt_cavities.items())},
            "rebuilt_digests": dict(sorted(self.rebuilt_digests.items())),
            "reference_receipt_batch_key": self.reference_receipt_batch_key,
            "digest_match": self.digest_match,
            "notes": list(self.notes),
        }
