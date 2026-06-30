"""QA for the Stats screen: analytics edge cases + UI integrity (theme, tabs)."""
import os, sys, tempfile, re
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, approval_ui

results, findings = [], []
def ck(n,c,e="",finding=False):
    c=bool(c); results.append(c)
    print(f"[{'PASS' if c else ('**FINDING**' if finding else '**FAIL**')}] {n}")
    if e: print(f"        {e}")
    if not c and finding: findings.append(n)

jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]

print("="*70); print("ANALYTICS + STATS UI QA"); print("="*70)

# A1 — empty CRM -> all zeros, no divide-by-zero
apollo_agent.save_contacts([])
a = apollo_agent.compute_analytics()
ck("A1 empty CRM -> zeros, reply_rate 0.0 (no div/0)",
   a["total_leads"]==0 and a["reply_rate"]==0.0 and a["sent_campaigns"]==0 and a["by_status"]=={})
ck("A1 per_day always 14 points", len(a["per_day"])==14 and all("count" in p and "date" in p for p in a["per_day"]))

# A2 — normal mix -> correct math
apollo_agent.save_contacts([
  {"email":"a","status":"Lead Fetched"},
  {"email":"b","status":"Sent","sent_at":"2026-06-22 10:00:00","followup_history":[{"sent_at":"2026-06-22 10:00:00"},{"sent_at":"2026-06-25 10:00:00"}]},
  {"email":"c","status":"Replied","sent_at":"2026-06-21 09:00:00"},
  {"email":"d","status":"Discarded"},
])
a = apollo_agent.compute_analytics()
ck("A2 sent=2, replied=1, reply_rate=50.0, not_sent=1, discarded=1, followups=2",
   a["sent_campaigns"]==2 and a["replied"]==1 and a["reply_rate"]==50.0 and a["not_sent"]==1 and a["discarded"]==1 and a["followups_sent"]==2,
   f"a={ {k:a[k] for k in ('sent_campaigns','replied','reply_rate','not_sent','discarded','followups_sent')} }")

# A3 — MALFORMED data (corrupted JSON): missing/None status, non-list followup_history
apollo_agent.save_contacts([
  {"email":"x","status":None},
  {"email":"y"},                                   # no status key
  {"email":"z","status":"Sent","followup_history":"oops-not-a-list"},
  {"status":"Sent"},                               # no email
])
try:
    a = apollo_agent.compute_analytics()
    ck("A3 malformed data -> no crash", True)
    ck("A3 non-list followup_history not miscounted (==0, not len of string)",
       a["followups_sent"]==0, f"followups_sent={a['followups_sent']}", finding=True)
except Exception as e:
    ck("A3 malformed data -> no crash", False, f"RAISED {type(e).__name__}: {e}", finding=True)

# ── UI integrity ──────────────────────────────────────────────────────────
print("\n-- UI integrity --")
H = approval_ui.HTML_PAGE
# every visible nav-tab points at an existing view
targets = re.findall(r'class="nav-tab[^"]*"\s+data-target="([^"]+)"', H)
view_ids = set(re.findall(r'id="([a-z-]+-view)"\s+class="view-content', H))
ck("every nav tab maps to a real view", all(t in view_ids for t in targets), f"targets={targets} views={sorted(view_ids)}")
ck("exactly one active view (the default)", H.count('class="view-content active"')==1)
ck("Stats is the default active view", 'id="stats-view" class="view-content active"' in H)
ck("light theme palette in place", "color-scheme: light" in H and "--bg: #eef2f9" in H)
ck("no dark input bg leaked", "#0d1117" not in H and "#1c1f24" not in H)
ck("btn-primary keeps white text on blue", "color: #ffffff" in H)
# connector-icon: brand-colored bg badge — does its letter have an explicit light color?
m = re.search(r"\.connector-icon\s*\{([^}]*)\}", H)
ck("connector-icon letter is readable on its colored bg (explicit light color)",
   bool(m) and ("color:" in m.group(1)), f"rule={m.group(1).strip() if m else None}", finding=True)

try: os.remove(jf[1])
except OSError: pass
print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print(f"\nFINDINGS ({len(findings)}):"); [print("  -", f) for f in findings]
print("="*70)
