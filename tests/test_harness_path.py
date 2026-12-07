#!/usr/bin/env python3
"""Guard against machine-specific bridge paths in the shared test harness."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Tally, fresh_bridge, BRIDGE_SRC


t = Tally()
t.check("harness bridge source exists in this checkout", os.path.isfile(BRIDGE_SRC))
try:
    bridge, root = fresh_bridge()
except (FileNotFoundError, OSError) as exc:
    t.check("fresh_bridge imports the checked-out bridge", False, type(exc).__name__)
else:
    t.check("fresh_bridge imports the checked-out bridge", os.path.isfile(os.path.join(root, "bridge.py")))

sys.exit(t.summary())
