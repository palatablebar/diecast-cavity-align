"""Deterministic synthetic family-mold (家庭模) multi-cavity scenario generator.

The generator reproduces the shop-floor failure mode described by the task:

* several product cavities share one family mold but run different spray rhythms
  (per-cavity sampling cadence and spray modulation periods);
* adjacent cavities exchange heat through the common steel -> strongly correlated
  thermal traces (邻腔热流互串);
* one cavity receives a real cold-shut cooling deficit while the naive pooled
  cross-cavity gate would mis-classify zones;
* dry cycles (干打) and die-wash filling (洗模填充) rows are interspersed;
* selected accepted samples are duplicated for cross-batch repeat sampling;
* the logical batch can be cut into out-of-order transport fragments.

Everything is seed-deterministic and uses only the standard library.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Sequence

from diecast_cavity_align.shot_cycle_loader.models import (
    CavityReading,
    CavityRole,
    ShotFlags,
)

BASE_TS_MS = 1_700_000_000_000
# Per-cavity spray/acquisition cadence (ms) — deliberately different.
DEFAULT_CADENCE_MS = (420, 560, 380, 640, 470, 600)
# Adjacent-cavity heat-coupling gains (shared latent thermal drift).
DEFAULT_COUPLING_GAIN = (0.25, 0.95, 0.95, 0.30, 0.20, 0.15)
# Base flux/temp offsets per cavity (different part geometry / spray layout).
DEFAULT_BASE_FLUX = (190.0, 183.0, 178.0, 188.0, 186.0, 181.0)
DEFAULT_BASE_TEMP = (241.0, 233.0, 228.0, 238.0, 236.0, 231.0)

ZONE_SUFFIXES = (
    ("gate", CavityRole.GATE_RUNNER, 6.0, 4.0, 2.2),
    ("wall", CavityRole.FIXED_HALF, 0.0, 0.0, 0.0),
    ("core", CavityRole.MOVING_HALF, -4.5, -5.0, -1.6),
)


@dataclass
class FamilyScenario:
    """Complete deterministic family-mold workload and its expected annotations."""

    seed: int
    cavity_ids: tuple[str, ...]
    readings: list[CavityReading]
    per_cavity: dict[str, list[CavityReading]] = field(default_factory=dict)
    masked_readings: list[CavityReading] = field(default_factory=list)
    duplicate_readings: list[CavityReading] = field(default_factory=list)
    fragments: list[list[CavityReading]] = field(default_factory=list)
    fragment_order: tuple[int, ...] = ()
    alert_cavity_id: str | None = None
    adjacency: tuple[tuple[str, str], ...] = ()

    def all_including_duplicates(self) -> list[CavityReading]:
        return list(self.readings) + list(self.duplicate_readings)


def natural_order_key(cavity_id: str) -> tuple[int, str]:
    """Sort ``cavity-2`` before ``cavity-10`` while remaining stable for codes."""
    digits = "".join(ch for ch in str(cavity_id) if ch.isdigit())
    return (int(digits) if digits else 1 << 30, str(cavity_id))


def build_adjacency(cavity_ids: Sequence[str]) -> tuple[tuple[str, str], ...]:
    ordered = sorted(cavity_ids, key=natural_order_key)
    return tuple((ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1))


def generate_family_scenario(
    *,
    cavity_count: int = 4,
    shots_per_cavity: int = 24,
    seed: int = 2611,
    base_ts_ms: int = BASE_TS_MS,
    cross_talk_strength: float = 1.0,
    inject_coldshut: bool = True,
    include_masked: bool = True,
    include_duplicates: bool = True,
    fragment_count: int = 4,
    shard_count: int = 4,
) -> FamilyScenario:
    """Generate a mixed family-mold workload with all contamination scenarios."""
    rng = random.Random(seed)
    cavity_ids = tuple(f"cavity-{i + 1}" for i in range(max(1, int(cavity_count))))
    cadences = tuple(
        DEFAULT_CADENCE_MS[i % len(DEFAULT_CADENCE_MS)] for i in range(len(cavity_ids))
    )
    coupling = tuple(
        DEFAULT_COUPLING_GAIN[i % len(DEFAULT_COUPLING_GAIN)] * float(cross_talk_strength)
        for i in range(len(cavity_ids))
    )
    base_flux = tuple(DEFAULT_BASE_FLUX[i % len(DEFAULT_BASE_FLUX)] for i in range(len(cavity_ids)))
    base_temp = tuple(DEFAULT_BASE_TEMP[i % len(DEFAULT_BASE_TEMP)] for i in range(len(cavity_ids)))
    adjacency = build_adjacency(cavity_ids)
    alert_index = min(2, len(cavity_ids) - 1) if inject_coldshut else -1
    alert_cavity = cavity_ids[alert_index] if alert_index >= 0 else None

    # Shared latent heat-drift signal exchanged between adjacent cavities.
    shared_signal = [
        13.0 * math.sin(k * 0.31 + seed % 7) + 5.0 * math.sin(k * 0.11) + rng.uniform(-2.2, 2.2)
        for k in range(shots_per_cavity)
    ]

    readings: list[CavityReading] = []
    masked: list[CavityReading] = []
    per_cavity: dict[str, list[CavityReading]] = {cid: [] for cid in cavity_ids}
    shards = tuple(f"shard-{chr(ord('a') + i)}" for i in range(shard_count))

    for ci, cid in enumerate(cavity_ids):
        ts_cursor = base_ts_ms + ci * 1_375  # cavities start their streams at slightly different phases
        spray_period = (9 + ci * 3)  # spray rhythm modulation period in shots
        for k in range(shots_per_cavity):
            cadence_jitter = rng.randint(-18, 18)
            event_ts = ts_cursor + k * (cadences[ci] + cadence_jitter)
            shot_id = f"{cid}-shot-{k:04d}"
            # Spray cooling rhythm: periodic thermal dips unique to this cavity.
            spray_phase = math.sin((k % spray_period) / spray_period * 2.0 * math.pi)
            spray_dip = -4.5 * max(0.0, spray_phase) * (0.6 + 0.4 * (ci % 2))
            cross = coupling[ci] * shared_signal[k]
            cold_bias = 0.0
            cold_temp_bias = 0.0
            if alert_index >= 0 and ci == alert_index and k >= shots_per_cavity - 6:
                # Real cold-shut deficit concentrated in the final six shots.
                progress = (k - (shots_per_cavity - 6)) / 5.0
                cold_bias = -48.0 - 10.0 * progress
                cold_temp_bias = -24.0 - 8.0 * progress
                cross += rng.uniform(-3.0, 3.0)

            for zi, (suffix, role, flux_off, temp_off, flow_base) in enumerate(ZONE_SUFFIXES):
                zone_id = f"zone-{cid}-{suffix}"
                channel_id = f"tc-{zi + 1:02d}"
                shard_id = shards[(k * 3 + ci + zi) % len(shards)]
                flux = (
                    base_flux[ci]
                    + flux_off
                    + cross
                    + spray_dip
                    + cold_bias
                    + rng.uniform(-5.5, 5.5)
                    # Cavity-specific intrinsic modulation (distinct spray layout),
                    # so it does not masquerade as shared adjacent-cavity coupling.
                    + math.sin(k * (0.23 + 0.045 * ci) + ci * 1.7) * 1.75
                )
                temp = (
                    base_temp[ci]
                    + temp_off
                    + 0.55 * cross
                    + 1.6 * spray_dip
                    + cold_temp_bias
                    + rng.uniform(-3.5, 3.5)
                )
                flow = max(
                    5.0,
                    18.0 + flow_base + ci * 0.6
                    + rng.uniform(-1.2, 1.2)
                    + (2.0 if cold_bias < -20 else 0.0),
                )
                reading = CavityReading(
                    shot_id=shot_id,
                    event_ts_ms=int(event_ts + zi * 7),
                    ingest_ts_ms=int(event_ts + rng.randint(5, 90)),
                    shard_id=shard_id,
                    zone_id=zone_id,
                    channel_id=channel_id,
                    cavity_role=role,
                    flux_kw_m2=round(flux, 6),
                    mold_temp_c=round(temp, 6),
                    coolant_flow_lpm=round(flow, 4),
                    flag=ShotFlags.NORMAL,
                    rule_version="v1",
                    cavity_id=cid,
                )
                readings.append(reading)
                per_cavity[cid].append(reading)

            if include_masked and k % 6 == 0:
                flag = ShotFlags.DRY_CYCLE if k % 12 == 0 else ShotFlags.DIE_WASH
                zone_id = f"zone-{cid}-gate"
                pad = CavityReading(
                    shot_id=f"{cid}-pad-{k:04d}",
                    event_ts_ms=int(event_ts + 40),
                    ingest_ts_ms=int(event_ts + 90),
                    shard_id=shards[(k + ci) % len(shards)],
                    zone_id=zone_id,
                    channel_id="tc-pad",
                    cavity_role=CavityRole.GATE_RUNNER,
                    flux_kw_m2=-999.0 if flag == ShotFlags.DRY_CYCLE else 412.0,
                    mold_temp_c=108.0 if flag == ShotFlags.DRY_CYCLE else 121.0,
                    coolant_flow_lpm=0.0,
                    flag=flag,
                    rule_version="v1",
                    cavity_id=cid,
                )
                masked.append(pad)

    readings.sort(key=lambda r: r.canonical_key())
    masked.sort(key=lambda r: r.canonical_key())

    duplicates: list[CavityReading] = []
    if include_duplicates:
        # Cross-batch repeat samples: exact copies of deterministic accepted rows.
        dup_pool = [r for r in readings if r.channel_id == "tc-01"]
        dup_rng = random.Random(seed + 777)
        for r in dup_rng.sample(dup_pool, min(10, len(dup_pool))):
            duplicates.append(
                CavityReading(
                    shot_id=r.shot_id,
                    event_ts_ms=r.event_ts_ms,
                    ingest_ts_ms=r.ingest_ts_ms + 1000,
                    shard_id=f"shard-dup-{r.shard_id[-4:]}",
                    zone_id=r.zone_id,
                    channel_id=r.channel_id,
                    cavity_role=r.cavity_role,
                    flux_kw_m2=r.flux_kw_m2,
                    mold_temp_c=r.mold_temp_c,
                    coolant_flow_lpm=r.coolant_flow_lpm,
                    flag=ShotFlags.NORMAL,
                    rule_version=r.rule_version,
                    cavity_id=r.cavity_id,
                )
            )

    fragments = _build_fragments(readings, masked, fragment_count, seed + 31)
    order_rng = random.Random(seed + 991)
    fragment_order = tuple(range(len(fragments)))
    shuffled_order = list(fragment_order)
    order_rng.shuffle(shuffled_order)

    return FamilyScenario(
        seed=seed,
        cavity_ids=cavity_ids,
        readings=readings,
        per_cavity=per_cavity,
        masked_readings=masked,
        duplicate_readings=duplicates,
        fragments=fragments,
        fragment_order=tuple(shuffled_order),
        alert_cavity_id=alert_cavity,
        adjacency=adjacency,
    )


def _build_fragments(
    readings: list[CavityReading],
    masked: list[CavityReading],
    fragment_count: int,
    seed: int,
) -> list[list[CavityReading]]:
    """Cut the canonical mixed stream into uneven fragments with masked rows attached."""
    rng = random.Random(seed)
    all_rows = list(readings) + list(masked)
    rng.shuffle(all_rows)
    n = max(1, int(fragment_count))
    # Uneven but deterministic cut sizes.
    cuts = sorted(rng.sample(range(1, len(all_rows)), min(n - 1, len(all_rows) - 1))) if n > 1 else []
    bounds = [0, *cuts, len(all_rows)]
    fragments: list[list[CavityReading]] = []
    for i in range(n):
        chunk = all_rows[bounds[i] : bounds[i + 1]]
        fragments.append(sorted(chunk, key=lambda r: r.canonical_key()))
    return [f for f in fragments if f]
