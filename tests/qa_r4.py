"""QA for R4 fix: an approved reply that fails to send is retried (not lost),
and given up after the cap. Drives the REAL main._try_send_reply; the cycle
loop mirrors main()'s retry/append logic exactly.
"""
import io, sys, contextlib
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import main

results=[]
def check(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")
def silent(fn,*a,**k):
    with contextlib.redirect_stdout(io.StringIO()): return fn(*a,**k)

class FakeGraph:
    def __init__(s, succeed_on=1, always_fail=False, raises=False):
        s.calls=0; s.read=[]; s.succeed_on=succeed_on; s.always_fail=always_fail; s.raises=raises
    def send_reply(s, mid, body):
        s.calls+=1
        if s.raises: raise RuntimeError("transient boom")
        if s.always_fail: return False
        return s.calls >= s.succeed_on
    def mark_as_read(s, mid): s.read.append(mid)

MAX=3
def cycle(graph, send_retries, new_action=None):
    """Mirror of main()'s loop: drain retries, then handle a fresh approval."""
    still=[]
    for r in send_retries:
        if silent(main._try_send_reply, graph, r["email_data"], r["final_draft"]): continue
        r["attempts"]+=1
        if r["attempts"]>=MAX: pass          # give up
        else: still.append(r)
    send_retries[:] = still
    if new_action:
        ed=new_action["email_data"]
        if new_action["approved"] and new_action.get("final_draft"):
            if not silent(main._try_send_reply, graph, ed, new_action["final_draft"]):
                send_retries.append({"email_data":ed,"final_draft":new_action["final_draft"],"attempts":1})

print("="*68); print("R4 QA — approved reply not lost on send failure"); print("="*68)

# S1 — _try_send_reply success -> True + marks read
g=FakeGraph(succeed_on=1)
ok=silent(main._try_send_reply, g, {"id":"m1"}, "draft")
check("S1 success -> True and marks inbound read", ok is True and g.read==["m1"])

# S2 — send returns False -> False, does NOT mark read
g=FakeGraph(always_fail=True)
ok=silent(main._try_send_reply, g, {"id":"m2"}, "draft")
check("S2 failure -> False, not marked read", ok is False and g.read==[])

# S3 — send_reply raises -> caught, returns False (no crash)
g=FakeGraph(raises=True)
ok=silent(main._try_send_reply, g, {"id":"m3"}, "draft")
check("S3 send_reply raising is caught -> False", ok is False and g.read==[])

# S4 — transient: fails twice then succeeds -> reply eventually sent, not lost
g=FakeGraph(succeed_on=3)
sr=[]
action={"approved":True,"final_draft":"REPLY","email_data":{"id":"E1","sender":"c@x.com"}}
cycle(g, sr, action)            # cycle1: initial send fails -> queued
c1 = len(sr)==1 and g.read==[]
cycle(g, sr)                    # cycle2: retry fails -> still queued
c2 = len(sr)==1 and sr[0]["attempts"]==2 and g.read==[]
cycle(g, sr)                    # cycle3: retry succeeds -> sent, cleared
c3 = len(sr)==0 and g.read==["E1"]
check("S4 transient failure -> retried until sent (not lost)", c1 and c2 and c3,
      f"sent_calls={g.calls}, read={g.read}")

# S5 — permanent failure -> given up after cap, no infinite loop
g=FakeGraph(always_fail=True)
sr=[]
cycle(g, sr, {"approved":True,"final_draft":"R","email_data":{"id":"E2","sender":"c@x.com"}})  # attempt1
a1=len(sr)==1
cycle(g, sr)   # attempt2
a2=len(sr)==1 and sr[0]["attempts"]==2
cycle(g, sr)   # attempt3 -> give up
a3=len(sr)==0 and g.read==[]
check("S5 permanent failure -> given up at cap (no infinite retry)", a1 and a2 and a3,
      f"attempts_made={g.calls}, queue_after={len(sr)}")

print("="*68); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*68)
