"""Tests for family-mold multi-cavity mixed-batch arbitration.

Covers the task guarantees:

* the existing shot entry yields per-cavity water-valve settings and cold-shut rulings;
* mixed packing is exactly equivalent to each cavity's standalone whole batch;
* the system rules mixed vs split with persisted evidence/receipts;
* dry shots, die-wash filling, and cross-batch duplicates cannot move conclusions;
* out-of-order split fragments and power restart reconcile from durable samples;
* multi-cavity time/peak memory do not regress versus the single-cavity baseline.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from diecast_cavity_align import CavityMixArbiter as TopLevelArbiter
from diecast_cavity_align.cavity_mix_arbiter import (
    CavityMixArbiter,
    benchmark_cavity_vs_single,
    generate_family_scenario,
    run_cavity_fault_replay,
)
from diecast_cavity_align.cavity_mix_arbitrator import CavityMixArbitrator as SpelledAlias
from diecast_cavity_align.engine import DiecastAlignmentEngine
from diecast_cavity_align.family_mold_mixer import FamilyMoldMixer
from diecast_cavity_align.http_api import DiecastHttpRouter
from diecast_cavity_align.shot_cycle_loader import ShotCycleLoader


def _small_cavity_payload() -> list[dict]:
    """Two cavities, each with two cooling zones and a clear cold-shut deficit."""
    rows: list[dict] = []
    base = 1_700_000_000_000
    for cid, level, temp_level in (("C1", 186.0, 236.0), ("C2", 150.0, 208.0)):
        for k in range(10):
            for z, (suffix, role, off) in enumerate(
                (("gate", "gate_runner", 4.0), ("wall", "fixed_half", 0.0))
            ):
                rows.append(
                    {
                        "shot_id": f"{cid}-shot-{k:02d}",
                        "event_ts_ms": base + k * 400 + z * 7,
                        "ingest_ts_ms": base + k * 400 + 30,
                        "shard_id": f"shard-{z}",
                        "zone_id": f"zone-{cid}-{suffix}",
                        "channel_id": f"tc-{z + 1:02d}",
                        "cavity_id": cid,
                        "cavity_role": role,
                        "flux_kw_m2": level + off + (k % 3) * 1.5,
                        "mold_temp_c": temp_level + (k % 4) - 1.0,
                        "coolant_flow_lpm": 18.0 + z,
                    }
                )
    return rows


class TestCavityMixArbitration(unittest.TestCase):
    def test_entry_returns_per_cavity_valve_settings_and_coldshut(self) -> None:
        arbiter = CavityMixArbiter()
        try:
            report = arbiter.arbitrate(
                _small_cavity_payload(),
                batch_key="small-mixed",
                packing_mode="auto",
                persist=False,
            )
        finally:
            arbiter.close()

        self.assertEqual(set(report.cavities), {"C1", "C2"})
        payload = report.to_dict()
        # JSON serialization must be clean (the HTTP layer json.dumps it).
        json.dumps(payload, ensure_ascii=False)

        c1 = report.cavities["C1"]
        self.assertEqual(set(c1.zone_ids), {"zone-C1-gate", "zone-C1-wall"})
        self.assertEqual(set(c1.valve_settings), {"zone-C1-gate", "zone-C1-wall"})
        for flow in c1.valve_settings.values():
            self.assertGreater(flow, 0.0)
            self.assertLessEqual(flow, 48.0)
        self.assertIn(c1.coldshut.status, {"nominal", "watch", "coldshut_alert", "isolated_outlier", "empty"})
        # C2 has a sustained flux/temp deficit -> cold-shut alert.
        c2 = report.cavities["C2"]
        self.assertEqual(c2.coldshut.status, "coldshut_alert")
        self.assertEqual(c2.coldshut.action, "hold_inspect_coldshut")
        self.assertGreaterEqual(c2.coldshut.coldshut_prob, 0.8)
        # Alias keys used by shop-floor integrators.
        self.assertEqual(
            payload["cavity_reports"]["C2"]["water_valve_settings"],
            payload["cavity_reports"]["C2"]["valve_settings"],
        )
        self.assertEqual(
            payload["cavity_reports"]["C2"]["coldshut_verdict"]["status"],
            "coldshut_alert",
        )

    def test_mixed_batch_is_exactly_each_cavity_standalone_whole_batch(self) -> None:
        scenario = generate_family_scenario(
            cavity_count=4, shots_per_cavity=12, seed=2611, include_masked=False,
            include_duplicates=False,
        )
        arbiter = CavityMixArbiter()
        try:
            mixed = arbiter.arbitrate(
                scenario.readings, batch_key="mix", adjacency=scenario.adjacency, persist=False
            )
            self.assertTrue(mixed.equivalence_passed)
            self.assertTrue(mixed.order_invariance_verified)
            for eq in mixed.equivalence:
                self.assertTrue(eq.digest_match, eq)
                self.assertTrue(eq.matched, eq)
                self.assertEqual(eq.max_flow_delta, 0.0)

            for cid in scenario.cavity_ids:
                standalone = arbiter.arbitrate(
                    scenario.per_cavity[cid],
                    batch_key=f"standalone-{cid}",
                    packing_mode="split",
                    persist=False,
                )
                ref = mixed.cavities[cid]
                cand = standalone.cavities[cid]
                self.assertEqual(ref.state_digest, cand.state_digest, msg=cid)
                self.assertEqual(ref.coldshut.status, cand.coldshut.status, msg=cid)
                for zone in ref.zone_ids:
                    self.assertAlmostEqual(
                        ref.valve_settings[zone], cand.valve_settings[zone], places=12, msg=cid
                    )
        finally:
            arbiter.close()

    def test_system_rules_and_keeps_evidence_receipt(self) -> None:
        scenario = generate_family_scenario(cavity_count=4, shots_per_cavity=18, seed=2611)
        arbiter = CavityMixArbiter()
        try:
            strong = arbiter.arbitrate(
                scenario.readings, batch_key="strong", adjacency=scenario.adjacency, persist=False
            )
            self.assertEqual(strong.decision.mode, "split")
            self.assertTrue(strong.decision.reasons)
            self.assertGreater(strong.cross_talk.risk_score, 0.55)
            self.assertTrue(strong.report_digest)
            evidence = strong.to_dict()["evidence"]
            self.assertEqual(evidence["report_digest"], strong.report_digest)
            self.assertIn("cross_talk", evidence)

            forced_mixed = arbiter.arbitrate(
                scenario.readings, batch_key="forced-mixed", packing_mode="mixed", persist=False
            )
            self.assertEqual(forced_mixed.decision.mode, "mixed")
            forced_split = arbiter.arbitrate(
                scenario.readings, batch_key="forced-split", packing_mode="split", persist=False
            )
            self.assertEqual(forced_split.decision.mode, "split")
            unknown = arbiter.arbitrate(
                scenario.readings, batch_key="bad-mode", packing_mode="totally-unknown", persist=False
            )
            self.assertEqual(unknown.packing_mode, "auto")
        finally:
            arbiter.close()

    def test_clean_independent_cavities_are_ruled_mixed(self) -> None:
        scenario = generate_family_scenario(
            cavity_count=4,
            shots_per_cavity=18,
            seed=2611,
            cross_talk_strength=0.0,
            inject_coldshut=False,
            include_masked=False,
            include_duplicates=False,
        )
        arbiter = CavityMixArbiter()
        try:
            report = arbiter.arbitrate(
                scenario.readings, batch_key="clean", adjacency=scenario.adjacency, persist=False
            )
            self.assertEqual(report.decision.mode, "mixed")
            self.assertLess(report.cross_talk.risk_score, 0.55)
            self.assertTrue(report.equivalence_passed)
        finally:
            arbiter.close()

    def test_dry_wash_and_sentinels_do_not_change_conclusion(self) -> None:
        scenario = generate_family_scenario(cavity_count=3, shots_per_cavity=10, seed=7)
        arbiter = CavityMixArbiter()
        try:
            clean = arbiter.arbitrate(scenario.readings, batch_key="clean", persist=False)
            padded = arbiter.arbitrate(
                list(scenario.readings) + list(scenario.masked_readings),
                batch_key="padded",
                persist=False,
            )
            self.assertEqual(padded.counts["masked"], len(scenario.masked_readings))
            self.assertEqual(
                {c: v.state_digest for c, v in clean.cavities.items()},
                {c: v.state_digest for c, v in padded.cavities.items()},
            )
            self.assertEqual(
                {c: v.coldshut.status for c, v in clean.cavities.items()},
                {c: v.coldshut.status for c, v in padded.cavities.items()},
            )

            # Explicit sentinel / non-finite rows delivered as raw dicts.
            raw = [r.to_dict() for r in scenario.readings[:36]]
            raw.append(
                {
                    "shot_id": "sentinel-dry", "event_ts_ms": scenario.readings[0].event_ts_ms + 5,
                    "zone_id": scenario.readings[0].zone_id, "channel_id": "tc-bad",
                    "cavity_id": scenario.readings[0].cavity_id, "cavity_role": "gate_runner",
                    "flux_kw_m2": -999.0, "mold_temp_c": 20.0, "coolant_flow_lpm": 0.0,
                    "flag": "dry_cycle",
                }
            )
            raw.append(
                {
                    "shot_id": "nan-row", "event_ts_ms": scenario.readings[0].event_ts_ms + 6,
                    "zone_id": scenario.readings[0].zone_id, "channel_id": "tc-nan",
                    "cavity_id": scenario.readings[0].cavity_id, "cavity_role": "gate_runner",
                    "flux_kw_m2": float("nan"), "mold_temp_c": 230.0, "coolant_flow_lpm": 18.0,
                    "flag": "normal",
                }
            )
            with_sentinels = arbiter.arbitrate(raw, batch_key="sentinels", persist=False)
            base = arbiter.arbitrate(
                [r.to_dict() for r in scenario.readings[:36]], batch_key="base36", persist=False
            )
            self.assertEqual(
                {c: v.state_digest for c, v in base.cavities.items()},
                {c: v.state_digest for c, v in with_sentinels.cavities.items()},
            )
        finally:
            arbiter.close()

    def test_cavity_id_field_aliases_and_default(self) -> None:
        loader = ShotCycleLoader()
        parsed = loader.parse_reading(
            {
                "shot_id": "s1", "event_ts_ms": 1000, "zone_id": "z1",
                "flux_kw_m2": 185.0, "mold_temp_c": 235.0, "coolant_flow_lpm": 18.0,
                "cavity_code": "C-9",
            }
        )
        self.assertEqual(parsed.cavity_id, "C-9")
        numeric = loader.parse_reading(
            {
                "shot_id": "s2", "event_ts_ms": 1001, "zone_id": "z1",
                "flux_kw_m2": 185.0, "mold_temp_c": 235.0, "coolant_flow_lpm": 18.0,
                "cavity_index": 2,
            }
        )
        self.assertEqual(numeric.cavity_id, "cavity-2")
        legacy = loader.parse_reading(
            {
                "shot_id": "s3", "event_ts_ms": 1002, "zone_id": "z1",
                "flux_kw_m2": 185.0, "mold_temp_c": 235.0, "coolant_flow_lpm": 18.0,
            }
        )
        self.assertEqual(legacy.cavity_id, "default")


class TestLedgerReconciliationRecovery(unittest.TestCase):
    def test_cross_batch_duplicates_collapse_and_reconcile(self) -> None:
        scenario = generate_family_scenario(
            cavity_count=3, shots_per_cavity=10, seed=31, include_masked=True,
            include_duplicates=True, fragment_count=3,
        )
        expected = CavityMixArbiter()
        try:
            full = expected.arbitrate(scenario.readings, batch_key="expected", persist=False)
            expected_digests = {c: v.state_digest for c, v in full.cavities.items()}
        finally:
            expected.close()

        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / "dup.sqlite3")
            arbiter = CavityMixArbiter(db_path=db)
            try:
                arbiter.arbitrate(
                    scenario.readings, batch_key="batch-1", logical_batch_id="LB-DUP", persist=True
                )
                # Same physical samples re-submitted under a new batch key.
                arbiter.arbitrate(
                    list(scenario.readings), batch_key="batch-2-repeat",
                    logical_batch_id="LB-DUP", persist=True,
                )
                # The generated duplicate subset as a third cross-batch delivery.
                arbiter.arbitrate(
                    scenario.duplicate_readings, batch_key="batch-3-dups",
                    logical_batch_id="LB-DUP", persist=True,
                )
                self.assertGreater(arbiter.ledger.cross_batch_duplicate_count(), 0)
                report = arbiter.reconcile("LB-DUP", persist_receipt=False)
                self.assertTrue(report.reconciled)
                self.assertEqual(report.accepted_rows, len(scenario.readings))
                self.assertEqual(report.rebuilt_digests, expected_digests)
                self.assertTrue(report.digest_match)
            finally:
                arbiter.close()

            # Reopen (power restart) and reconcile again with no new writes.
            recovered = CavityMixArbiter.recover_file(db, "LB-DUP")
            self.assertTrue(recovered.recovered)
            self.assertEqual(recovered.accepted_rows, len(scenario.readings))
            self.assertEqual(recovered.rebuilt_digests, expected_digests)

    def test_out_of_order_fragments_recover_after_restart(self) -> None:
        scenario = generate_family_scenario(
            cavity_count=4, shots_per_cavity=14, seed=55, include_masked=True,
            include_duplicates=False, fragment_count=5,
        )
        expected_arb = CavityMixArbiter()
        try:
            full = expected_arb.arbitrate(
                scenario.readings, batch_key="full-truth", adjacency=scenario.adjacency, persist=False
            )
            expected_digests = {c: v.state_digest for c, v in full.cavities.items()}
        finally:
            expected_arb.close()

        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / "frag.sqlite3")
            arbiter = CavityMixArbiter(db_path=db)
            try:
                total = len(scenario.fragments)
                # Submit fragments in the deliberately shuffled order.
                for seq in scenario.fragment_order:
                    arbiter.arbitrate(
                        scenario.fragments[seq],
                        batch_key=f"frag-{seq}",
                        logical_batch_id="LB-FRAG",
                        fragment_seq=seq,
                        fragment_total=total,
                        adjacency=scenario.adjacency,
                        persist=True,
                    )
            finally:
                arbiter.close()

            recovered = CavityMixArbiter.recover_file(db, "LB-FRAG")
            self.assertTrue(recovered.fragments_complete)
            self.assertEqual(recovered.fragments_received, len(scenario.fragments))
            self.assertEqual(recovered.accepted_rows, len(scenario.readings))
            self.assertEqual(recovered.rebuilt_digests, expected_digests)

            # A duplicate fragment arriving after restart must not change the state.
            restarted = CavityMixArbiter(db_path=db)
            try:
                seq0 = scenario.fragment_order[0]
                restarted.arbitrate(
                    scenario.fragments[seq0],
                    batch_key=f"frag-{seq0}-resend",
                    logical_batch_id="LB-FRAG",
                    fragment_seq=seq0,
                    fragment_total=len(scenario.fragments),
                    persist=True,
                )
                again = restarted.reconcile("LB-FRAG", persist_receipt=False)
                self.assertEqual(again.rebuilt_digests, expected_digests)
                self.assertEqual(again.accepted_rows, len(scenario.readings))
            finally:
                restarted.close()


class TestEngineAndHttpCavityEntry(unittest.TestCase):
    def test_existing_shots_entry_and_http_routes_deliver_cavity_outputs(self) -> None:
        scenario = generate_family_scenario(cavity_count=3, shots_per_cavity=8, seed=808)
        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / "engine.sqlite3")
            engine = DiecastAlignmentEngine(db_path=db)
            router = DiecastHttpRouter(engine)
            try:
                body = json.dumps(
                    {
                        "batch_key": "http-cavity-batch",
                        "logical_batch_id": "LB-HTTP-1",
                        "packing_mode": "auto",
                        "adjacency": [list(p) for p in scenario.adjacency],
                        "watermark_ts_ms": max(r.event_ts_ms for r in scenario.readings) + 500,
                        "readings": [r.to_dict() for r in scenario.readings],
                    }
                ).encode("utf-8")
                status, result = router.dispatch("POST", "/api/v1/diecast/shots", body)
                self.assertEqual(status, 200, result)
                self.assertTrue(result["cavity_equivalence_passed"])
                self.assertIn(result["cavity_decision"], {"mixed", "split"})
                self.assertEqual(set(result["cavity_reports"]), set(scenario.cavity_ids))
                for cid, report in result["cavity_reports"].items():
                    self.assertTrue(report["valve_settings"])
                    self.assertIn(report["coldshut"]["status"],
                                  {"nominal", "watch", "coldshut_alert", "isolated_outlier"})

                routes = router.dispatch("GET", "/routes")[1]["routes"]
                paths = {r["path"] for r in routes}
                self.assertIn("/api/v1/diecast/cavity-mix", paths)
                self.assertIn("/api/v1/diecast/cavity-reconcile", paths)

                status, rec = router.dispatch(
                    "GET", "/api/v1/diecast/cavity-reconcile?logical_batch_id=LB-HTTP-1"
                )
                self.assertEqual(status, 200)
                self.assertTrue(rec["reconciled"])
                self.assertEqual(rec["accepted_rows"], len(scenario.readings))

                status, audit = router.dispatch("GET", "/api/v1/diecast/audit?limit=100")
                event_types = [e["event_type"] for e in audit["audit_events"]]
                self.assertIn("CAVITY_MIX_ARBITRATED", event_types)
            finally:
                engine.close()

            # Power restart: a fresh engine over the same file reconciles.
            engine2 = DiecastAlignmentEngine(db_path=db)
            try:
                rec2 = engine2.reconcile_cavity_ledger("LB-HTTP-1")
                expected = CavityMixArbiter().arbitrate(
                    scenario.readings, batch_key="truth", persist=False
                )
                self.assertEqual(
                    rec2["rebuilt_digests"], {c: v.state_digest for c, v in expected.cavities.items()}
                )
            finally:
                engine2.close()

    def test_legacy_payload_without_cavity_id_keeps_contract(self) -> None:
        engine = DiecastAlignmentEngine(":memory:")
        try:
            result = engine.process_shot_batch(
                "legacy-batch",
                [
                    {
                        "shot_id": "s1", "event_ts_ms": 1000, "shard_id": "a",
                        "zone_id": "zone-fixed-gate", "channel_id": "tc-01",
                        "cavity_role": "gate_runner", "flux_kw_m2": 188.5,
                        "mold_temp_c": 238.0, "coolant_flow_lpm": 19.5,
                    },
                    {
                        "shot_id": "s2", "event_ts_ms": 1100, "shard_id": "b",
                        "zone_id": "zone-moving-core", "channel_id": "tc-02",
                        "cavity_role": "moving_half", "flux_kw_m2": 182.0,
                        "mold_temp_c": 231.5, "coolant_flow_lpm": 17.5,
                    },
                ],
                watermark_ts_ms=1200,
            )
            self.assertEqual(result["accepted_count"], 2)
            self.assertEqual(result["cavity_count"], 1)
            self.assertIn("default", result["cavity_reports"])
            self.assertTrue(result["cavity_equivalence_passed"])
        finally:
            engine.close()


class TestPerfAndAliasesAndReplay(unittest.TestCase):
    def test_multicavity_perf_non_regression_vs_single_baseline(self) -> None:
        report = benchmark_cavity_vs_single(items=240, cavity_count=4, batch_size=30, seed=2611)
        self.assertTrue(report.time_non_regressed, report.to_dict())
        self.assertTrue(report.memory_non_regressed, report.to_dict())
        self.assertTrue(report.non_regressed)
        self.assertLessEqual(report.time_ratio, 3.0)
        self.assertLessEqual(report.memory_ratio, 2.35)

    def test_k1_topology_has_no_per_cavity_overhead(self) -> None:
        report = benchmark_cavity_vs_single(items=300, cavity_count=1, batch_size=30, seed=2611)
        self.assertLessEqual(report.time_ratio, 2.0, report.to_dict())
        self.assertLessEqual(report.memory_ratio, 2.35, report.to_dict())

    def test_naming_aliases_point_to_same_implementation(self) -> None:
        self.assertIs(SpelledAlias, CavityMixArbiter)
        self.assertIs(FamilyMoldMixer, CavityMixArbiter)
        self.assertIs(TopLevelArbiter, CavityMixArbiter)

    def test_full_cavity_fault_replay_audits_all_guarantees(self) -> None:
        report = run_cavity_fault_replay(
            seed=2611, cavity_count=3, shots_per_cavity=10, run_perf=False
        )
        self.assertTrue(report.all_passed, [c.to_dict() for c in report.checks if not c.passed])
        for check in report.checks:
            self.assertIsInstance(check.passed, bool, check.name)
            self.assertTrue(check.passed, check.name)
        self.assertTrue(report.equivalence_passed)
        self.assertIn(report.decision_mode, {"mixed", "split"})


if __name__ == "__main__":
    unittest.main()
