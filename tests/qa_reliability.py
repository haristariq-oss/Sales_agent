"""QA for the reliability bug fixes:
  Bug 3 — reply idempotency (no duplicate sends on retry/re-queue)
  Bug 4 — approval queue persists across restart
  Bug 6 — HubSpot cursor not reset to None at end-of-data
"""
import os, sys, tempfile, json
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import main, approval_ui, apollo_agent, hubspot

results = []
def ck(n, c, e=""):
    c = bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print("        " + e)

print("=" * 70); print("RELIABILITY FIXES QA (Bugs 3, 4, 6)"); print("=" * 70)

# ── Bug 3: reply idempotency ──
_fd, _p = tempfile.mkstemp(suffix=".json"); os.close(_fd); os.remove(_p)
main.REPLIED_EMAILS_JSON = _p
class G:
    def __init__(s, ret): s.ret = ret; s.sends = 0
    def send_reply(s, i, b): s.sends += 1; return s.ret
    def mark_as_read(s, i): pass
rid = set()
g1 = G(True);  ok1 = main._try_send_reply(g1, {"id": "E1"}, "d", rid)
ck("Bug3 first send: ok + recorded", ok1 and g1.sends == 1 and "E1" in rid)
g2 = G(True);  ok2 = main._try_send_reply(g2, {"id": "E1"}, "d", rid)
ck("Bug3 duplicate attempt SKIPPED (no 2nd send)", ok2 and g2.sends == 0)
gf = G(False); okf = main._try_send_reply(gf, {"id": "E2"}, "d", rid)
ck("Bug3 failed send not recorded (will retry)", (not okf) and "E2" not in rid)
gr = G(True);  okr = main._try_send_reply(gr, {"id": "E2"}, "d", rid)
ck("Bug3 retry after failure succeeds + records", okr and gr.sends == 1 and "E2" in rid)
os.remove(main.REPLIED_EMAILS_JSON)

# ── Bug 4: approval queue persistence ──
_fd2, _p2 = tempfile.mkstemp(suffix=".json"); os.close(_fd2); os.remove(_p2)
approval_ui.APPROVAL_QUEUE_FILE = _p2
def restart():
    with approval_ui._ITEMS_LOCK: approval_ui._ITEMS.clear()
    approval_ui._load_items_from_disk()
with approval_ui._ITEMS_LOCK:
    approval_ui._ITEMS.clear()
    approval_ui._ITEMS["a"] = {"email_data": {"id": "E1"}, "draft": "d", "event": None,
                                "result": {"status": "approved", "final_draft": "hi"}, "created_at": 1.0}
    approval_ui._ITEMS["b"] = {"email_data": {"id": "E2"}, "draft": "d2", "event": None,
                                "result": {"status": "pending", "final_draft": None}, "created_at": 2.0}
approval_ui._save_items_to_disk()
restart()
ck("Bug4 approved+pending survive restart", set(approval_ui._ITEMS) == {"a", "b"})
ck("Bug4 approved keeps status+draft", approval_ui._ITEMS["a"]["result"]["final_draft"] == "hi")
done = approval_ui.pop_completed_approvals()
ck("Bug4 pop returns approved, leaves pending", any(d["id"] == "a" for d in done) and "b" in approval_ui._ITEMS)
restart()
ck("Bug4 popped item gone after restart, pending remains", set(approval_ui._ITEMS) == {"b"})
with approval_ui._ITEMS_LOCK: approval_ui._ITEMS.clear()
os.remove(approval_ui.APPROVAL_QUEUE_FILE)

# ── Bug 6: end-of-data keeps the cursor (no restart from page 1) ──
jf = tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE = jf[1]
sf = tempfile.mkstemp(suffix=".json"); os.close(sf[0]); apollo_agent.HUBSPOT_STATE_FILE = sf[1]
hubspot._token = lambda: "tok"
apollo_agent.save_contacts([])
json.dump({"after": "CURSOR-AT-TAIL", "last_run_at": None}, open(sf[1], "w"))
# end-of-data: returns a fresh contact but next_after=None
hubspot.fetch_contacts = lambda limit=500, after=None: ([{"id": "9", "name": "Z", "email": "z9@x.com"}], None)
import io, contextlib
with contextlib.redirect_stdout(io.StringIO()):
    apollo_agent.sync_hubspot_contacts(force=True)
st = json.load(open(sf[1]))
ck("Bug6 cursor kept at tail (not reset to None)", st.get("after") == "CURSOR-AT-TAIL", f"after={st.get('after')}")
for p in (jf[1], sf[1]):
    try: os.remove(p)
    except OSError: pass

print("=" * 70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("=" * 70)
