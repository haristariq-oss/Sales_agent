"""
simulate_open.py
-----------------------------------------------------------------
Local test helper: fetch the open-tracking pixel for the most recently
SENT tracked email, hitting the LIVE dashboard over HTTP (so it exercises
the real /track/open.gif route + handler). Use this to verify open
tracking end-to-end without a public URL / ngrok / real recipient.

Run (with `python run.py` already running in another terminal):
    python tests/simulate_open.py
    python tests/simulate_open.py http://127.0.0.1:8787   # custom host

Then refresh the dashboard Stats screen — "Email Opens" goes up by 1 and
the email appears in "Opened Emails".
"""
import os
import sys
import json
import urllib.request
import urllib.error

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)
import paths  # noqa: E402

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8787").rstrip("/")
store = paths.data("email_opens.json")

if not os.path.exists(store):
    print("No data/email_opens.json yet — send a tracked email first, then re-run.")
    sys.exit(1)

records = json.load(open(store, encoding="utf-8"))
if not records:
    print("email_opens.json is empty — send a tracked email first.")
    sys.exit(1)

# Most recently sent record.
tid, rec = max(records.items(), key=lambda kv: kv[1].get("sent_at") or "")
sig = rec.get("sig", "")
before = rec.get("open_count", 0)
url = f"{BASE}/track/open.gif?t={tid}&s={sig}"

print(f"Target email : {rec.get('email')}  (subject: {rec.get('subject')!r})")
print(f"open_count   : {before}  (before)")
print(f"Fetching pixel: {url}")

try:
    with urllib.request.urlopen(url, timeout=15) as r:
        body = r.read()
        print(f"HTTP {r.status}  content-type={r.headers.get('Content-Type')}  bytes={len(body)}")
        if not (r.status == 200 and body[:4] == b"GIF8"):
            print("!! Unexpected response — is the app running on", BASE, "?")
            sys.exit(1)
except urllib.error.URLError as e:
    print(f"!! Could not reach {BASE} — is `python run.py` running? ({e})")
    sys.exit(1)

after = json.load(open(store, encoding="utf-8"))[tid].get("open_count", 0)
print(f"open_count   : {after}  (after)")
if after == before + 1:
    print("OK - first open recorded. Refresh the dashboard Stats screen to see it.")
elif before > 0 and after == before:
    print("OK - already counted (count-once: repeat opens don't increment the count).")
else:
    print("Hmm - unexpected result; check the app console for errors.")
