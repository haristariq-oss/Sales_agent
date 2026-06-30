"""Expert QA pass over the WHOLE email pipeline (beyond gmail.py).
Real functions, mocked OpenAI/Gmail, temp data file (real JSON untouched).
Covers: approval queue lifecycle, clean_email_body, CRM filter/state,
cold-outreach drafting + bulk send, follow-up scheduler.
"""
import os, io, sys, json, tempfile, contextlib
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))

import apollo_agent, ai_agent, approval_ui
import gmail

results, bugs = [], []
def check(name, cond, evidence="", bug_if_fail=False):
    cond = bool(cond)
    results.append(cond)
    tag = "PASS" if cond else ("**BUG**" if bug_if_fail else "**FAIL**")
    print(f"[{tag}] {name}")
    if evidence: print(f"        {evidence}")
    if not cond and bug_if_fail: bugs.append(name)

def silence(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **k)

# ---- Fake OpenAI (chat.completions.create) ----
class _M:    # message
    def __init__(s, c): s.content = c
class _Ch:
    def __init__(s, c): s.message = _M(c)
class _R:
    def __init__(s, c): s.choices = [_Ch(c)]
class _Comp:
    def __init__(s, c): s._c = c
    def create(s, **kw): return _R(s._c() if callable(s._c) else s._c)
class FakeOpenAI:
    def __init__(s, c): s.chat = type("x",(),{"completions": _Comp(c)})()

# ---- Fake mail client (Gmail drop-in) for send paths ----
class FakeGmail:
    sent = []
    ok = True
    def __init__(self, *a, **k): pass
    def send_new_email(self, to, subject, body, html_body=None, **kwargs):
        FakeGmail.sent.append({"to":to,"subject":subject,"body":body})
        return FakeGmail.ok

def use_temp_contacts():
    fd, path = tempfile.mkstemp(suffix=".json"); os.close(fd)
    apollo_agent.JSON_FILE = path
    apollo_agent.CAMPAIGN_SENT_FILE = path + ".sent"   # fresh idempotency log per scenario (temp)
    return path

print("="*72); print("WHOLE EMAIL PIPELINE — EXPERT QA"); print("="*72)

# ======================================================================
# 1) clean_email_body  (approval_ui)  — what the human sees
# ======================================================================
print("\n-- clean_email_body --")
cb = approval_ui.clean_email_body
check("1.1 None -> ''", cb(None) == "")
check("1.2 plain stays intact", cb("Hello there\nThanks") == "Hello there\nThanks")
quoted = "My reply here.\nOn Mon, X wrote:\n> old stuff\n> more"
check("1.3 quoted history trimmed at 'On ... wrote:'", cb(quoted) == "My reply here.",
      f"got={cb(quoted)!r}")
fwd = "Answer.\n-----Original Message-----\nFrom: a@b.com"
check("1.4 trims at original-message marker", cb(fwd) == "Answer.", f"got={cb(fwd)!r}")
# Edge: legitimate line starting with 'From:' gets cut (aggressive heuristic)
legit = "From: my point of view, yes.\nMore detail."
check("1.5 does NOT over-trim a body line beginning 'From:'", cb(legit) == legit,
      f"got={cb(legit)!r}", bug_if_fail=True)
# 1.6 — a REAL Outlook quoted-header block must still be trimmed (no under-trim)
outlook = "Thanks for this!\nFrom: John Doe\nSent: Monday\nTo: Me\nSubject: Re: Q\n> old text"
check("1.6 real Outlook header block still trimmed", cb(outlook) == "Thanks for this!",
      f"got={cb(outlook)!r}")

# ======================================================================
# 2) Approval queue lifecycle  (enqueue / pop)  — real functions
# ======================================================================
print("\n-- approval queue lifecycle --")
approval_ui._start_server_once = lambda: None     # don't bind a socket in tests
approval_ui._ITEMS.clear()
ed = {"id":"E1","sender":"cust@x.com","subject":"Re: Quote","body":"hi"}
iid = silence(approval_ui.enqueue_approval, ed, "DRAFT", original_campaign={"subject":"Q","body":"b"})
check("2.1 enqueue adds a pending item", approval_ui._ITEMS[iid]["result"]["status"]=="pending")
check("2.2 pop ignores still-pending items", approval_ui.pop_completed_approvals()==[])
# approve (mirror what the /api/reply handler sets)
approval_ui._ITEMS[iid]["result"]={"status":"approved","final_draft":"EDITED"}
done = approval_ui.pop_completed_approvals()
check("2.3 approved item popped w/ final_draft", len(done)==1 and done[0]["approved"] and done[0]["final_draft"]=="EDITED")
check("2.4 popped item removed from queue", iid not in approval_ui._ITEMS)
# cancel path
iid2 = silence(approval_ui.enqueue_approval, {"id":"E2","sender":"c2@x.com","subject":"S","body":"b"}, "D")
approval_ui._ITEMS[iid2]["result"]={"status":"cancelled","final_draft":None}
done2 = approval_ui.pop_completed_approvals()
check("2.5 cancelled item popped w/ approved=False", done2[0]["approved"] is False and done2[0]["final_draft"] is None)

# ======================================================================
# 3) CRM filter + state  (apollo_agent) — real funcs, temp file
# ======================================================================
print("\n-- CRM filter + reply state --")
use_temp_contacts()
apollo_agent.save_contacts([
  {"email":"Sent@X.com","status":"Sent","name":"A"},
  {"email":"rep@x.com","status":"Replied","name":"B"},
  {"email":"lead@x.com","status":"Lead Fetched","name":"C"},
  {"email":"disc@x.com","status":"Discarded","name":"D"},
  {"email":"","status":"Sent","name":"E"},   # missing email
])
camp = apollo_agent.get_sent_campaign_emails()
check("3.1 filter keeps Sent+Replied only", set(camp)=={"sent@x.com","rep@x.com"}, f"keys={set(camp)}")
check("3.2 filter lowercases keys (matches inbound sender)", "sent@x.com" in camp)
check("3.3 contact w/o email excluded", all(k for k in camp))
# mark_contact_replied
r = apollo_agent.mark_contact_replied("SENT@x.com")   # case-insensitive
after = {c["email"]:c for c in apollo_agent.load_contacts()}
check("3.4 mark_contact_replied flips Sent->Replied", after["Sent@X.com"]["status"]=="Replied")
check("3.5 returns the matched contact", r and r.get("email")=="Sent@X.com")
none = apollo_agent.mark_contact_replied("lead@x.com")  # Lead Fetched not eligible
check("3.6 does NOT flip a non-Sent/Replied contact", none is None and
      {c['email']:c for c in apollo_agent.load_contacts()}["lead@x.com"]["status"]=="Lead Fetched")

# ======================================================================
# 4) Follow-up gating + backfill
# ======================================================================
print("\n-- follow-up gating + legacy backfill --")
from datetime import timedelta
now = apollo_agent._now_utc()
legacy = [{"email":"old@x.com","status":"Sent"}]   # no followup fields
changed = apollo_agent._backfill_legacy_followup_state(legacy)
check("4.1 backfill arms legacy Sent row", changed and legacy[0]["followup_count"]==1 and legacy[0]["next_followup_at"])
# cap + replied gates already covered earlier; re-confirm cap here
capped = {"email":"c@x.com","status":"Sent","followup_count":5,
          "next_followup_at": apollo_agent._fmt_ts(now - timedelta(days=1))}
check("4.2 at cap -> not due", apollo_agent._is_followup_due(capped, now) is False)

# ======================================================================
# 5) Cold-outreach draft generation  (generate_campaign_draft)
# ======================================================================
print("\n-- generate_campaign_draft (JSON parse + state) --")
use_temp_contacts()
apollo_agent.save_contacts([{"email":"p@x.com","name":"Pat","status":"Lead Fetched"}])
apollo_agent.openai = FakeOpenAI('```json\n{"subject":"Hello Pat","body":"Body text"}\n```')
res = apollo_agent.generate_campaign_draft("p@x.com")
check("5.1 parses fenced JSON", res.get("subject")=="Hello Pat" and res.get("draft")=="Body text", f"res={ {k:res.get(k) for k in ('subject','draft','error')} }")
saved_c = {c["email"]:c for c in apollo_agent.load_contacts()}["p@x.com"]
check("5.2 updates contact state to 'Draft Generated'", saved_c["status"]=="Draft Generated" and saved_c["draft"]=="Body text")
apollo_agent.openai = FakeOpenAI("not json at all")
res_err = apollo_agent.generate_campaign_draft("p@x.com")
check("5.3 bad model output -> error dict (no crash)", "error" in res_err)
check("5.4 unknown email -> error", "error" in apollo_agent.generate_campaign_draft("nope@x.com"))

# ======================================================================
# 6) Follow-up draft generation
# ======================================================================
print("\n-- generate_followup_draft --")
use_temp_contacts()
apollo_agent.save_contacts([{"email":"f@x.com","name":"Fay","status":"Sent","subject":"Intro","draft":"orig"}])
apollo_agent.openai = FakeOpenAI('{"subject":"Following up","body":"gentle bump"}')
fd = apollo_agent.generate_followup_draft("f@x.com", 2)
check("6.1 returns subject+body", fd.get("subject")=="Following up" and fd.get("body")=="gentle bump")
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":""}')
check("6.2 empty body -> error", "error" in apollo_agent.generate_followup_draft("f@x.com", 2))

# ======================================================================
# 7) process_due_followups (end-to-end, mocked Gmail+OpenAI)
# ======================================================================
print("\n-- process_due_followups --")
use_temp_contacts()
past = apollo_agent._fmt_ts(now - timedelta(days=1))
apollo_agent.save_contacts([
  {"email":"due@x.com","name":"Dee","status":"Sent","subject":"Intro","draft":"o",
   "followup_count":1,"last_sent_at":past,"next_followup_at":past},
  {"email":"notdue@x.com","name":"N","status":"Sent","subject":"I","draft":"o",
   "followup_count":1,"last_sent_at":past,
   "next_followup_at": apollo_agent._fmt_ts(now + timedelta(days=5))},
])
gmail.Gmail = FakeGmail; FakeGmail.sent=[]; FakeGmail.ok=True
apollo_agent.openai = FakeOpenAI('{"subject":"Re: Intro","body":"bump"}')
summary = silence(apollo_agent.process_due_followups)
check("7.1 only the due contact is sent", summary["sent"]==1 and len(FakeGmail.sent)==1, f"summary={summary}")
c_due = {c["email"]:c for c in apollo_agent.load_contacts()}["due@x.com"]
check("7.2 followup_count advanced 1->2", c_due["followup_count"]==2)
check("7.3 next_followup_at rescheduled (+3 days)", c_due["next_followup_at"]
      and apollo_agent._parse_ts(c_due["next_followup_at"]) > now)
check("7.4 history row appended", len(c_due.get("followup_history",[]))==1)
check("7.5 follow-up subject threaded as 'Re:'", FakeGmail.sent[0]["subject"].lower().startswith("re:"))
# send failure -> reschedule, no count advance
use_temp_contacts()
apollo_agent.save_contacts([{"email":"fail@x.com","name":"F","status":"Sent","subject":"I","draft":"o",
   "followup_count":2,"last_sent_at":past,"next_followup_at":past}])
FakeGmail.sent=[]; FakeGmail.ok=False
s2 = silence(apollo_agent.process_due_followups)
c_fail = {c["email"]:c for c in apollo_agent.load_contacts()}["fail@x.com"]
check("7.6 send failure -> failed counted, count NOT advanced", s2["failed"]==1 and c_fail["followup_count"]==2, f"s2={s2}")

# ======================================================================
# 8) send_campaign_to_all (bulk initial send) — incl. a logic-bug probe
# ======================================================================
print("\n-- send_campaign_to_all --")
use_temp_contacts()
apollo_agent.save_contacts([
  {"email":"new@x.com","name":"New","status":"Lead Fetched"},
  {"email":"already@x.com","name":"Al","status":"Sent"},
  {"email":"gone@x.com","name":"Go","status":"Discarded"},
  {"email":"replied@x.com","name":"Re","status":"Replied"},
])
gmail.Gmail = FakeGmail; FakeGmail.sent=[]; FakeGmail.ok=True
apollo_agent.openai = FakeOpenAI('{"subject":"S","body":"B"}')
s3 = silence(apollo_agent.send_campaign_to_all)
sent_to = {m["to"] for m in FakeGmail.sent}
check("8.1 sends to fresh 'Lead Fetched' lead", "new@x.com" in sent_to)
check("8.2 skips already-'Sent' and 'Discarded'", "already@x.com" not in sent_to and "gone@x.com" not in sent_to)
# Probe: a contact who ALREADY REPLIED should not be cold-emailed again.
check("8.3 does NOT re-cold-email a 'Replied' contact", "replied@x.com" not in sent_to,
      f"sent_to={sent_to}", bug_if_fail=True)

# ======================================================================
# 9) ai_agent.generate_draft (reply drafting) — prompt + error handling
# ======================================================================
print("\n-- ai_agent.generate_draft --")
captured = {}
def cap_create(**kw): captured.update(kw); return _R("DRAFTED REPLY")
ai_agent.openai = type("o",(),{"chat": type("c",(),{"completions": type("x",(),{"create": staticmethod(cap_create)})()})()})()
em = {"sender":"cust@x.com","subject":"Help","body":"the new question"}
hist = [{"sender":"me@x.com","subject":"Intro","body":"original campaign"}]
out = ai_agent.generate_draft(em, history=hist, attachment_context="ATTACHTEXT")
prompt = captured["messages"][1]["content"]
check("9.1 returns the model text", out=="DRAFTED REPLY")
check("9.2 prompt includes conversation history", "original campaign" in prompt)
check("9.3 prompt includes attachment context", "ATTACHTEXT" in prompt)
check("9.4 prompt includes the incoming body", "the new question" in prompt)
def boom(**kw): raise RuntimeError("api down")
ai_agent.openai = type("o",(),{"chat": type("c",(),{"completions": type("x",(),{"create": staticmethod(boom)})()})()})()
err = ai_agent.generate_draft(em)
check("9.5 OpenAI failure -> error STRING, does not raise", isinstance(err,str) and err.startswith("[Error"))

print("="*72)
print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if bugs:
    print(f"\nLIKELY BUGS SURFACED ({len(bugs)}):")
    for b in bugs: print("  -", b)
print("="*72)
