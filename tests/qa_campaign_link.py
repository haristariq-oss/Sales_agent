"""
qa_campaign_link.py
-----------------------------------------------------------------
Smoke test for campaign_builder.add_link (nested same-domain crawler).
Offline — requests + GPT-4o are mocked, state in a temp dir.
Prints "RESULT: N/N checks passed".
"""
import os
import sys
import types
import tempfile

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)
import paths  # noqa: E402
paths.DATA_DIR = tempfile.mkdtemp(prefix="qa_cblink_")

import campaign_builder as cb  # noqa: E402

_checks = []
def check(d, c): _checks.append((d, bool(c)))

# ---- mock GPT-4o (proof points + generation) ----
def _fake_create(model=None, messages=None, **kw):
    s = (messages[0]["content"] if messages else "").lower()
    c = ('{"proof_points": ["Sells rockets", "Founded 2020, 50 staff", "Pricing from $99/mo"], "keywords": ["rockets","pricing"]}'
         if "extract sales-outreach material" in s
         else '{"subject": "Hi {company}", "body": "Hi {first_name},\\nrockets.\\nTeam"}')
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=c))])
cb.openai = types.SimpleNamespace(api_key="", chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=_fake_create)))

# ---- mock requests.get (canned site) + record what was fetched ----
# Stub DNS so the SSRF guard treats the fake test hosts as a normal public IP
# (no real network); the guard itself is tested separately in qa_campaign_ssrf.py.
cb._host_ips = lambda host: ["93.184.216.34"]
fetched = []
class FakeResp:
    def __init__(self, text, status=200, ctype="text/html; charset=utf-8"):
        self.text = text; self.status_code = status; self.headers = {"Content-Type": ctype}
def fake_get(url, headers=None, timeout=None, allow_redirects=True, **kwargs):
    fetched.append(url)
    u = url.split("#")[0].rstrip("/")
    if u == "https://example.test":
        return FakeResp('<html><body><h1>Acme</h1><p>We sell rockets.</p>'
                        '<a href="/about">About</a> <a href="/pricing">Pricing</a> '
                        '<a href="https://twitter.com/acme">tw</a> '
                        '<a href="#contact">Contact</a> <a href="mailto:a@b.com">mail</a> '
                        '<a href="/logo.png">img</a></body></html>')
    if u.endswith("/about"):
        return FakeResp('<html><body><p>About: founded 2020, 50 staff.</p></body></html>')
    if u.endswith("/pricing"):
        return FakeResp('<html><body><p>Pricing: starts at $99/mo.</p></body></html>')
    if "twitter.com" in u:
        return FakeResp('<html><body>EXTERNAL — SHOULD NOT BE FETCHED</body></html>')
    return FakeResp("", 404)
cb.requests = types.SimpleNamespace(get=fake_get)

# ---- 1. crawl a seed link ----
res = cb.add_link("https://example.test/")
check("add_link ok (no error)", "error" not in res)
check("crawled seed + same-domain pages (>=3)", res.get("pages_crawled", 0) >= 3)
check("proof points extracted", len(res.get("proof_points", [])) >= 1)
check("external link NOT fetched (twitter skipped)", not any("twitter.com" in u for u in fetched))
check("mailto / image / fragment not fetched", not any(("mailto" in u or "logo.png" in u or "#" in u) for u in fetched))
check("fetched the internal /about and /pricing", any("/about" in u for u in fetched) and any("/pricing" in u for u in fetched))

# ---- 2. stored as a link source ----
st = cb.get_state()
links = [d for d in st["documents"] if d.get("type") == "link"]
check("stored as a link-type document", len(links) == 1)
check("link record has url + pages count", links and links[0].get("url") == "https://example.test/" and links[0].get("pages") >= 3)

# ---- 3. feeds generation ----
gen = cb.generate()
check("link proof points feed generation", "error" not in gen and gen.get("body"))

# ---- 4. delete works (no file on disk for links) ----
ok = cb.delete_document("example.test")
check("delete link entry works", ok is True and not [d for d in cb.get_state()["documents"] if d.get("type") == "link"])

# ---- 5. error cases ----
check("empty url -> error", "error" in cb.add_link(""))
cb.requests = types.SimpleNamespace(get=lambda *a, **k: FakeResp("", 404))
check("unreachable url -> error", "error" in cb.add_link("https://nope.test/"))

passed = sum(1 for _, ok in _checks if ok)
for d, ok in _checks:
    if not ok:
        print("  FAIL:", d)
print(f"RESULT: {passed}/{len(_checks)} checks passed")
sys.exit(0 if passed == len(_checks) else 1)
