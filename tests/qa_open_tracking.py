"""
qa_open_tracking.py
-----------------------------------------------------------------
Smoke test for the email open-tracking feature (src/tracking.py + the
tracked_send injection). Fully offline — no Gmail / network / API calls.

Run:  python tests/qa_open_tracking.py
Prints "RESULT: N/N checks passed".
"""
import os
import re
import sys
import json
import tempfile

# Point at THIS repo's src/ (not a sibling tree).
SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)

import paths      # noqa: E402
import config     # noqa: E402
import tracking   # noqa: E402

# ── Isolate all state in a throwaway temp dir ───────────────────────────────
_TMP = tempfile.mkdtemp(prefix="qa_opens_")
paths.DATA_DIR = _TMP                       # paths.data() reads this at call time
config.TRACKING_SECRET = "qa-secret-1234567890"
config.TRACKING_BASE_URL = "https://example.test"
config.EMAIL_TRACKING_ENABLED = True
tracking._SECRET_CACHE = None               # force re-read of the test secret

_checks = []
def check(desc, cond):
    _checks.append((desc, bool(cond)))


class FakeGmail:
    """Captures the exact args tracked_send forwards to Gmail."""
    def __init__(self, ret=True):
        self.ret = ret
        self.calls = []
        self.last_html = None
        self.last_body = None
        self.last_to = None

    def send_new_email(self, to_email, subject, body_text, html_body=None, attachments=None):
        self.last_to = to_email
        self.last_body = body_text
        self.last_html = html_body
        self.calls.append((to_email, subject, body_text, html_body))
        return self.ret


# ── 1. tracked_send injects a pixel + persists a record on success ──────────
g = FakeGmail(ret=True)
ok = tracking.tracked_send(g, "lead@acme.com", "Quick question",
                           "Hello there\nSecond line",
                           contact_id="lead@acme.com", name="Lead Person", kind="campaign")
check("tracked_send returns True on success", ok is True)
check("html_body was injected (multipart/alternative path)", bool(g.last_html))
check("plain body passed through unchanged", g.last_body == "Hello there\nSecond line")
check("html contains the body text", g.last_html and "Hello there" in g.last_html)
check("html contains the tracking pixel endpoint", g.last_html and "/track/open.gif?t=" in g.last_html)
check("pixel uses configured TRACKING_BASE_URL", g.last_html and "https://example.test/track/open.gif" in g.last_html)

# Note: the '&' between params is HTML-escaped to '&amp;' in the <img> tag
# (correct HTML — clients decode it back to '&' when fetching), so extract
# each param independently rather than matching a literal '&'.
tid_m = re.search(r"[?;]t=([0-9a-f]{8,})", g.last_html or "")
sig_m = re.search(r";s=([0-9a-f]{8,})", g.last_html or "")
check("pixel url has t= and s= params", bool(tid_m) and bool(sig_m))
tid = tid_m.group(1) if tid_m else ""
sig = sig_m.group(1) if sig_m else ""

store_path = tracking._store_path()
check("opens store file created", os.path.exists(store_path))
store = json.load(open(store_path, encoding="utf-8")) if os.path.exists(store_path) else {}
check("one record persisted, open_count starts at 0",
      len(store) == 1 and store.get(tid, {}).get("open_count") == 0)

# ── 2. HMAC verification ────────────────────────────────────────────────────
check("verify() accepts a genuine (tid, sig)", tracking.verify(tid, sig) is True)
check("verify() rejects a tampered signature", tracking.verify(tid, "deadbeef") is False)
check("verify() rejects a tampered tid", tracking.verify(tid + "00", sig) is False)
check("verify() rejects empty input", tracking.verify("", "") is False)

# ── 3. record_open increments + timestamps ──────────────────────────────────
r1 = tracking.record_open(tid, sig)
check("record_open returns True on the FIRST open", r1 is True)
r2 = tracking.record_open(tid, sig)
check("record_open returns False on a REPEAT open (count-once)", r2 is False)
r3 = tracking.record_open(tid, sig)
check("record_open keeps returning False on further repeats", r3 is False)
store = json.load(open(store_path, encoding="utf-8"))
rec = store.get(tid, {})
check("open_count stays 1 after repeated opens (count-once)", rec.get("open_count") == 1)
check("first_opened_at set", bool(rec.get("first_opened_at")))
check("last_opened_at set", bool(rec.get("last_opened_at")))

# tampered sig records nothing
before = json.load(open(store_path, encoding="utf-8")).get(tid, {}).get("open_count")
tracking.record_open(tid, "deadbeef")
after = json.load(open(store_path, encoding="utf-8")).get(tid, {}).get("open_count")
check("tampered open is NOT recorded", before == after == 1)

# valid signature but unknown tid -> ignored (we only count ids we issued)
unknown = "ffffffffffffffffffffffffffffffff"
check("valid sig + unknown tid is ignored",
      tracking.record_open(unknown, tracking._sign(unknown)) is False)

# ── 4. stats + list ─────────────────────────────────────────────────────────
stats = tracking.open_stats()
check("stats.tracked_sent == 1", stats["tracked_sent"] == 1)
check("stats.total_opens == 1 (count-once)", stats["total_opens"] == 1)
check("stats.emails_opened == 1", stats["emails_opened"] == 1)
check("stats.open_rate == 100.0", stats["open_rate"] == 100.0)

opened = tracking.list_opens()
check("list_opens returns the opened email", len(opened) == 1 and opened[0]["email"] == "lead@acme.com")
check("list_opens carries open_count == 1", bool(opened) and opened[0]["open_count"] == 1)

# ── 5. disabled mode = plain send, no pixel, no new record ──────────────────
config.EMAIL_TRACKING_ENABLED = False
g2 = FakeGmail(ret=True)
ok2 = tracking.tracked_send(g2, "x@y.com", "S", "Body", contact_id="x@y.com", kind="campaign")
check("disabled: send still succeeds", ok2 is True)
check("disabled: NO html_body (identical to old plain send)", g2.last_html is None)
check("disabled: no new record written", len(json.load(open(store_path, encoding="utf-8"))) == 1)
config.EMAIL_TRACKING_ENABLED = True

# ── 6. failed send writes NO orphan record ──────────────────────────────────
g3 = FakeGmail(ret=False)
ok3 = tracking.tracked_send(g3, "fail@y.com", "S", "Body", contact_id="fail@y.com", kind="campaign")
check("failed send returns False", ok3 is False)
check("failed send leaves NO orphan record", len(json.load(open(store_path, encoding="utf-8"))) == 1)

# ── 7. transparent GIF is a real 1x1 gif ────────────────────────────────────
check("TRANSPARENT_GIF starts with GIF8 magic", tracking.TRANSPARENT_GIF[:4] == b"GIF8")

# ── Report ──────────────────────────────────────────────────────────────────
passed = sum(1 for _, ok in _checks if ok)
total = len(_checks)
for desc, ok in _checks:
    if not ok:
        print(f"  FAIL: {desc}")
print(f"RESULT: {passed}/{total} checks passed")
sys.exit(0 if passed == total else 1)
