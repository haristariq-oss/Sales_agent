#!/usr/bin/env python
"""DriverBook entry point.

Run from the repo root:

    python run.py

Adds src/ to the import path, then starts the live polling loop + web dashboard
(src/main.py). All data/config/log files resolve via src/paths.py regardless of
where this is launched from.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from main import main  # noqa: E402  (path set above)

if __name__ == "__main__":
    main()
