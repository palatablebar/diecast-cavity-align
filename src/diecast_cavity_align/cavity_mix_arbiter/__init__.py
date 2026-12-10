"""Family-mold multi-cavity mixed-batch arbitration public facade.

Public entry points:

* :class:`CavityMixArbiter` — per-cavity valve/cold-shut kernel, packing ruling,
  equivalence proof, durable ledger and reconciliation.
* :class:`CavitySampleLedger` — content-addressed SQLite sample/fragment/receipt store.
* :func:`generate_family_scenario` — deterministic multi-cavity adversarial workload.
* :func:`run_cavity_fault_replay` — seven-guarantee end-to-end audit.
* :func:`benchmark_cavity_vs_single` — time/memory non-regression comparison.
"""

from __future__ import annotations

from .ledger import CavitySampleLedger, sample_content_key, sample_identity_key
from .models import (
    POLICY_VERSION,
    ArbitrationDecisionRecord,
    ArbiterConfig,
    CavityColdShutStatus,
    CavityColdShutVerdict,
    CavityControlVerdict,
    CavityEquivalence,
    CrossTalkMetrics,
    LedgerDisposition,
    MixArbitrationReport,
    MixDecisionMode,
    PackingPreference,
    ReconciliationReport,
    RhythmProfile,
)
from .perf import CavityPerfReport, PerfSideResult, benchmark_cavity_vs_single
from .replay import CavityReplayAuditReport, CavityReplayCheck, run_cavity_fault_replay
from .scenario import (
    FamilyScenario,
    build_adjacency,
    generate_family_scenario,
    natural_order_key,
)
from .service import CavityMixArbiter, arbitrate_mixed_batch

# Descriptive aliases for integrators / alternative reference naming.
CavityMixArbitrator = CavityMixArbiter
FamilyMoldMixArbiter = CavityMixArbiter
FamilyMoldArbitrator = CavityMixArbiter
FamilyMoldMixer = CavityMixArbiter
MultiCavityAligner = CavityMixArbiter
MultiCavityArbiter = CavityMixArbiter
CavityBatchArbitrator = CavityMixArbiter
MixedBatchArbiter = CavityMixArbiter

__all__ = [
    # core service
    "CavityMixArbiter",
    "arbitrate_mixed_batch",
    "CavityMixArbitrator",
    "FamilyMoldMixArbiter",
    "FamilyMoldArbitrator",
    "FamilyMoldMixer",
    "MultiCavityAligner",
    "MultiCavityArbiter",
    "CavityBatchArbitrator",
    "MixedBatchArbiter",
    # ledger
    "CavitySampleLedger",
    "sample_identity_key",
    "sample_content_key",
    # contracts
    "ArbiterConfig",
    "ArbitrationDecisionRecord",
    "CrossTalkMetrics",
    "RhythmProfile",
    "CavityControlVerdict",
    "CavityColdShutVerdict",
    "CavityColdShutStatus",
    "CavityEquivalence",
    "MixArbitrationReport",
    "MixDecisionMode",
    "PackingPreference",
    "ReconciliationReport",
    "LedgerDisposition",
    "POLICY_VERSION",
    # scenario / replay / perf
    "FamilyScenario",
    "generate_family_scenario",
    "build_adjacency",
    "natural_order_key",
    "CavityReplayAuditReport",
    "CavityReplayCheck",
    "run_cavity_fault_replay",
    "CavityPerfReport",
    "PerfSideResult",
    "benchmark_cavity_vs_single",
]
