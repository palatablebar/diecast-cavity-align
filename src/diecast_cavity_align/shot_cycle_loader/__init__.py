"""Shot cycle loader public facade for high-pressure die-casting cavity telemetry."""

from .models import (
    CavityReading,
    CavityRole,
    LoadedShotBatch,
    ShotFlags,
    ShotLoaderConfig,
    WatermarkWindow,
)
from .service import (
    ShotCycleLoader,
    extract_cavity_id,
    normalize_cavity_id,
)

__all__ = [
    "CavityReading",
    "CavityRole",
    "LoadedShotBatch",
    "ShotCycleLoader",
    "ShotFlags",
    "ShotLoaderConfig",
    "WatermarkWindow",
    "extract_cavity_id",
    "normalize_cavity_id",
]
