"""QA for Blocker #1 fix: atomic + thread-safe CRM writes.
Proves save_contacts is atomic (temp+replace, no leftover/corruption) and that
the shared CRM_LOCK prevents lost updates when many threads do read-modify-write.
"""
import os, sys, json, tempfile, threading
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import apollo_agent

results = []
def ck(n, c, e=""):
    c = bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print("        " + e)

jf = tempfile.mkstemp(suffix=".json"); os.close(jf[0]); apollo_agent.JSON_FILE = jf[1]

print("=" * 70); print("CRM SAFETY QA (atomic write + thread lock)"); print("=" * 70)

# 1 — save/load round-trips correctly through the atomic path
apollo_agent.save_contacts([{"email": "a@x.com", "status": "Sent"}])
ck("save+load round-trip", apollo_agent.load_contacts() == [{"email": "a@x.com", "status": "Sent"}])

# 2 — no leftover temp file after an atomic write
ck("no leftover .tmp file", not os.path.exists(jf[1] + ".tmp"))

# 3 — CRM_LOCK is reentrant (RLock) and shared (same object approval_ui uses)
got = apollo_agent.CRM_LOCK.acquire(); got2 = apollo_agent.CRM_LOCK.acquire()
ck("CRM_LOCK is reentrant (same-thread double acquire)", got and got2)
apollo_agent.CRM_LOCK.release(); apollo_agent.CRM_LOCK.release()
ck("CRM_LOCK is the exported shared lock", apollo_agent.CRM_LOCK is apollo_agent._CRM_LOCK)

# 4 — THE core fix: 5 threads x 20 read-modify-write appends, all 100 survive
#     (without the lock, interleaved load→save would silently lose updates)
apollo_agent.save_contacts([])
def worker(n):
    for i in range(20):
        with apollo_agent.CRM_LOCK:
            c = apollo_agent.load_contacts()
            c.append({"email": f"{n}-{i}@x.com", "status": "Lead Fetched"})
            apollo_agent.save_contacts(c)
threads = [threading.Thread(target=worker, args=(n,)) for n in range(5)]
[t.start() for t in threads]; [t.join() for t in threads]
final = apollo_agent.load_contacts()
ck("5 threads x20 appends -> all 100 survive (no lost updates)", len(final) == 100, f"got {len(final)}")
ck("all appended emails are unique (no overwrite)", len({c['email'] for c in final}) == 100)

# 5 — file is still valid JSON after the concurrent hammering (never half-written)
with open(jf[1], encoding="utf-8") as f:
    ck("file is valid JSON after concurrency", isinstance(json.load(f), list))

# 6 — load() tolerates a corrupt file without crashing (returns [])
with open(jf[1], "w", encoding="utf-8") as f:
    f.write("{ not valid json")
ck("corrupt file -> load_contacts returns [] (no crash)", apollo_agent.load_contacts() == [])

try:
    os.remove(jf[1])
except OSError:
    pass
print("=" * 70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("=" * 70)
