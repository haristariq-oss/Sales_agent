"""Adversarial QA for the HubSpot sync edge cases not covered by qa_hubspot.py:
missing token, end-of-list, discarded-email dedup, same-page duplicate emails,
and a draft-generation failure mid-sync.
"""
import os, sys, json, tempfile
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
os.environ.pop("HUBSPOT_TOKEN", None)   # ensure no token for the missing-token test
import apollo_agent, hubspot

results, findings=[], []
def ck(n,c,e="",finding=False):
    c=bool(c); results.append(c)
    print(f"[{'PASS' if c else ('**FINDING**' if finding else '**FAIL**')}] {n}")
    if e: print(f"        {e}")
    if not c and finding: findings.append(n)

def fresh_files():
    jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]
    sf=tempfile.mkstemp(suffix=".json"); os.close(sf[0]); os.remove(sf[1]); apollo_agent.HUBSPOT_STATE_FILE=sf[1]
    return jf[1], sf[1]

class _R:
    def __init__(s,c): s.choices=[type("x",(),{"message":type("m",(),{"content":c})()})()]
class FakeOpenAI:
    def __init__(s,c): s._c=c
    @property
    def chat(s):
        o=s
        def create(**kw):
            if callable(o._c): return _R(o._c(kw))
            return _R(o._c)
        return type("c",(),{"completions":type("x",(),{"create":staticmethod(create)})()})()

print("="*70); print("HUBSPOT ADVERSARIAL QA"); print("="*70)

# A1 — missing token: fetch returns ([], after); sync handles gracefully.
# Force the no-token path deterministically (avoid a live API call even if a
# real HUBSPOT_TOKEN is configured in .env).
hubspot._token = lambda: ""
fresh_files()
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
rows, nxt = hubspot.fetch_contacts(limit=10, after="0")
ck("A1 fetch with no token -> ([], after), no crash", rows==[] and nxt=="0")
s = apollo_agent.sync_hubspot_contacts(force=True)
ck("A1 sync with no token -> status 'error', imported 0, no crash",
   s.get("imported")==0 and s.get("status")=="error")
hubspot._token = lambda: "tok"   # restore for the remaining tests (they mock fetch_contacts)

# A2 — sync stores HubSpot's opaque 'after' token verbatim for the next page
fresh_files()
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
hubspot.fetch_contacts = lambda limit=10, after=None: (
    [{"id":"1","name":"A","email":"a@x.com"},{"id":"2","name":"B","email":"b@x.com"},{"id":"3","name":"C","email":"c@x.com"}], "TOK-NEXT-PAGE")
s = apollo_agent.sync_hubspot_contacts(force=True)
st = json.load(open(apollo_agent.HUBSPOT_STATE_FILE))
ck("A2 imported 3, cursor stores the returned next-page token",
   s["imported"]==3 and st["after"]=="TOK-NEXT-PAGE", f"after={st.get('after')}")

# A3 — an email already 'Discarded' must NOT be re-imported (respect user intent)
fresh_files()
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
apollo_agent.save_contacts([{"id":"x@x.com","email":"x@x.com","status":"Discarded"}])
hubspot.fetch_contacts = lambda limit=10, after=None: (
    [{"id":"9","name":"X","email":"x@x.com"},{"id":"10","name":"Y","email":"y@x.com"}], None)
s = apollo_agent.sync_hubspot_contacts(force=True)
c = {r["email"]: r for r in apollo_agent.load_contacts()}
ck("A3 discarded email not re-imported; only the new one added",
   s["imported"]==1 and c["x@x.com"]["status"]=="Discarded" and "y@x.com" in c, f"summary={s}")

# A4 — two contacts in the SAME page with the same email -> imported once
fresh_files()
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
hubspot.fetch_contacts = lambda limit=10, after=None: (
    [{"id":"11","name":"Dup1","email":"same@x.com"},{"id":"12","name":"Dup2","email":"same@x.com"}], None)
s = apollo_agent.sync_hubspot_contacts(force=True)
same = [r for r in apollo_agent.load_contacts() if r["email"]=="same@x.com"]
ck("A4 same-page duplicate email imported once", s["imported"]==1 and len(same)==1, f"imported={s['imported']}, rows={len(same)}")

# A5 — sync imports as 'Lead Fetched' WITHOUT generating per-contact drafts
# (the single template is used at send-time), so even a broken OpenAI is fine.
fresh_files()
def boom(kw): raise RuntimeError("openai down")
apollo_agent.openai = FakeOpenAI(boom)   # would raise if sync called it (it must not)
hubspot.fetch_contacts = lambda limit=10, after=None: (
    [{"id":"13","name":"Z","email":"z@x.com"}], None)
try:
    s = apollo_agent.sync_hubspot_contacts(force=True)
    c = {r["email"]: r for r in apollo_agent.load_contacts()}
    ck("A5 sync imports as 'Lead Fetched' (no per-contact draft; OpenAI untouched)",
       s["imported"]==1 and c["z@x.com"]["status"]=="Lead Fetched" and not c["z@x.com"].get("draft"),
       f"summary={s}")
except Exception as e:
    ck("A5 sync imports without drafting -> no crash", False, f"RAISED {type(e).__name__}: {e}")

print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print("FINDINGS:"); [print("  -", f) for f in findings]
print("="*70)
