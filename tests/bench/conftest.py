"""The bench modules import each other by plain name, the way the worker runs them."""

import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parents[2] / "bench" / "convert"
if str(BENCH) not in sys.path:
    sys.path.insert(0, str(BENCH))
