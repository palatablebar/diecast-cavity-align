"""Multi-cavity time/peak-memory comparison against the original single-cavity baseline.

The baseline is the repository's existing ``CavityReplayBench.benchmark_streaming``
single-cavity streaming pipeline (loader -> quantized reducer -> gradient
scheduler -> cold-shut gate with persistent accumulators across chunks). The
multi-cavity side runs the same per-sample kernel work with one independent
persistent reducer/scheduler per cavity (the cavity-routed production topology).
The check is O(N) with O(total cooling-zone) accumulator state and must not
regress beyond deterministic ratio bounds.
"""

from __future__ import annotations

import time
import tracemalloc
from dataclasses import dataclass
from typing import Any

from diecast_cavity_align.coldshut_drift_gate import ColdShutDriftGate, DriftGateConfig
from diecast_cavity_align.cooling_grad_sched import CoolingGradientScheduler, CoolingLoopRule
from diecast_cavity_align.die_zone_reducer import DieZoneReducer
from diecast_cavity_align.cavity_replay_bench import CavityReplayBench
from diecast_cavity_align.shot_cycle_loader import ShotCycleLoader, WatermarkWindow

from .scenario import generate_family_scenario

# Generous non-regression ceilings for K cavities with K times the cooling loops
# of the single-cavity topology; the K=1 same-topology ratio is asserted tighter
# in the unit suite.
TIME_RATIO_LIMIT = 3.0
MEMORY_RATIO_LIMIT = 2.35


@dataclass(frozen=True)
class PerfSideResult:
    label: str
    item_count: int
    batch_count: int
    elapsed_ms: float
    peak_memory_kb: float
    throughput_items_per_sec: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "item_count": self.item_count,
            "batch_count": self.batch_count,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "peak_memory_kb": round(self.peak_memory_kb, 2),
            "throughput_items_per_sec": round(self.throughput_items_per_sec, 1),
        }


@dataclass(frozen=True)
class CavityPerfReport:
    items: int
    cavity_count: int
    batch_size: int
    single_cavity: PerfSideResult
    multi_cavity: PerfSideResult
    time_ratio: float
    memory_ratio: float
    time_non_regressed: bool
    memory_non_regressed: bool
    non_regressed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": self.items,
            "cavity_count": self.cavity_count,
            "batch_size": self.batch_size,
            "single_cavity_baseline": self.single_cavity.to_dict(),
            "multi_cavity": self.multi_cavity.to_dict(),
            "time_ratio_multi_vs_single": round(self.time_ratio, 4),
            "memory_ratio_multi_vs_single": round(self.memory_ratio, 4),
            "time_ratio_limit": TIME_RATIO_LIMIT,
            "memory_ratio_limit": MEMORY_RATIO_LIMIT,
            "time_non_regressed": self.time_non_regressed,
            "memory_non_regressed": self.memory_non_regressed,
            "non_regressed": self.non_regressed,
        }


def _measure_multi(
    *, items: int, cavity_count: int, batch_size: int, seed: int
) -> PerfSideResult:
    # Each family shot emits one reading per zone suffix (3) per cavity; size the
    # workload so the total number of telemetry readings matches the baseline.
    zone_points_per_shot = 3
    shots_per_cavity = max(2, round(items / max(1, cavity_count * zone_points_per_shot)))
    scenario = generate_family_scenario(
        cavity_count=cavity_count,
        shots_per_cavity=shots_per_cavity,
        seed=seed,
        cross_talk_strength=0.0,
        inject_coldshut=False,
        include_masked=False,
        include_duplicates=False,
        fragment_count=1,
    )
    readings = scenario.readings
    batch_size = max(1, int(batch_size))

    loader = ShotCycleLoader()
    rule = CoolingLoopRule(rule_version="v1")
    gate_config = DriftGateConfig(rule_version="v1", target_flux_kw_m2=185.0, target_temp_c=235.0)
    # One persistent kernel bundle per cavity — the cavity-routed topology.
    reducers: dict[str, DieZoneReducer] = {}
    schedulers: dict[str, CoolingGradientScheduler] = {}
    gate = ColdShutDriftGate(gate_config)

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()

    t0 = time.perf_counter()
    batch_idx = 0
    processed = 0
    while processed < len(readings):
        chunk = readings[processed : processed + batch_size]
        wm = max(r.event_ts_ms for r in chunk)
        loaded = loader.load_batch(
            chunk, WatermarkWindow(wm, active_rule_version="v1"), f"cavity-perf-{batch_idx}"
        )
        groups: dict[str, list] = {}
        for reading in loaded.accepted:
            groups.setdefault(str(reading.cavity_id), []).append(reading)
        for cid, group in groups.items():
            reducer = reducers.get(cid)
            if reducer is None:
                reducer = DieZoneReducer("v1", 185.0)
                reducers[cid] = reducer
                schedulers[cid] = CoolingGradientScheduler(rule=rule)
            summaries = reducer.ingest_readings(group)
            schedulers[cid].step_once(summaries)
            gate.evaluate_zones(summaries)
        processed += len(chunk)
        batch_idx += 1

    elapsed_ms = max((time.perf_counter() - t0) * 1000.0, 1e-3)
    _, peak_bytes = tracemalloc.get_traced_memory()
    if not was_tracing:
        tracemalloc.stop()
    return PerfSideResult(
        label=f"multi_cavity_K{cavity_count}",
        item_count=len(readings),
        batch_count=batch_idx,
        elapsed_ms=elapsed_ms,
        peak_memory_kb=peak_bytes / 1024.0,
        throughput_items_per_sec=len(readings) / (elapsed_ms / 1000.0),
    )


def benchmark_cavity_vs_single(
    *,
    items: int = 600,
    cavity_count: int = 4,
    batch_size: int = 30,
    seed: int = 2611,
) -> CavityPerfReport:
    """Run the original single-cavity baseline and the multi-cavity path back-to-back."""
    items = max(60, int(items))
    cavity_count = max(1, int(cavity_count))
    batch_size = max(1, int(batch_size))

    baseline_bench = CavityReplayBench()
    baseline = baseline_bench.benchmark_streaming(
        item_count=items, batch_size=batch_size, seed=9907
    )
    single = PerfSideResult(
        label="single_cavity_baseline",
        item_count=baseline.item_count,
        batch_count=baseline.batch_count,
        elapsed_ms=baseline.elapsed_ms,
        peak_memory_kb=baseline.peak_memory_kb,
        throughput_items_per_sec=baseline.throughput_items_per_sec,
    )
    multi = _measure_multi(
        items=items, cavity_count=cavity_count, batch_size=batch_size, seed=seed
    )
    time_ratio = multi.elapsed_ms / max(single.elapsed_ms, 1e-6)
    memory_ratio = multi.peak_memory_kb / max(single.peak_memory_kb, 1.0)
    time_ok = time_ratio <= TIME_RATIO_LIMIT
    mem_ok = memory_ratio <= MEMORY_RATIO_LIMIT
    return CavityPerfReport(
        items=items,
        cavity_count=cavity_count,
        batch_size=batch_size,
        single_cavity=single,
        multi_cavity=multi,
        time_ratio=time_ratio,
        memory_ratio=memory_ratio,
        time_non_regressed=time_ok,
        memory_non_regressed=mem_ok,
        non_regressed=time_ok and mem_ok,
    )
