"""Compatibility alias package for :mod:`diecast_cavity_align.cavity_mix_arbiter`.

Some integrations reference the arbiter under the British-spelled module name
``cavity_mix_arbitrator``; this facade re-exports the full public API.
"""

from __future__ import annotations

from diecast_cavity_align.cavity_mix_arbiter import *  # noqa: F401,F403
from diecast_cavity_align.cavity_mix_arbiter import (  # noqa: F401
    POLICY_VERSION,
    ArbitrationDecisionRecord,
    ArbiterConfig,
    CavityMixArbiter,
    CavityMixArbitrator,
    CavitySampleLedger,
    CavityControlVerdict,
    MixArbitrationReport,
    ReconciliationReport,
    generate_family_scenario,
    run_cavity_fault_replay,
    benchmark_cavity_vs_single,
)
from diecast_cavity_align.cavity_mix_arbiter import __all__ as _primary_all

__all__ = list(_primary_all)
