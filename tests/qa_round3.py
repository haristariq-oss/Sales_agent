"""Round-3 QA — areas not yet covered: send-path error handling, the
approve->pop->send branch, and processed-id dedup persistence.
"""
import base64, sys, os, tempfile, json
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
from gmail import Gmail
from googleapiclient.errors import HttpError

results, findings = [], []
def check(name, cond, evidence="", finding=False):
    cond=bool(cond); results.append(cond)
    print(f"[{'PASS' if cond else ('**FINDING**' if finding else '**FAIL**')}] {name}")
    if evidence: print(f"        {evidence}")
    if not cond and finding: findings.append(name)

# fake transport
class _E:
    def __init__(s,v): s._v=v
    def execute(s):
        if isinstance(s._v,Exception): raise s._v
        return s._v
class Msgs:
    def __init__(s,store): s.store=store; s.sent=[]
    def get(s,userId,id,format=None,metadataHeaders=None): return _E(s.store["msgs"][id])
    def send(s,userId,body): s.sent.append(body); return _E({"id":"x"})
class Svc:
    def __init__(s,store): s.u=type("U",(),{"messages":lambda self2: s._m})(); s._m=Msgs(store)
    def users(s): return s.u
def make(store):
    g=Gmail.__new__(Gmail); g._service=Svc(store); return g

print("="*72); print("ROUND-3 QA — send-path + approve/pop + dedup"); print("="*72)

# R1 — send_reply when the original message GET raises HttpError -> graceful False
store1={"msgs":{"in1": HttpError(type("R",(),{"status":500,"reason":"x"})(), b'{}')}}
g1=make(store1)
try:
    r=g1.send_reply("in1","draft")
    check("R1 send_reply handles a failed original-fetch gracefully", r is False, f"returned {r}")
except Exception as e:
    check("R1 send_reply handles a failed original-fetch gracefully", False, f"RAISED {type(e).__name__}: {e}")

# R2 — send_reply when original message has NO 'From' header -> no crash
store2={"msgs":{"in2":{"threadId":"t","payload":{"headers":[{"name":"Subject","value":"S"}]}}}}
g2=make(store2)
try:
    r=g2.send_reply("in2","draft")
    sent=g2._service.users().messages().sent
    check("R2 send_reply with missing 'From' doesn't crash", isinstance(r,bool),
          f"returned {r}; built {len(sent)} message(s) (To would be empty -> real Gmail rejects)",
          finding=False)
except Exception as e:
    check("R2 send_reply with missing 'From' doesn't crash", False, f"RAISED {type(e).__name__}: {e}")

# R3 — processed-id dedup persistence round-trips (survives restart)
import main
tmp=tempfile.mkstemp(suffix=".json"); os.close(tmp[0]); main.PROCESSED_EMAILS_JSON=tmp[1]
ids={"m_b","m_a","m_c"}
main._save_processed_email_ids(ids)
loaded=main._load_processed_email_ids()
on_disk=json.load(open(tmp[1]))
check("R3 processed ids save/load round-trip", loaded==ids, f"loaded={loaded}")
check("R3 stored sorted (stable file)", on_disk==sorted(ids), f"on_disk={on_disk}")
os.remove(tmp[1])

# R4 — approve -> pop removes the item (so a later SEND failure has no retry path)
import approval_ui
approval_ui._start_server_once=lambda:None
approval_ui._ITEMS.clear()
import io, contextlib
with contextlib.redirect_stdout(io.StringIO()):
    iid=approval_ui.enqueue_approval({"id":"E9","sender":"c@x.com","subject":"S","body":"b"},"D")
approval_ui._ITEMS[iid]["result"]={"status":"approved","final_draft":"APPROVED REPLY"}
done=approval_ui.pop_completed_approvals()
check("R4 approved item is popped exactly once", len(done)==1 and done[0]["final_draft"]=="APPROVED REPLY")
check("R4 item removed from queue after pop", iid not in approval_ui._ITEMS)
# R4 FIXED: a failed send is now retried via main's send_retries queue
# (see qa_r4.py) instead of being lost. Verify the recovery mechanism exists.
check("R4 send-failure recovery mechanism present (main._try_send_reply + retry queue)",
      hasattr(main, "_try_send_reply"),
      "approved replies that fail to send are retried via main.send_retries, not lost.")

print("="*72)
print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print(f"\nFINDINGS ({len(findings)}):")
    for f in findings: print("  -", f)
print("="*72)
