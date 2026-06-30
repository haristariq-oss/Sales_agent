"""QA for the HubSpot daily lead sync (draft-only) + Apify disable.
Real apollo_agent.sync_hubspot_contacts / generate_campaign_draft, with HubSpot
and OpenAI mocked and temp data files (real CRM untouched).
"""
import os, sys, json, tempfile
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, hubspot, config
config.HUBSPOT_DAILY_COUNT = 10   # pin page size for this test (prod default is now 500)

results=[]
def ck(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")

# ---- temp data files ----
jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]
sf=tempfile.mkstemp(suffix=".json"); os.close(sf[0]); apollo_agent.HUBSPOT_STATE_FILE=sf[1]
os.remove(sf[1])  # start with no state

# ---- fake OpenAI for draft generation ----
class _R:
    def __init__(s,c): s.choices=[type("x",(),{"message":type("m",(),{"content":c})()})()]
class CapOpenAI:
    """Captures the last user prompt so we can assert blank-name handling."""
    last={}
    def __init__(s,c): s._c=c
    @property
    def chat(s):
        outer=s
        def create(**kw): CapOpenAI.last=kw; return _R(outer._c)
        return type("c",(),{"completions":type("x",(),{"create":staticmethod(create)})()})()
apollo_agent.openai = CapOpenAI('{"subject":"S","body":"B"}')

# ---- fake HubSpot dataset (offset-paginated) ----
DATA=[]
for i in range(25):
    DATA.append({"id":str(100+i), "name":f"Person {i}", "email":f"p{i}@x.com",
                 "company":"Acme Trucking", "title":"Fleet Manager",
                 "industry":"Transportation/Trucking/Railroad", "city":"Dallas", "country":"United States"})
DATA[1]["name"]=""                 # blank name -> generic greeting
DATA[2]["email"]=""                # no email  -> must be skipped
DATA[3]["email"]="dup@x.com"; DATA[3]["name"]="Already Sent"  # dedup target
def fake_fetch(limit=10, after=None):
    off=int(after or 0); page=DATA[off:off+limit]
    nxt=str(off+limit) if off+limit < len(DATA) else None
    return [dict(c) for c in page], nxt
hubspot._token = lambda: "tok"   # deterministic: don't depend on .env token
hubspot.fetch_contacts = fake_fetch

# Pre-seed CRM with an already-"Sent" contact whose email also appears in HubSpot
apollo_agent.save_contacts([{"id":"dup@x.com","email":"dup@x.com","name":"Already Sent",
                             "status":"Sent","draft":"old","subject":"old"}])

print("="*70); print("HUBSPOT SYNC QA"); print("="*70)

# H1 — Apify is disabled (kept, not deleted)
ck("H1 Apify fetch disabled (HubSpot is the source)",
   "disabled" in apollo_agent.fetch_apollo_leads().lower())

# H2 — Day 1 sync: import new contacts as Draft Generated, skip no-email + dup
s1 = apollo_agent.sync_hubspot_contacts(force=False)
contacts = {c["email"]: c for c in apollo_agent.load_contacts()}
# page 0-9 (10): skip p2 (no email) and dup@x.com(already exists) => 8 new
ck("H2 day-1 imported 8 new (skipped no-email + dup)", s1["imported"]==8, f"summary={s1}")
ck("H2 imported contacts are 'Lead Fetched' (no per-contact draft; template used at send)",
   contacts.get("p0@x.com",{}).get("status")=="Lead Fetched" and not contacts["p0@x.com"].get("draft"))
ck("H2 no-email contact NOT imported", "p2@x.com" not in contacts and "" not in contacts)
ck("H2 source + hubspot_id stamped", contacts["p0@x.com"].get("source")=="hubspot" and contacts["p0@x.com"].get("hubspot_id")=="100")

# H3 — dedup / no-resend: pre-existing 'Sent' contact untouched, appears once
allc = apollo_agent.load_contacts()
dups = [c for c in allc if c["email"]=="dup@x.com"]
ck("H3 dup contact appears once and stays 'Sent' (never resent)",
   len(dups)==1 and dups[0]["status"]=="Sent" and dups[0]["draft"]=="old")

# H4 — same-day second sync is skipped (once per calendar day)
s2 = apollo_agent.sync_hubspot_contacts(force=False)
ck("H4 same-day re-sync skipped", s2.get("skipped") and s2.get("imported")==0, f"summary={s2}")

# H5 — forced sync advances the cursor to the next page (11-20)
before = {c["email"] for c in apollo_agent.load_contacts()}
s3 = apollo_agent.sync_hubspot_contacts(force=True)
after = {c["email"] for c in apollo_agent.load_contacts()}
new = after - before
ck("H5 forced sync pulls the NEXT page (no overlap with day 1)",
   s3["imported"]>0 and "p10@x.com" in new and "p0@x.com" not in new, f"new={sorted(new)}")

# H6 — blank-name contact imported as Lead Fetched (no per-contact draft)
c1 = {c["email"]: c for c in apollo_agent.load_contacts()}.get("p1@x.com")
ck("H6 blank-name contact imported as 'Lead Fetched'", c1 and c1["status"]=="Lead Fetched" and (c1.get("name") or "")=="")

# H7 — merge tokens fill per recipient with safe fallbacks (incl. NULL fix)
mg = apollo_agent._merge_template
ck("H7 merge: blank name -> 'there'",       mg("Hi {first_name},", {"name":""})=="Hi there,")
ck("H7 merge: literal 'NULL' name -> 'there'", mg("Hi {first_name},", {"name":"NULL"})=="Hi there,")
ck("H7 merge: real name -> first name",      mg("Hi {first_name},", {"name":"John Doe"})=="Hi John,")
ck("H7 merge: blank company -> 'your company'", mg("at {company}", {"company":""})=="at your company")
ck("H7 merge: real company kept",            mg("at {company}", {"company":"Acme Inc"})=="at Acme Inc")

# H8 — state advances + stamps the day
state = json.load(open(sf[1]))
ck("H8 sync state has advancing cursor + last_run_at", state.get("after") and state.get("last_run_at"), f"state={state}")

for p in (jf[1], sf[1]):
    try: os.remove(p)
    except OSError: pass
print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*70)
