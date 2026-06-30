"""QA for sync status outcomes (ok / no_new_data / error) + toast/status UI wiring."""
import os, sys, json, tempfile, inspect
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent, hubspot, approval_ui

results=[]
def ck(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")

jf=tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE=jf[1]
sf=tempfile.mkstemp(suffix=".json"); os.close(sf[0]); os.remove(sf[1]); apollo_agent.HUBSPOT_STATE_FILE=sf[1]
def fresh_state():
    try: os.remove(apollo_agent.HUBSPOT_STATE_FILE)
    except OSError: pass

print("="*68); print("SYNC STATUS + TOAST WIRING QA"); print("="*68)

# ok — new contacts imported
hubspot._token = lambda: "tok"
fresh_state(); apollo_agent.save_contacts([])
hubspot.fetch_contacts = lambda limit=10, after=None: ([{"id":"1","name":"A","email":"a@x.com"}], None)
s = apollo_agent.sync_hubspot_contacts(force=True)
ck("ok: new contact -> status 'ok', imported 1, message", s.get("status")=="ok" and s["imported"]==1 and bool(s.get("message")))

# no_new_data — empty page (end of list)
fresh_state(); apollo_agent.save_contacts([])
hubspot.fetch_contacts = lambda limit=10, after=None: ([], None)
s = apollo_agent.sync_hubspot_contacts(force=True)
ck("empty page -> status 'no_new_data'", s.get("status")=="no_new_data" and s["imported"]==0 and "no new data" in s["message"].lower())

# no_new_data — page returned but all already in CRM (dupes)
fresh_state(); apollo_agent.save_contacts([{"email":"a@x.com","status":"Lead Fetched"}])
hubspot.fetch_contacts = lambda limit=10, after=None: ([{"id":"1","name":"A","email":"a@x.com"}], None)
s = apollo_agent.sync_hubspot_contacts(force=True)
ck("all-dupes page -> status 'no_new_data'", s.get("status")=="no_new_data" and s["imported"]==0)

# error — no token (clear message, doesn't masquerade as 'no new data')
fresh_state(); hubspot._token = lambda: ""
s = apollo_agent.sync_hubspot_contacts(force=True)
ck("no token -> status 'error' with token message", s.get("status")=="error" and "token" in s["message"].lower())
hubspot._token = lambda: "tok"

# transient fetch error (None) -> status 'error', does NOT stamp last_run_at so
# the scheduler retries soon instead of treating a blip as 'all caught up'
fresh_state(); apollo_agent.save_contacts([])
hubspot.fetch_contacts = lambda limit=10, after=None: (None, after)
s = apollo_agent.sync_hubspot_contacts(force=True)
st_err = json.load(open(apollo_agent.HUBSPOT_STATE_FILE)) if os.path.exists(apollo_agent.HUBSPOT_STATE_FILE) else {}
ck("transient fetch error -> status 'error', last_run_at NOT stamped",
   s.get("status")=="error" and "last_run_at" not in st_err, f"summary={s}, state={st_err}")

# last_result persisted (so /api/hubspot/status + the daily-sync card can show it)
fresh_state(); apollo_agent.save_contacts([])
hubspot.fetch_contacts = lambda limit=10, after=None: ([{"id":"2","name":"B","email":"b@x.com"}], None)
apollo_agent.sync_hubspot_contacts(force=True)
st = json.load(open(apollo_agent.HUBSPOT_STATE_FILE))
ck("last_result persisted for the dashboard", st.get("last_result", {}).get("status")=="ok")

# ── UI wiring ──
H = approval_ui.HTML_PAGE
ck("toast system present (container + showToast)", "#toast-container" in H and "function showToast" in H)
ck("sync button uses toasts (loading -> result)", "showToast(\"Syncing leads from HubSpot" in H and "toast.success(" in H and "toast.info(" in H)
ck("loading persists until draft generated (awaits loadCampaignPreview)", "await loadCampaignPreview()" in H)
ck("daily-sync outcome surfaced (loadHubspotStatus)", "function loadHubspotStatus" in H and "/api/hubspot/status" in H)
gsrc = inspect.getsource(approval_ui.ApprovalRequestHandler._dispatch_get)
psrc = inspect.getsource(approval_ui.ApprovalRequestHandler._dispatch_post)
ck("GET /api/hubspot/status endpoint", "/api/hubspot/status" in gsrc)
ck("POST /api/hubspot/sync is synchronous (returns summary)", "sync_hubspot_contacts(force=True)" in psrc and "self._send(200, summary)" in psrc)

for p in (jf[1], apollo_agent.HUBSPOT_STATE_FILE):
    try: os.remove(p)
    except OSError: pass
print("="*68); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*68)
