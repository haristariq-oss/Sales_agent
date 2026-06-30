"""
qa_campaign_ssrf.py
-----------------------------------------------------------------
Smoke test for the SSRF guard in campaign_builder (_url_is_safe / _is_blocked_ip
/ _fetch_html). Fully offline: DNS is stubbed, requests is mocked. Verifies that
internal/private/metadata targets are blocked while public hosts pass, and that a
public seed which 30x-redirects to an internal host is blocked mid-crawl.
Prints "RESULT: N/N checks passed".
"""
import os
import sys
import types
import tempfile

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)
import paths  # noqa: E402
paths.DATA_DIR = tempfile.mkdtemp(prefix="qa_ssrf_")

import campaign_builder as cb  # noqa: E402

_checks = []
def check(d, c): _checks.append((d, bool(c)))

# ---- 1. _is_blocked_ip classification ----
BLOCKED = ["127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.9",
           "169.254.169.254", "0.0.0.0", "::1", "fe80::1", "100.64.0.1"]
PUBLIC = ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"]
for ip in BLOCKED:
    check(f"_is_blocked_ip blocks {ip}", cb._is_blocked_ip(ip) is True)
for ip in PUBLIC:
    check(f"_is_blocked_ip allows {ip}", cb._is_blocked_ip(ip) is False)
check("_is_blocked_ip blocks garbage", cb._is_blocked_ip("not-an-ip") is True)

# ---- 2. _url_is_safe with stubbed DNS ----
def stub_dns(mapping):
    cb._host_ips = lambda host: mapping.get(host, [])
stub_dns({"public.example": ["93.184.216.34"],
          "internal.example": ["10.1.2.3"],
          "meta.example": ["169.254.169.254"]})

ok, _ = cb._url_is_safe("https://public.example/path")
check("public host allowed", ok is True)
ok, _ = cb._url_is_safe("http://internal.example/")
check("private host blocked", ok is False)
ok, _ = cb._url_is_safe("https://meta.example/latest/meta-data/")
check("metadata host blocked", ok is False)
ok, _ = cb._url_is_safe("ftp://public.example/")
check("non-http scheme blocked", ok is False)
ok, _ = cb._url_is_safe("https://unresolvable.example/")
check("unresolvable host blocked", ok is False)
ok, _ = cb._url_is_safe("http://127.0.0.1:6379/")
check("literal localhost IP blocked (no DNS needed)", ok is False)

# ---- 3. _fetch_html blocks an internal target end-to-end ----
class FakeResp:
    def __init__(self, text="", status=200, ctype="text/html", loc=None):
        self.text = text; self.status_code = status
        self.headers = {"Content-Type": ctype}
        if loc: self.headers["Location"] = loc

calls = []
def fake_get(url, headers=None, timeout=None, allow_redirects=True, **kwargs):
    calls.append(url)
    if url == "https://public.example/":
        return FakeResp("<html><body>hello public</body></html>")
    # public.example/redir 302 -> internal host (the SSRF-via-redirect case)
    if url == "https://public.example/redir":
        return FakeResp(status=302, loc="http://internal.example/secret")
    if url.startswith("http://internal.example"):
        return FakeResp("<html>SECRET INTERNAL DATA — should never be fetched</html>")
    return FakeResp(status=404)
cb.requests = types.SimpleNamespace(get=fake_get)

html = cb._fetch_html("https://public.example/")
check("public page fetched", "hello public" in html)

calls.clear()
html = cb._fetch_html("http://internal.example/secret")
check("internal page returns empty (blocked)", html == "")
check("requests.get NOT called for blocked host", not any("internal.example" in u for u in calls))

# redirect from public -> internal must be blocked at the hop, not followed
calls.clear()
html = cb._fetch_html("https://public.example/redir")
check("redirect-to-internal returns empty", html == "")
check("internal redirect target NOT fetched", not any("internal.example" in u for u in calls))

# ---- 4. add_link rejects an internal seed cleanly ----
res = cb.add_link("http://internal.example/")
check("add_link blocks internal seed (error, no crash)", "error" in res)

passed = sum(1 for _, ok in _checks if ok)
for d, ok in _checks:
    if not ok:
        print("  FAIL:", d)
print(f"RESULT: {passed}/{len(_checks)} checks passed")
sys.exit(0 if passed == len(_checks) else 1)
