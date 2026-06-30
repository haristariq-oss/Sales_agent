"""QA for Bug #C: Unicode prints must NOT crash on a non-UTF-8 (cp1252) stdout.
Run this with PYTHONIOENCODING=cp1252 — without the fix, importing/printing the
arrow + emoji glyphs raises UnicodeEncodeError. With main's UTF-8 reconfigure,
they survive.
"""
import sys
print("stdout encoding BEFORE import main:", sys.stdout.encoding)

import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import main   # triggers the process-wide UTF-8 reconfigure
print("stdout encoding AFTER  import main:", sys.stdout.encoding)

# The exact glyphs that crashed earlier (arrow, check, envelopes, magnifier):
print("glyph test -> → ✅ \U0001F4E8 \U0001F4E9 \U0001F50E")

# Exercise the REAL app print that crashed (enqueue_approval contains a '→').
import approval_ui
approval_ui._start_server_once = lambda: None
approval_ui._ITEMS.clear()
approval_ui.enqueue_approval({"id":"u1","sender":"a@x.com","subject":"S","body":"b"}, "draft")

# Exercise apollo_agent's logging handler (uses checkmark/arrow glyphs).
import apollo_agent
apollo_agent.log.info("logging glyph test → ✓ ✗")

print("SMOKE OK: unicode print + enqueue + logging survived a cp1252 stdout")
