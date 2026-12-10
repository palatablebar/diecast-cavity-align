"""Command-line interface for die-casting cavity thermal alignment and verification."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Sequence

from diecast_cavity_align.cavity_mix_arbiter import (
    benchmark_cavity_vs_single,
    generate_family_scenario,
    run_cavity_fault_replay,
)
from diecast_cavity_align.cavity_replay_bench import CavityReplayBench
from diecast_cavity_align.engine import DiecastAlignmentEngine
from diecast_cavity_align.http_api import create_http_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diecast-cavity-align",
        description="High-pressure die-casting aluminum mold cavity thermal alignment CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run synthetic HPDC cavity alignment demo pipeline")
    p_demo.add_argument("--db", default=":memory:", help="SQLite path (default: :memory:)")

    p_bench = sub.add_parser("bench", help="Benchmark throughput, P95 latency, and O(N) memory")
    p_bench.add_argument("--items", type=int, default=600, help="Total streaming shots")
    p_bench.add_argument("--batches", type=int, default=20, help="Number of micro-batches")
    p_bench.add_argument(
        "--scaling-check",
        action="store_true",
        help="Also compare N vs 2N tracemalloc peak ratio",
    )

    p_fault = sub.add_parser(
        "fault-replay",
        aliases=["fuzz"],
        help="Verify single/micro/full/shuffled/sharded/masked parity, retraction, and rollback",
    )
    p_fault.add_argument("--shots", type=int, default=64, help="Synthetic shots per parity run")
    p_fault.add_argument("--seed", type=int, default=9907, help="Deterministic RNG seed")

    p_cav_demo = sub.add_parser(
        "cavity-demo",
        aliases=["family-demo", "mix-demo", "cavity-mix-demo", "family-mold-demo"],
        help="End-to-end family-mold multi-cavity arbitration, equivalence, and restart recovery demo",
    )
    p_cav_demo.add_argument("--db", default=None, help="Optional SQLite path for the arbitration ledger")
    p_cav_demo.add_argument("--cavities", type=int, default=4, help="Number of product cavities")
    p_cav_demo.add_argument("--shots", type=int, default=18, help="Shots per cavity")
    p_cav_demo.add_argument("--seed", type=int, default=2611, help="Deterministic RNG seed")

    p_cav_replay = sub.add_parser(
        "cavity-replay",
        aliases=["mix-replay", "cavity-fuzz", "family-replay", "cavity-equivalence", "mix-audit"],
        help="Run mixed-vs-split equivalence, mask/duplicate immunity, fragment restart reconciliation, and perf checks",
    )
    p_cav_replay.add_argument("--cavities", type=int, default=4, help="Number of product cavities")
    p_cav_replay.add_argument("--shots", type=int, default=18, help="Shots per cavity")
    p_cav_replay.add_argument("--seed", type=int, default=2611, help="Deterministic RNG seed")
    p_cav_replay.add_argument("--no-perf", action="store_true", help="Skip the time/memory regression check")

    p_cav_bench = sub.add_parser(
        "cavity-bench",
        aliases=["mix-bench", "cavity-perf", "cavity-scale"],
        help="Compare multi-cavity time and tracemalloc peak memory against the single-cavity baseline",
    )
    p_cav_bench.add_argument("--items", type=int, default=600, help="Total telemetry readings")
    p_cav_bench.add_argument("--cavities", type=int, default=4, help="Number of product cavities")
    p_cav_bench.add_argument("--batch-size", type=int, default=30, help="Streaming chunk size")
    p_cav_bench.add_argument("--seed", type=int, default=2611, help="Deterministic RNG seed")

    p_serve = sub.add_parser("serve", help="Start HTTP diagnostic and alignment control server")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument(
        "--db",
        default=os.environ.get("DIECAST_DB_PATH", ":memory:"),
        help="SQLite WAL file path",
    )
    return parser


def run_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, object]]:
    """Execute CLI command and return (exit_code, structured_payload)."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "demo":
        engine = DiecastAlignmentEngine(db_path=args.db)
        try:
            payload = engine.run_demo_scenario()
            return (0 if payload["parity_all_passed"] else 1), payload
        finally:
            engine.close()

    if args.command == "bench":
        bench = CavityReplayBench()
        items = max(10, int(args.items))
        batches = max(1, int(args.batches))
        batch_size = max(1, items // batches)
        run = bench.benchmark_streaming(item_count=items, batch_size=batch_size)
        payload: dict[str, object] = {"benchmark": run.to_dict()}
        if args.scaling_check:
            scaling = bench.benchmark_memory_scaling(
                base_items=max(120, items // 2),
                batch_size=batch_size,
            )
            payload["memory_scaling"] = scaling.to_dict()
        return 0, payload

    if args.command in ("fault-replay", "fuzz"):
        bench = CavityReplayBench()
        report = bench.run_fault_replay(num_shots=int(args.shots), seed=int(args.seed))
        return (0 if report.all_passed else 1), report.to_dict()

    if args.command in (
        "cavity-replay", "mix-replay", "cavity-fuzz", "family-replay",
        "cavity-equivalence", "mix-audit",
    ):
        report = run_cavity_fault_replay(
            seed=int(args.seed),
            cavity_count=int(args.cavities),
            shots_per_cavity=int(args.shots),
            run_perf=not bool(args.no_perf),
        )
        return (0 if report.all_passed else 1), report.to_dict()

    if args.command in ("cavity-bench", "mix-bench", "cavity-perf", "cavity-scale"):
        report = benchmark_cavity_vs_single(
            items=int(args.items),
            cavity_count=int(args.cavities),
            batch_size=int(args.batch_size),
            seed=int(args.seed),
        )
        return (0 if report.non_regressed else 1), {"cavity_perf": report.to_dict()}

    if args.command in (
        "cavity-demo", "family-demo", "mix-demo", "cavity-mix-demo", "family-mold-demo",
    ):
        import tempfile
        from pathlib import Path

        from diecast_cavity_align.cavity_mix_arbiter import CavityMixArbiter

        scenario = generate_family_scenario(
            cavity_count=int(args.cavities),
            shots_per_cavity=int(args.shots),
            seed=int(args.seed),
        )
        # The real sampling entry receives normal shots together with dry/wash
        # rows; the loader must strip the masks before any conclusion is drawn.
        demo_inputs = list(scenario.readings) + list(scenario.masked_readings)
        arbiter = CavityMixArbiter(db_path=args.db) if args.db else CavityMixArbiter()
        try:
            report = arbiter.arbitrate(
                demo_inputs,
                batch_key="cavity-demo-full-mixed",
                logical_batch_id="CAVITY-DEMO",
                adjacency=scenario.adjacency,
                persist=True,
            )
        finally:
            arbiter.close()

        # Demonstrate out-of-order split + power-restart reconciliation on disk.
        recovery_payload: dict[str, object] = {}
        recovery_ok = False
        with tempfile.TemporaryDirectory(prefix="cavity-demo-") as tmp:
            frag_db = str(Path(tmp) / "cavity_demo.sqlite3")
            frag_arb = CavityMixArbiter(db_path=frag_db)
            try:
                total = len(scenario.fragments)
                for seq in scenario.fragment_order:
                    frag_arb.arbitrate(
                        scenario.fragments[seq],
                        batch_key=f"demo-frag-{seq:02d}",
                        logical_batch_id="CAVITY-DEMO-FRAGMENTS",
                        fragment_seq=seq,
                        fragment_total=total,
                        adjacency=scenario.adjacency,
                        persist=True,
                    )
            finally:
                frag_arb.close()
            recovered = CavityMixArbiter.recover_file(frag_db, "CAVITY-DEMO-FRAGMENTS")
            recovery_payload = recovered.to_dict()
            expected_digests = {c: v.state_digest for c, v in report.cavities.items()}
            recovery_ok = (
                recovered.fragments_complete
                and recovered.accepted_rows == len(scenario.readings)
                and recovered.rebuilt_digests == expected_digests
            )

        receipt_credential_ok = bool(report.report_digest) and (
            report.receipt_id is not None if args.db else True
        )
        guarantees = {
            "mixed_equals_per_cavity_whole_batch": bool(report.equivalence_passed),
            "order_invariance": bool(report.order_invariance_verified),
            "dry_wash_masked": report.counts.get("masked", 0) == len(scenario.masked_readings),
            "cross_batch_duplicates_generated": len(scenario.duplicate_readings) > 0,
            "out_of_order_fragment_restart_recovery": bool(recovery_ok),
            "system_ruling_with_receipt": bool(receipt_credential_ok),
        }
        all_passed = report.equivalence_passed and recovery_ok and all(guarantees.values())
        payload = {
            "project": "diecast-cavity-align",
            "feature": "family-mold multi-cavity mixed-batch arbitration",
            "seed": int(args.seed),
            "scenario": {
                "cavity_ids": list(scenario.cavity_ids),
                "accepted_readings": len(scenario.readings),
                "masked_readings": len(scenario.masked_readings),
                "duplicate_readings": len(scenario.duplicate_readings),
                "fragments": [len(f) for f in scenario.fragments],
                "submission_order": list(scenario.fragment_order),
                "alert_cavity_id": scenario.alert_cavity_id,
                "adjacency_pairs": [list(p) for p in scenario.adjacency],
            },
            "arbitration": report.to_dict(),
            "restart_reconciliation": recovery_payload,
            "guarantees": guarantees,
            "all_passed": all_passed,
        }
        return (0 if all_passed else 1), payload

    if args.command == "serve":
        engine = DiecastAlignmentEngine(db_path=args.db)
        server = create_http_server(engine, host=args.host, port=int(args.port))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            engine.close()
        return 0, {"status": "stopped"}

    return 2, {"error": f"Unsupported command: {args.command}"}


def main(argv: Sequence[str] | None = None) -> int:
    code, payload = run_cli(argv)
    if payload:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
