"""Pytest bootstrap for the src/ layout when PYTHONPATH is not exported.

The README documents ``PYTHONPATH=src python3 -m unittest discover``; this
conftest additionally lets ``pytest`` started from the repository root import
``clinical_trial_rag`` from ``src/`` without an editable install.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
