"""Senior-QA deep pass: merge robustness + full HubSpot->template->send->follow-up
integration, with adversarial edge cases. Real funcs; HubSpot/OpenAI/Gmail mocked.
"""
import os, sys, io, contextlib, tempfile, json
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, hubspot, config

results, findings = [], []
def ck(n,c,e="",finding=False):
    c=bool(c); results.append(c)
    print(f"[{'PASS' if c else ('**FINDING**' if finding else '**FAIL**')}] {n}")
    if e: print(f"        {e}")
    if not c and finding: findings.append(n)
def silent(fn,*a,**k):
    with contextlib.redirect_stdout(io.StringIO()): return fn(*a,**k)

mg = apollo_agent._merge_template
print("="*72); print("DEEP QA — merge robustness + integration"); print("="*72)

# ── Merge robustness ──────────────────────────────────────────────────────
print("\n-- merge tokens --")
ck("M1 token replaced multiple times",
   mg("{first_name}... bye {first_name}", {"name":"Dave Jones"})=="Dave... bye Dave")
ck("M2 no tokens -> body identical (sent as-is)",
   mg("Generic message, no tokens.", {"name":"X","company":"Y"})=="Generic message, no tokens.")
ck("M3 company-only template", mg("for {company}", {"company":"Acme Inc"})=="for Acme Inc")
ck("M4 extra whitespace / multi-word name -> first word",
   mg("Hi {first_name}", {"name":"   John   Smith  "})=="Hi John")
ck("M5 special chars in company kept literally",
   mg("at {company}", {"company":"O'Brien & Sons, Inc."})=="at O'Brien & Sons, Inc.")
ck("M6 blank + NULL -> safe fallbacks",
   mg("Hi {first_name} at {company}", {"name":"NULL","company":""})=="Hi there at your company")
# Adversarial: case-variant token the AI might emit
out = mg("Hi {First_Name},", {"name":"Dave Jones"})
ck("M7 case-variant token {First_Name} is still resolved (not leaked literally)",
   "{" not in out, f"got={out!r}", finding=True)
# Adversarial: an unrelated brace token should not leak as an unfilled {token}
out2 = mg("Ref {ticket_id}", {"name":"Dave"})
ck("M8 stray unknown token not left as a raw {token} in a sent email",
   "{ticket_id}" not in out2, f"got={out2!r}", finding=True)

# ── Integration: import -> generate template -> merge send -> follow-up ────
print("\n-- integration: HubSpot -> template -> send-all -> follow-up --")
jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]
_cf=tempfile.mkstemp(suffix=".log"); os.close(_cf[0]); os.remove(_cf[1]); apollo_agent.CAMPAIGN_SENT_FILE=_cf[1]  # idempotency log (temp)
sf=tempfile.mkstemp(suffix=".json"); os.close(sf[0]); os.remove(sf[1]); apollo_agent.HUBSPOT_STATE_FILE=sf[1]

class _R:
    def __init__(s,c): s.choices=[type("x",(),{"message":type("m",(),{"content":c})()})()]
class FakeOpenAI:
    def __init__(s,c): s._c=c
    @property
    def chat(s):
        o=s; return type("c",(),{"completions":type("x",(),{"create":staticmethod(lambda **k:_R(o._c))})()})()
class FakeGmail:
    sent=[]; ok=True
    def __init__(s,*a,**k): pass
    def send_new_email(s,to,subj,body,html_body=None,**kwargs): FakeGmail.sent.append({"to":to,"subject":subj,"body":body}); return FakeGmail.ok
import gmail as _g; _g.Gmail = FakeGmail
hubspot._token = lambda: "tok"
hubspot.fetch_contacts = lambda limit=10, after=None: (
    [{"id":"1","name":"Dave Jones","email":"dave@a.com","company":"Acme Trucking"},
     {"id":"2","name":"","email":"noname@b.com","company":""},
     {"id":"3","name":"NULL","email":"n@c.com","company":"NULL"}], None)

# 1) sync imports as Lead Fetched (no per-contact draft)
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
s = silent(apollo_agent.sync_hubspot_contacts, True)
imported = {c["email"]: c for c in apollo_agent.load_contacts()}
ck("I1 sync imported 3 as 'Lead Fetched' (no drafts)",
   s["imported"]==3 and all(imported[e]["status"]=="Lead Fetched" and not imported[e].get("draft") for e in imported))

# 2) generate ONE template
apollo_agent.openai = FakeOpenAI('{"subject":"Fleet help for {company}","body":"Hi {first_name},\\nDriverBook helps {company}.\\nBest,\\nDriverBook Team"}')
tmpl = silent(apollo_agent.generate_campaign_template)
ck("I2 template generated with tokens", "{first_name}" in tmpl.get("body","") and "{company}" in tmpl.get("subject",""), f"tmpl={tmpl}")

# 3) send the edited template to all (merge per email)
FakeGmail.sent=[]; FakeGmail.ok=True
res = silent(apollo_agent.send_campaign_to_all, None, tmpl["subject"], tmpl["body"])
sent = {m["to"]: m for m in FakeGmail.sent}
ck("I3 all 3 leads emailed", set(sent)=={"dave@a.com","noname@b.com","n@c.com"} and res["sent"]==3, f"res={res}")
ck("I4 Dave merged (name+company)", sent["dave@a.com"]["body"].startswith("Hi Dave,") and "Acme Trucking" in sent["dave@a.com"]["subject"])
ck("I5 blank+NULL -> fallbacks (no literal NULL / no {token})",
   sent["noname@b.com"]["body"].startswith("Hi there,") and "{" not in sent["n@c.com"]["body"] and "NULL" not in sent["n@c.com"]["body"])
ck("I6 send used the template merged per contact (not a per-contact AI draft)",
   sent["dave@a.com"]["body"]==mg(tmpl["body"], {"name":"Dave Jones","company":"Acme Trucking"}))
after = {c["email"]: c for c in apollo_agent.load_contacts()}
ck("I7 sent -> 'Sent' + follow-up armed", all(after[e]["status"]=="Sent" and after[e].get("followup_count")==1 for e in sent))

# 4) re-send: everyone is now Sent -> nothing to send
FakeGmail.sent=[]
res2 = silent(apollo_agent.send_campaign_to_all, None, tmpl["subject"], tmpl["body"])
ck("I8 re-send with all 'Sent' -> 0 sent (no re-spam)", res2.get("total")==0 and not FakeGmail.sent, f"res2={res2}")

# 5) interval gate now daily (reverted)
ck("I9 sync interval reverted to once/day (86400s)", config.HUBSPOT_SYNC_INTERVAL_SECONDS==86400, f"interval={config.HUBSPOT_SYNC_INTERVAL_SECONDS}")

# 6) preview endpoint contract: 0 leads -> the JS hides the panel (404)
ck("I10 count_unsent_leads excludes Sent/Replied/Discarded",
   apollo_agent.count_unsent_leads()==0)  # all 3 are Sent now

for p in (jf[1], sf[1]):
    try: os.remove(p)
    except OSError: pass
print("="*72); print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print(f"\nFINDINGS ({len(findings)}):"); [print("  -", f) for f in findings]
print("="*72)
