"""QA for Bug #5 fix: per-email retry/processed handling in main.
Drives the REAL main._process_campaign_email with mocked deps (no network,
no disk). Verifies: success marks processed; failure is retried (NOT dropped);
gives up after the cap (no infinite loop); a bad email doesn't block good ones.
"""
import os, io, sys, contextlib
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))

# Stub openai BEFORE importing main so no API key / network is needed at import.
import types
sys.modules.setdefault("openai", types.ModuleType("openai"))

import main

results = []
def check(name, cond, evidence=""):
    results.append(cond); print(f"[{'PASS' if cond else '**FAIL**'}] {name}")
    if evidence: print(f"        {evidence}")

# --- Mock every dependency the helper touches (no network / no disk) ---
saved = []  # ids that got persisted via _save_processed_email_ids
main._save_processed_email_ids = lambda ids: saved.append(set(ids))
main.apollo_agent.mark_contact_replied = lambda email: {"subject":"S","draft":"D","name":"N","company":"C"}
main.handle_attachments = lambda g, ed: ("", [])
main.ai_agent.generate_draft = lambda *a, **k: "DRAFT BODY"

class FakeGraph:
    def fetch_conversation_history(self, cid): return []
g = FakeGraph()

enqueued = []
FAIL_IDS = set()           # ids whose enqueue raises (simulated processing error)
def fake_enqueue(email_data, draft, original_campaign=None):
    if email_data["id"] in FAIL_IDS:
        raise RuntimeError("simulated processing failure")
    enqueued.append(email_data["id"])
main.enqueue_approval = fake_enqueue

def run(email, processed, attempts, max_attempts=3):
    with contextlib.redirect_stdout(io.StringIO()):   # silence helper's prints
        main._process_campaign_email(g, email, processed, attempts, max_attempts)

print("="*70); print("Bug #5 QA — per-email retry / processed-after-queue"); print("="*70)

# A — success: processed AFTER enqueue, attempts cleared
FAIL_IDS.clear(); enqueued.clear()
processed, attempts = set(), {}
run({"id":"e1","sender":"a@x.com"}, processed, attempts)
check("A success -> marked processed", "e1" in processed)
check("A success -> enqueued once", enqueued == ["e1"])
check("A success -> no leftover attempt counter", "e1" not in attempts)

# B — transient failure then success: retried, not dropped
enqueued.clear()
processed, attempts = set(), {}
FAIL_IDS = {"e2"}; main.enqueue_approval = fake_enqueue  # rebind closure var
def fake_enqueue_B(email_data, draft, original_campaign=None):
    if email_data["id"] in FAIL_IDS: raise RuntimeError("transient")
    enqueued.append(email_data["id"])
main.enqueue_approval = fake_enqueue_B
run({"id":"e2","sender":"a@x.com"}, processed, attempts)   # attempt 1 fails
check("B fail#1 -> NOT processed (will retry)", "e2" not in processed and attempts.get("e2")==1)
run({"id":"e2","sender":"a@x.com"}, processed, attempts)   # attempt 2 fails
check("B fail#2 -> still NOT processed", "e2" not in processed and attempts.get("e2")==2)
FAIL_IDS.clear()                                            # now it recovers
run({"id":"e2","sender":"a@x.com"}, processed, attempts)
check("B recovery -> processed + counter cleared", "e2" in processed and "e2" not in attempts)

# C — persistent failure: give up at cap, never enqueued, stops retrying
enqueued.clear()
processed, attempts = set(), {}
def fake_enqueue_C(email_data, draft, original_campaign=None):
    raise RuntimeError("permanent")
main.enqueue_approval = fake_enqueue_C
run({"id":"e3","sender":"a@x.com"}, processed, attempts, max_attempts=3)
c1 = "e3" not in processed and attempts.get("e3")==1
run({"id":"e3","sender":"a@x.com"}, processed, attempts, max_attempts=3)
c2 = "e3" not in processed and attempts.get("e3")==2
run({"id":"e3","sender":"a@x.com"}, processed, attempts, max_attempts=3)
c3 = "e3" in processed and "e3" not in attempts   # gave up -> processed
check("C persistent fail retries up to cap then gives up", c1 and c2 and c3,
      f"after 3 tries: processed={'e3' in processed}, enqueued={enqueued}")
check("C gave-up email was never enqueued", enqueued == [])

# D — batch isolation: bad email doesn't block a good one
enqueued.clear()
processed, attempts = set(), {}
FAIL_IDS = {"bad1"}
def fake_enqueue_D(email_data, draft, original_campaign=None):
    if email_data["id"] in FAIL_IDS: raise RuntimeError("bad")
    enqueued.append(email_data["id"])
main.enqueue_approval = fake_enqueue_D
for em in [{"id":"good1","sender":"a@x.com"}, {"id":"bad1","sender":"b@x.com"}]:
    run(em, processed, attempts)
check("D good email processed despite sibling failure", "good1" in processed and "good1" in enqueued)
check("D bad email left for retry (not processed)", "bad1" not in processed and attempts.get("bad1")==1)

print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*70)
