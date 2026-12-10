"""Ensure the src-layout package is importable when pytest is launched from the repo root.

The project is zero-third-party-dependency and documented to run with
``PYTHONPATH=src`` (or via the ``[tool.pytest.ini_options] pythonpath`` setting).
This conftest makes ``pytest`` work even on runners that ignore that option.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
