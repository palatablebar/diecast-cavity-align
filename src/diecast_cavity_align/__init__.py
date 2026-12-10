"""High-pressure aluminum die-casting mold cavity thermal balance alignment package."""

from .cavity_mix_arbiter import (
    CavityMixArbiter,
    CavityMixArbitrator,
    CavitySampleLedger,
    MixArbitrationReport,
    ReconciliationReport,
    arbitrate_mixed_batch,
    run_cavity_fault_replay,
    benchmark_cavity_vs_single,
    generate_family_scenario,
)
from .engine import DiecastAlignmentEngine

__all__ = [
    "DiecastAlignmentEngine",
    "CavityMixArbiter",
    "CavityMixArbitrator",
    "CavitySampleLedger",
    "MixArbitrationReport",
    "ReconciliationReport",
    "arbitrate_mixed_batch",
    "run_cavity_fault_replay",
    "benchmark_cavity_vs_single",
    "generate_family_scenario",
]
__version__ = "1.1.0"
