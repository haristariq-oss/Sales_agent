"""QA for the new professional error handling (config / gmail / hubspot / UI)."""
import os, sys, inspect
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import config, gmail, hubspot, approval_ui

results=[]
def ck(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")

print("="*68); print("ERROR-HANDLING QA"); print("="*68)

# --- config._int_env: bad/empty values fall back, good values parse ---
os.environ["QA_BAD_INT"]="not-a-number"; os.environ["QA_GOOD_INT"]="42"
ck("config: bad int env -> default", config._int_env("QA_BAD_INT", 7)==7)
ck("config: unset env -> default",   config._int_env("QA_UNSET_INT", 9)==9)
ck("config: valid int env -> parsed",config._int_env("QA_GOOD_INT", 7)==42)

# --- gmail: a non-HttpError transport error returns the safe default (not a crash) ---
class Boom:
    def users(self): raise RuntimeError("network down")     # generic, NOT HttpError
g = gmail.Gmail.__new__(gmail.Gmail); g._service = Boom()
ck("gmail.get_me transport error -> None", g.get_me() is None)
ck("gmail.fetch_recent_emails transport error -> []", g.fetch_recent_emails(top=5)==[])
ck("gmail.fetch_unread_emails transport error -> []", g.fetch_unread_emails()==[])
ck("gmail.mark_as_read transport error -> False", g.mark_as_read("x") is False)
ck("gmail.send_reply transport error -> False", g.send_reply("x","b") is False)
ck("gmail.send_new_email transport error -> False", g.send_new_email("a@x","s","b") is False)

# --- hubspot: a 200 response whose body isn't JSON must not propagate ---
# (list endpoint uses requests.get; a parse error now returns the (None, after)
#  ERROR signal so the sync retries instead of treating it as "all caught up")
class FakeResp:
    status_code = 200; text = "<html>maintenance</html>"
    def json(self): raise ValueError("not json")
hubspot._token = lambda: "tok"
hubspot.requests.get = lambda *a, **k: FakeResp()
rows, nxt = hubspot.fetch_contacts(limit=10, after="5")
ck("hubspot: non-JSON 200 body -> (None, after) error signal, no crash", rows is None and nxt=="5")

# --- approval_ui: every request is wrapped + a 500 fallback exists ---
src = inspect.getsource(approval_ui.ApprovalRequestHandler)
ck("UI: do_GET wrapped (_dispatch_get) + do_POST wrapped (_dispatch_post)",
   "self._dispatch_get()" in src and "self._dispatch_post()" in src)
ck("UI: _safe_500 fallback present", "def _safe_500" in src and "Internal server error" in src)
ck("UI: server bind guarded (clear message on port-in-use)",
   "may already be in use" in inspect.getsource(approval_ui._start_server_once))

print("="*68); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*68)
