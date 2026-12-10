"""Adversarial equivalence / contamination / recovery / performance replay.

Runs the seven guarantees from the task statement as deterministic checks:

1. mixed packing == per-cavity standalone whole batches (digest + valves + verdict);
2. dry-cycle and die-wash rows never change conclusions;
3. cross-batch duplicate samples collapse in the durable ledger;
4. out-of-order split fragments reassemble canonically;
5. file-backed ledger survives a close/reopen (power restart) and reconciles;
6. arbitrary arrival shuffle is numerically invariant;
7. multi-cavity time and peak memory do not regress vs the single-cavity baseline.
"""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .perf import CavityPerfReport, benchmark_cavity_vs_single
from .scenario import generate_family_scenario
from .service import CavityMixArbiter


@dataclass(frozen=True)
class CavityReplayCheck:
    name: str
    passed: bool
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class CavityReplayAuditReport:
    seed: int
    cavity_count: int
    checks: tuple[CavityReplayCheck, ...]
    all_passed: bool
    decision_mode: str
    equivalence_passed: bool
    perf: CavityPerfReport | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "cavity_count": self.cavity_count,
            "all_passed": self.all_passed,
            "decision_mode": self.decision_mode,
            "equivalence_passed": self.equivalence_passed,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "checks": [c.to_dict() for c in self.checks],
            "perf": self.perf.to_dict() if self.perf is not None else None,
        }


def _digests(report: Any) -> dict[str, str]:
    return {cid: v.state_digest for cid, v in report.cavities.items()}


def run_cavity_fault_replay(
    *,
    seed: int = 2611,
    cavity_count: int = 4,
    shots_per_cavity: int = 18,
    run_perf: bool = True,
    perf_items: int = 300,
) -> CavityReplayAuditReport:
    started = time.perf_counter()
    checks: list[CavityReplayCheck] = []
    scenario = generate_family_scenario(
        cavity_count=cavity_count,
        shots_per_cavity=shots_per_cavity,
        seed=seed,
        cross_talk_strength=1.0,
        inject_coldshut=True,
        include_masked=True,
        include_duplicates=True,
        fragment_count=4,
    )

    # 1. Full mixed arbitration with built-in mixed-vs-split proof.
    arbiter = CavityMixArbiter()
    try:
        mixed_report = arbiter.arbitrate(
            scenario.readings,
            batch_key="family-mixed-full",
            logical_batch_id="AUDIT-FULL",
            adjacency=scenario.adjacency,
            persist=False,
        )
    finally:
        arbiter.close()
    checks.append(
        CavityReplayCheck(
            "mixed_packing_internal_equivalence",
            mixed_report.equivalence_passed,
            {
                "equivalence": [e.to_dict() for e in mixed_report.equivalence],
                "order_invariance": mixed_report.order_invariance_verified,
                "decision": mixed_report.decision.mode,
                "reasons": list(mixed_report.decision.reasons),
                "cross_talk_risk": mixed_report.cross_talk.risk_score,
            },
        ))
    expected_digests = _digests(mixed_report)

    # 1b. Each cavity submitted as its own standalone whole batch.
    split_digests: dict[str, str] = {}
    split_valve_deltas: dict[str, float] = {}
    split_status_match = True
    split_arbiter = CavityMixArbiter()
    try:
        for cid in scenario.cavity_ids:
            single = split_arbiter.arbitrate(
                scenario.per_cavity[cid],
                batch_key=f"standalone-{cid}",
                packing_mode="split",
                persist=False,
            )
            split_digests[cid] = single.cavities[cid].state_digest
            ref = mixed_report.cavities[cid]
            cand = single.cavities[cid]
            valve_delta = max(
                abs(ref.valve_settings.get(z, 0.0) - cand.valve_settings.get(z, 0.0))
                for z in ref.zone_ids
            )
            split_valve_deltas[cid] = valve_delta
            split_status_match = split_status_match and ref.coldshut.status == cand.coldshut.status
    finally:
        split_arbiter.close()
    split_match = split_digests == expected_digests and split_status_match and max(split_valve_deltas.values(), default=0.0) <= 1e-9
    checks.append(
        CavityReplayCheck(
            "mixed_matches_each_cavity_standalone_whole_batch",
            split_match,
            {
                "mixed_digests": expected_digests,
                "split_digests": split_digests,
                "max_valve_delta": max(split_valve_deltas.values(), default=0.0),
                "status_match": split_status_match,
                "alert_cavity": scenario.alert_cavity_id,
                "alert_status": (
                    mixed_report.cavities[scenario.alert_cavity_id].coldshut.status
                    if scenario.alert_cavity_id
                    else None
                ),
            },
        )
    )

    # 2. Dry cycles + die-wash filling must be zero-contribution.
    mask_arbiter = CavityMixArbiter()
    try:
        clean_report = mask_arbiter.arbitrate(
            scenario.readings, batch_key="mask-clean", persist=False
        )
        padded_report = mask_arbiter.arbitrate(
            list(scenario.readings) + list(scenario.masked_readings),
            batch_key="mask-padded",
            persist=False,
        )
    finally:
        mask_arbiter.close()
    mask_match = _digests(clean_report) == _digests(padded_report)
    checks.append(
        CavityReplayCheck(
            "dry_and_wash_masking_keeps_conclusion",
            mask_match,
            {
                "masked_rows": len(scenario.masked_readings),
                "clean_counts": clean_report.counts,
                "padded_counts": padded_report.counts,
                "digest_match": mask_match,
            },
        )
    )

    # 3 + 4 + 5. Durable ledger: cross-batch duplicates, out-of-order fragments, restart.
    with tempfile.TemporaryDirectory(prefix="cavity-audit-") as tmp:
        db_path = str(Path(tmp) / "cavity_audit.sqlite3")

        ledger_arb = CavityMixArbiter(db_path=db_path)
        try:
            full_persisted = ledger_arb.arbitrate(
                scenario.readings,
                batch_key="logical-full-plan",
                logical_batch_id="LB-RECOVER",
                adjacency=scenario.adjacency,
                persist=True,
            )
            # Cross-batch exact repeat of the full set under a new batch key.
            repeat_report = ledger_arb.arbitrate(
                scenario.all_including_duplicates()[: len(scenario.readings)],
                batch_key="cross-batch-repeat",
                logical_batch_id="LB-RECOVER",
                persist=True,
            )
            # Re-submit the sampled duplicate rows as yet another batch.
            dup_report = ledger_arb.arbitrate(
                scenario.duplicate_readings,
                batch_key="cross-batch-dup-samples",
                logical_batch_id="LB-RECOVER",
                persist=True,
            )
            cross_dups = ledger_arb.ledger.cross_batch_duplicate_count() if ledger_arb.ledger else 0
            reconcile_in_proc = ledger_arb.reconcile("LB-RECOVER", persist_receipt=False)
            inproc_match = (
                reconcile_in_proc.reconciled
                and reconcile_in_proc.digest_match
                and reconcile_in_proc.rebuilt_digests == expected_digests
            )
        finally:
            ledger_arb.close()

        checks.append(
            CavityReplayCheck(
                "cross_batch_duplicates_do_not_change_conclusion",
                bool(cross_dups > 0 and inproc_match and repeat_report.equivalence_passed and dup_report.equivalence_passed),
                {
                    "cross_batch_duplicate_sightings": cross_dups,
                    "rebuilt_digests": reconcile_in_proc.rebuilt_digests,
                    "expected_digests": expected_digests,
                    "digest_match": reconcile_in_proc.digest_match,
                    "cavity_counts": reconcile_in_proc.cavity_counts,
                },
            )
        )

        # Out-of-order fragment cut submitted to a FRESH logical group, then restart.
        frag_db = str(Path(tmp) / "cavity_fragments.sqlite3")
        frag_arb = CavityMixArbiter(db_path=frag_db)
        try:
            total_frags = len(scenario.fragments)
            for seq in scenario.fragment_order:
                frag_arb.arbitrate(
                    scenario.fragments[seq],
                    batch_key=f"frag-batch-{seq:02d}",
                    logical_batch_id="LB-FRAGMENTS",
                    fragment_seq=seq,
                    fragment_total=total_frags,
                    adjacency=scenario.adjacency,
                    persist=True,
                )
        finally:
            frag_arb.close()

        # Simulate power restart: brand-new process-level arbiter/connection.
        recovered = CavityMixArbiter.recover_file(frag_db, "LB-FRAGMENTS")
        frag_match = (
            recovered.fragments_complete
            and recovered.reconciled
            and recovered.accepted_rows == len(scenario.readings)
            and recovered.rebuilt_digests == expected_digests
        )
        checks.append(
            CavityReplayCheck(
                "out_of_order_fragments_reconcile_after_restart",
                bool(frag_match),
                {
                    "fragment_order_submitted": list(scenario.fragment_order),
                    "fragments_received": recovered.fragments_received,
                    "fragments_expected": recovered.fragments_expected,
                    "fragments_complete": recovered.fragments_complete,
                    "accepted_rows": recovered.accepted_rows,
                    "expected_accepted": len(scenario.readings),
                    "rebuilt_digests": recovered.rebuilt_digests,
                    "expected_digests": expected_digests,
                    "notes": list(recovered.notes),
                },
            )
        )

    # 6. Explicit shuffle invariance of the public arbitration output.
    shuffled = list(scenario.readings)
    import random

    random.Random(seed + 4242).shuffle(shuffled)
    shuffle_arb = CavityMixArbiter()
    try:
        shuffled_report = shuffle_arb.arbitrate(
            shuffled, batch_key="shuffled-order", persist=False
        )
    finally:
        shuffle_arb.close()
    shuffle_match = _digests(shuffled_report) == expected_digests
    checks.append(
        CavityReplayCheck(
            "arrival_order_shuffle_invariant",
            shuffle_match and shuffled_report.equivalence_passed,
            {"digest_match": shuffle_match},
        )
    )

    # 7. Per-cavity outputs are always present with valve settings and a verdict.
    outputs_ok = all(
        bool(rep.cavities[cid].valve_settings)
        and rep.cavities[cid].coldshut.status in {
            "nominal", "watch", "coldshut_alert", "isolated_outlier", "empty"
        }
        for cid in scenario.cavity_ids
        for rep in [mixed_report]
    )
    receipt_ok = bool(mixed_report.report_digest) and bool(mixed_report.decision.policy_version)
    checks.append(
        CavityReplayCheck(
            "per_cavity_valve_and_coldshut_outputs_with_credential",
            bool(outputs_ok and receipt_ok),
            {
                "cavities": {
                    cid: {
                        "valve_settings": mixed_report.cavities[cid].valve_settings,
                        "coldshut_status": mixed_report.cavities[cid].coldshut.status,
                        "action": mixed_report.cavities[cid].coldshut.action,
                    }
                    for cid in scenario.cavity_ids
                },
                "report_digest": mixed_report.report_digest,
                "policy_version": mixed_report.decision.policy_version,
            },
        )
    )

    perf_report: CavityPerfReport | None = None
    if run_perf:
        perf_report = benchmark_cavity_vs_single(
            items=perf_items, cavity_count=cavity_count, batch_size=30, seed=seed
        )
        checks.append(
            CavityReplayCheck(
                "multicavity_time_and_memory_no_regression",
                perf_report.non_regressed,
                perf_report.to_dict(),
            )
        )

    all_passed = all(c.passed for c in checks)
    return CavityReplayAuditReport(
        seed=seed,
        cavity_count=cavity_count,
        checks=tuple(checks),
        all_passed=all_passed,
        decision_mode=mixed_report.decision.mode,
        equivalence_passed=mixed_report.equivalence_passed,
        perf=perf_report,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
    )
