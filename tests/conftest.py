"""Make the integration importable and visible to Home Assistant's test instance."""

from __future__ import annotations

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


