"""Top-level convenience module for family-mold multi-cavity mixing arbitration.

Thin alias over :mod:`diecast_cavity_align.cavity_mix_arbiter` so callers can
import the capability by the business-domain name used in the task statement.
"""

from __future__ import annotations

from diecast_cavity_align.cavity_mix_arbiter import *  # noqa: F401,F403
from diecast_cavity_align.cavity_mix_arbiter import (  # noqa: F401
    CavityMixArbiter as FamilyMoldMixer,
    CavityMixArbiter as FamilyMoldMixArbiter,
    CavityMixArbiter as FamilyMoldMixArbitrator,
    CavityMixArbiter as MultiCavityAligner,
    CavityMixArbiter as CavityBatchArbitrator,
    MixArbitrationReport as FamilyMixReport,
    ReconciliationReport as FamilyReconciliationReport,
    generate_family_scenario as generate_family_mold_scenario,
    run_cavity_fault_replay as run_family_mold_replay,
)
