"""QA for the single-template 'Send Campaign to All' (mail-merge) model.
ONE edited message is sent to every lead; only {first_name}/{company} differ
per email; the rest of the body is identical. Skips Sent/Replied/Discarded and
arms follow-ups.
"""
import os, sys, io, contextlib, tempfile
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, gmail, approval_ui, config
config.CAMPAIGN_SEND_DELAY_SECONDS = 0   # no throttle delay during tests
config.CAMPAIGN_MAX_PER_RUN = 500

results=[]
def ck(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")
def silent(fn,*a,**k):
    with contextlib.redirect_stdout(io.StringIO()): return fn(*a,**k)

jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]
cf=tempfile.mkstemp(suffix=".log"); os.close(cf[0]); os.remove(cf[1]); apollo_agent.CAMPAIGN_SENT_FILE=cf[1]  # idempotency log (temp)

class FakeGmail:
    sent=[]; ok=True
    def __init__(s,*a,**k): pass
    def send_new_email(s,to,subject,body,html_body=None,**kwargs): FakeGmail.sent.append({"to":to,"subject":subject,"body":body}); return FakeGmail.ok
gmail.Gmail = FakeGmail

apollo_agent.save_contacts([
  {"id":"a@x.com","email":"a@x.com","name":"Alice Adams","company":"Acme Trucking","status":"Lead Fetched"},
  {"id":"b@x.com","email":"b@x.com","name":"Bob Brown","company":"Blue Freight","status":"Lead Fetched"},
  {"id":"c@x.com","email":"c@x.com","name":"","company":"","status":"Lead Fetched"},      # blank -> fallbacks
  {"id":"n@x.com","email":"n@x.com","name":"NULL","company":"NULL","status":"Lead Fetched"},# literal NULL -> fallbacks
  {"id":"d@x.com","email":"d@x.com","status":"Sent"},                                       # skip
  {"id":"e@x.com","email":"e@x.com","status":"Replied"},                                    # skip
])

SUBJECT_T = "Fleet compliance for {company}"
BODY_T    = "Hi {first_name},\n\nDriverBook helps {company} cut DOT paperwork.\n\nBest,\nDriverBook Team"

print("="*70); print("SEND CAMPAIGN TO ALL (single template + merge) QA"); print("="*70)

FakeGmail.sent=[]; FakeGmail.ok=True
summary = silent(apollo_agent.send_campaign_to_all, None, SUBJECT_T, BODY_T)
sent = {m["to"]: m for m in FakeGmail.sent}

ck("sent only to unsent leads (a,b,c,n); Sent/Replied skipped",
   set(sent)=={"a@x.com","b@x.com","c@x.com","n@x.com"}, f"sent_to={set(sent)}")
ck("Alice: name+company merged", sent["a@x.com"]["body"].startswith("Hi Alice,") and "Acme Trucking" in sent["a@x.com"]["body"] and sent["a@x.com"]["subject"]=="Fleet compliance for Acme Trucking")
ck("Bob: his own name+company merged", sent["b@x.com"]["body"].startswith("Hi Bob,") and "Blue Freight" in sent["b@x.com"]["body"])
ck("blank name/company -> safe fallbacks ('there' / 'your company')",
   sent["c@x.com"]["body"].startswith("Hi there,") and "your company" in sent["c@x.com"]["body"])
ck("literal 'NULL' name/company -> fallbacks (not 'NULL')",
   sent["n@x.com"]["body"].startswith("Hi there,") and "NULL" not in sent["n@x.com"]["body"] and "your company" in sent["n@x.com"]["body"])
# "rest of the body identical" — strip the merged bits, the template skeleton matches
def skeleton(b):
    import re
    return re.sub(r"Hi .*?,", "Hi X,", b).replace("Acme Trucking","C").replace("Blue Freight","C").replace("your company","C")
ck("non-personalised part of the body is identical for everyone",
   len({skeleton(sent[e]["body"]) for e in ("a@x.com","b@x.com","c@x.com","n@x.com")})==1)
ck("summary: 4 sent, 0 failed", summary.get("sent")==4 and summary.get("failed")==0, f"summary={summary}")

after = {c["email"]: c for c in apollo_agent.load_contacts()}
ck("sent leads flipped to 'Sent' + follow-up armed",
   all(after[e]["status"]=="Sent" and after[e].get("followup_count")==1 for e in ("a@x.com","b@x.com","c@x.com","n@x.com")))
ck("Replied/Sent originals untouched", after["e@x.com"]["status"]=="Replied" and after["d@x.com"]["status"]=="Sent")

# No template provided -> falls back to legacy per-contact generation (still works)
class _R:
    def __init__(s,c): s.choices=[type("x",(),{"message":type("m",(),{"content":c})()})()]
class FakeOpenAI:
    def __init__(s,c): s._c=c
    @property
    def chat(s):
        o=s; return type("c",(),{"completions":type("x",(),{"create":staticmethod(lambda **k:_R(o._c))})()})()
apollo_agent.openai = FakeOpenAI('{"subject":"GenSub","body":"GenBody"}')
apollo_agent.save_contacts([{"id":"z@x.com","email":"z@x.com","name":"Zoe","status":"Lead Fetched"}])
FakeGmail.sent=[]
s2 = silent(apollo_agent.send_campaign_to_all)   # no template
ck("no template -> legacy per-contact draft still sends", s2.get("sent")==1 and FakeGmail.sent[0]["body"]=="GenBody")

# Daily send cap — with cap=2 and 5 unsent leads, only 2 send; 3 deferred to next run
config.CAMPAIGN_MAX_PER_RUN = 2
apollo_agent.save_contacts([
  {"id":f"k{i}@x.com","email":f"k{i}@x.com","name":f"K{i}","company":"Co","status":"Lead Fetched"}
  for i in range(5)
])
FakeGmail.sent=[]
s3 = silent(apollo_agent.send_campaign_to_all, None, SUBJECT_T, BODY_T)
ck("cap: only CAMPAIGN_MAX_PER_RUN (2) sent this run", s3.get("sent")==2 and len(FakeGmail.sent)==2, f"summary={s3}")
ck("cap: 3 deferred, eligible 5", s3.get("deferred")==3 and s3.get("eligible")==5, f"summary={s3}")
ck("cap: deferred leads left untouched (still Lead Fetched)",
   len([c for c in apollo_agent.load_contacts() if c["status"]=="Lead Fetched"])==3)
config.CAMPAIGN_MAX_PER_RUN = 500   # next run with a higher cap drains the rest
FakeGmail.sent=[]
s4 = silent(apollo_agent.send_campaign_to_all, None, SUBJECT_T, BODY_T)
ck("cap: next run sends the remaining 3 deferred", s4.get("sent")==3 and s4.get("deferred")==0, f"summary={s4}")

# Idempotency (B1): an email in the campaign_sent log is NOT re-sent even if its
# CRM status didn't persist (simulates a crash / failed save right after sending).
apollo_agent.save_contacts([{"id":"idem@x.com","email":"idem@x.com","name":"Ida","company":"Co","status":"Lead Fetched"}])
apollo_agent._record_campaign_sent("idem@x.com")
FakeGmail.sent=[]
s5 = silent(apollo_agent.send_campaign_to_all, None, SUBJECT_T, BODY_T)
ck("idempotency: already-campaigned email not re-sent", s5.get("sent")==0 and len(FakeGmail.sent)==0, f"summary={s5}")

# Restore (B1 fix): clearing the idempotency log makes a restored lead re-sendable in bulk
apollo_agent._unrecord_campaign_sent("idem@x.com")
FakeGmail.sent=[]
s6 = silent(apollo_agent.send_campaign_to_all, None, SUBJECT_T, BODY_T)
ck("restore: un-recorded lead IS re-sent by bulk campaign", s6.get("sent")==1 and len(FakeGmail.sent)==1, f"summary={s6}")

# UI wiring
H=approval_ui.HTML_PAGE
ck("UI: Campaign Message panel visible (not display:none) + Send button",
   'id="campaign-preview-panel" style="margin-bottom:20px;"' in H and 'id="send-all-btn"' in H)
ck("UI: merge-token hint shown", "{first_name}" in H and "{company}" in H)

for _p in (jf[1], cf[1]):
    try: os.remove(_p)
    except OSError: pass
print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*70)
