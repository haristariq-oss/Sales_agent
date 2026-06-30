"""
qa_pixel_server.py
-----------------------------------------------------------------
Verifies the PUBLIC pixel-only server (PixelRequestHandler):
  * GET /track/open.gif records a valid (HMAC-signed) open and returns a GIF
  * GET / and /health return 200 "ok" (funnel reachability check)
  * EVERY dashboard / API path returns 404 (the whole point of Approach A:
    send-all / prompt-edit / upload are NOT reachable from the funnel)
Fully offline (isolated data dir). Prints "RESULT: N/N checks passed".
"""
import os, sys, json, time, threading, tempfile, urllib.request, urllib.error
from http.server import ThreadingHTTPServer

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)
import paths  # noqa: E402
paths.DATA_DIR = tempfile.mkdtemp(prefix="qa_pixel_")

import tracking      # noqa: E402
import approval_ui   # noqa: E402

_checks = []
def check(d, c): _checks.append((d, bool(c)))

srv = ThreadingHTTPServer(("127.0.0.1", 0), approval_ui.PixelRequestHandler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.3)
base = f"http://127.0.0.1:{port}"

def get(path):
    try:
        with urllib.request.urlopen(base + path, timeout=8) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)
    except Exception as e:
        return "EXC:" + type(e).__name__, str(e).encode(), {}

# ---- 1. valid tracked open is recorded + returns a GIF ----
# Mint a real tracked record the same way a send does, then sign its tid.
rec = tracking._build_record(None, "lead@example.com", "Lead", "hi", "campaign")
with tracking._LOCK:
    data = tracking._load()
    data[rec["tid"]] = rec
    tracking._save(data)
tid, sig = rec["tid"], rec["sig"]

st, body, hdrs = get("/track/open.gif?t=%s&s=%s" % (tid, sig))
check("GET /track/open.gif -> 200", st == 200)
check("pixel response is a GIF", hdrs.get("Content-Type") == "image/gif" and body[:3] == b"GIF")
check("pixel is uncached", "no-store" in (hdrs.get("Cache-Control") or ""))
check("valid open was recorded", tracking.open_stats().get("total_opens", 0) >= 1)

# A forged signature must NOT record an open.
before = tracking.open_stats().get("total_opens", 0)
get("/track/open.gif?t=%s&s=deadbeef" % tid)
check("forged signature does NOT record an open", tracking.open_stats().get("total_opens", 0) == before)

# ---- 2. health / root reachable (funnel check) ----
st, body, _ = get("/")
check("GET / -> 200 ok", st == 200 and body == b"ok")
st, body, _ = get("/health")
check("GET /health -> 200 ok", st == 200 and body == b"ok")

# ---- 3. EVERY sensitive path must be 404 on the pixel server ----
SENSITIVE = ["/api/apollo/send-all", "/api/apollo/contacts", "/api/apollo/prompt",
             "/api/campaign/upload", "/api/campaign/generate", "/api/items",
             "/api/stats", "/api/opens", "/api/hubspot/sync", "/api/analytics",
             "/api/marketing/apollo-campaign", "/track/", "/track/open",
             "/../etc/passwd", "/index.html"]
for p in SENSITIVE:
    st, _, _ = get(p)
    check(f"pixel server 404s {p}", st == 404)

# ---- 4. POST is refused ----
def post(path):
    req = urllib.request.Request(base + path, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return "EXC:" + type(e).__name__
check("POST /api/apollo/send-all -> 404 on pixel server", post("/api/apollo/send-all") == 404)

srv.shutdown()
passed = sum(1 for _, ok in _checks if ok)
for d, ok in _checks:
    if not ok:
        print("  FAIL:", d)
print(f"RESULT: {passed}/{len(_checks)} checks passed")
sys.exit(0 if passed == len(_checks) else 1)
