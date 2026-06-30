"""Expert-QA harness for the Follow-up Visibility feature.

Validates the DATA CONTRACT the new UI reads (followup_count, followup_history,
last_sent_at, next_followup_at, status) across the full sequence lifecycle, plus
reply-mid-sequence abort, legacy backfill, the UI filter predicates (cross-checked
against the shipped JS strings), and the strip/contrast wiring in HTML_PAGE.

Real apollo_agent engine; Gmail send + draft generation stubbed; temp CRM file.
"""
import os, sys, re, tempfile
from datetime import timedelta
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, gmail, approval_ui

results, findings = [], []
def ck(n, c, e="", finding=False):
    c = bool(c); results.append(c)
    print(f"[{'PASS' if c else ('**FINDING**' if finding else '**FAIL**')}] {n}")
    if e: print("        " + e)
    if not c and finding: findings.append(n)

DATE_RE = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"   # what fmtDate() expects to parse
def parseable(s): return bool(re.match(DATE_RE, str(s or "")))

# ── temp CRM + stubs ──
jf = tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE = jf[1]

class FakeGmail:
    sent = []
    def send_new_email(self, to, subject, body, html_body=None, **kwargs):
        FakeGmail.sent.append((to, subject, body)); return True
gmail.Gmail = FakeGmail   # process_due_followups does `from gmail import Gmail`

# isolate scheduler bookkeeping from OpenAI
apollo_agent.generate_followup_draft = lambda email, attempt: {
    "subject": "Re: DriverBook for your fleet", "body": f"Quick nudge #{attempt}."}

MAX = apollo_agent.MAX_TOTAL_EMAILS
def past():
    return apollo_agent._fmt_ts(apollo_agent._now_utc() - timedelta(days=1))
def force_due():
    cs = apollo_agent.load_contacts(); cs[0]["next_followup_at"] = past(); apollo_agent.save_contacts(cs)

print("=" * 72); print("FOLLOW-UP VISIBILITY QA"); print("=" * 72)

# ── T1: initial send establishes the contract ──
apollo_agent.save_contacts([{"email": "a@x.com", "name": "Ann Lee", "company": "Acme", "status": "Lead Fetched"}])
c = apollo_agent.load_contacts()[0]
apollo_agent._init_followup_state(c, "Subject A", "Body A")
apollo_agent.save_contacts([c])
c = apollo_agent.load_contacts()[0]
ck("T1 init -> status Sent", c["status"] == "Sent")
ck("T1 init -> followup_count == 1", c.get("followup_count") == 1)
ck("T1 init -> last_sent_at fmtDate-parseable", parseable(c.get("last_sent_at")), f"last_sent_at={c.get('last_sent_at')}")
ck("T1 init -> next_followup_at fmtDate-parseable", parseable(c.get("next_followup_at")), f"next={c.get('next_followup_at')}")
ck("T1 init -> no follow-ups yet (history empty)", not c.get("followup_history"))

# ── T2: drive the sequence to the cap, asserting the contract each tick ──
for attempt in range(2, MAX + 1):
    force_due()
    summary = apollo_agent.process_due_followups()
    c = apollo_agent.load_contacts()[0]
    hist = c.get("followup_history") or []
    ck(f"T2 #{attempt}: scheduler sent exactly 1", summary.get("sent") == 1, f"summary={summary}")
    ck(f"T2 #{attempt}: followup_count == {attempt}", c.get("followup_count") == attempt)
    ck(f"T2 #{attempt}: history length == {attempt-1}", len(hist) == attempt - 1, f"len={len(hist)}")
    last = hist[-1] if hist else {}
    ck(f"T2 #{attempt}: history entry well-formed (attempt/sent_at/subject)",
       last.get("attempt") == attempt and parseable(last.get("sent_at")) and bool(last.get("subject")),
       f"entry={last}")
    ck(f"T2 #{attempt}: last_sent_at advanced + parseable", parseable(c.get("last_sent_at")))

# ── T3: at cap -> sequence complete (next_followup_at cleared) ──
c = apollo_agent.load_contacts()[0]
ck("T3 cap: followup_count == MAX", c.get("followup_count") == MAX)
ck("T3 cap: history length == MAX-1", len(c.get("followup_history") or []) == MAX - 1)
ck("T3 cap: next_followup_at cleared (UI shows 'Sequence complete')",
   not c.get("next_followup_at"), f"next={c.get('next_followup_at')}")

# ── T4: a capped contact is never re-sent ──
force_due()  # even if a date is set, _is_followup_due caps at MAX
n_before = len(FakeGmail.sent)
summary = apollo_agent.process_due_followups()
ck("T4 capped contact never re-sent", summary.get("sent") == 0 and len(FakeGmail.sent) == n_before, f"summary={summary}")

# ── T5: reply mid-sequence aborts the next follow-up ──
apollo_agent.save_contacts([{"email": "b@x.com", "name": "Bob", "company": "Beta", "status": "Lead Fetched"}])
c = apollo_agent.load_contacts()[0]; apollo_agent._init_followup_state(c, "S", "B"); apollo_agent.save_contacts([c])
force_due()
apollo_agent.mark_contact_replied("b@x.com")
n_before = len(FakeGmail.sent)
summary = apollo_agent.process_due_followups()
c = apollo_agent.load_contacts()[0]
ck("T5 replied contact excluded from due (no follow-up sent)",
   summary.get("sent") == 0 and len(FakeGmail.sent) == n_before and c["status"] == "Replied", f"summary={summary}")

# ── T6: mark_contact_replied preserves the history the UI renders ──
seed = [{"email": "c@x.com", "name": "Cara", "company": "Gamma", "status": "Sent",
         "followup_count": 3, "last_sent_at": "2026-06-20 10:00:00", "next_followup_at": "2026-06-23 10:00:00",
         "followup_history": [{"attempt": 2, "sent_at": "2026-06-17 10:00:00", "subject": "Re: S"},
                              {"attempt": 3, "sent_at": "2026-06-20 10:00:00", "subject": "Re: S"}]}]
apollo_agent.save_contacts(seed)
apollo_agent.mark_contact_replied("c@x.com")
c = apollo_agent.load_contacts()[0]
ck("T6 mark replied -> status Replied", c["status"] == "Replied")
ck("T6 mark replied preserves followup_history", len(c.get("followup_history") or []) == 2)
ck("T6 mark replied preserves followup_count", c.get("followup_count") == 3)
ck("T6 mark replied stamps replied_at", bool(c.get("replied_at")))

# ── T7: legacy 'Sent' row (no follow-up fields) is backfilled so the UI strip works ──
apollo_agent.save_contacts([{"email": "leg@x.com", "name": "Legacy", "status": "Sent"}])
apollo_agent.process_due_followups()
c = apollo_agent.load_contacts()[0]
ck("T7 legacy backfilled followup_count>=1", (c.get("followup_count") or 0) >= 1)
ck("T7 legacy backfilled last_sent_at (parseable)", parseable(c.get("last_sent_at")))
ck("T7 legacy backfilled next_followup_at (parseable)", parseable(c.get("next_followup_at")))

# ── T8: UI filter predicates (Python port) match the SHIPPED JS strings ──
def match(c, f):
    fu = c.get("followup_count", 0) or 0
    hist = len(c.get("followup_history") or [])
    if f == "all": return True
    if f == "followed": return hist > 0 or fu > 1
    if f == "scheduled": return c.get("status") == "Sent" and bool(c.get("next_followup_at"))
    if f == "replied": return c.get("status") == "Replied"
    return True

just_sent = {"status": "Sent", "followup_count": 1, "next_followup_at": "2026-06-27 10:00:00"}
nudged    = {"status": "Sent", "followup_count": 3, "next_followup_at": "2026-06-27 10:00:00", "followup_history": [{}, {}]}
done      = {"status": "Sent", "followup_count": MAX, "next_followup_at": None, "followup_history": [{}] * (MAX - 1)}
replied   = {"status": "Replied", "followup_count": 3, "followup_history": [{}, {}]}
lead      = {"status": "Lead Fetched", "followup_count": 0}

ck("T8 just-sent -> scheduled YES, followed NO", match(just_sent, "scheduled") and not match(just_sent, "followed"))
ck("T8 nudged -> followed YES, scheduled YES", match(nudged, "followed") and match(nudged, "scheduled"))
ck("T8 done(cap) -> followed YES, scheduled NO", match(done, "followed") and not match(done, "scheduled"))
ck("T8 replied -> replied YES, scheduled NO", match(replied, "replied") and not match(replied, "scheduled"))
ck("T8 lead -> only in 'all'", not (match(lead, "followed") or match(lead, "scheduled") or match(lead, "replied")))

H = approval_ui.HTML_PAGE
ck("T8 shipped JS 'followed' predicate matches test", "return hist > 0 || fu > 1" in H)
ck("T8 shipped JS 'scheduled' predicate matches test", 'c.status === "Sent" && !!c.next_followup_at' in H)
ck("T8 shipped JS 'replied' predicate matches test", 'c.status === "Replied"' in H)

# ── T9: strip render contract + cap consistency + contrast fix ──
ck("T9 strip reads all 4 contract fields",
   all(k in H for k in ["c.followup_count", "c.followup_history", "c.last_sent_at", "c.next_followup_at"]))
ck("T9 UI cap (MAX_EMAILS=5) matches backend MAX_TOTAL_EMAILS", "MAX_EMAILS = 5" in H and MAX == 5)
ck("T9 progress dots render (fu-dot + fu-dots)", "fu-dot" in H and "fu-dots" in H)
ck("T9 badges: complete + replied + counts", "Sequence complete" in H and "follow-ups sent" in H and 'badgeClass = "replied"' in H)
ck("T9 history toggle wired", "function toggleFuHistory" in H and "View history" in H)
ck("T9 filter chips + counts wired", all(x in H for x in ["fc-all", "fc-followed", "fc-scheduled", "fc-replied"]))
ck("T9 sent-message box uses light theme (black text, no dark bg)",
   "background: rgba(0,0,0,0.25)" not in H and "color: #ccc" not in H)

# cleanup
try: os.remove(jf[1])
except OSError: pass
print("=" * 72)
print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print("FINDINGS:"); [print("  -", f) for f in findings]
print("=" * 72)
