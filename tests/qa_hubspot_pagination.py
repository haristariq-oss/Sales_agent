"""QA for HubSpot internal pagination: fetch_contacts must page in chunks of 100
to satisfy a large daily target (500), advance the offset cursor across days, and
stop gracefully at end-of-data / missing token / mid-stream API error.
Mocks hubspot._fetch_page so no network is touched.
"""
import sys
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import hubspot

results = []
def ck(n, c, e=""):
    c = bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print("        " + e)

TOTAL = 530          # pretend HubSpot has 530 contacts
calls = {"n": 0}
def fake_page(limit, after):
    calls["n"] += 1
    off = int(after or 0)
    page = [{"id": str(i), "email": f"p{i}@x.com", "name": f"P{i}",
             "company": "", "title": "", "industry": "", "city": "", "country": ""}
            for i in range(off, min(off + int(limit), TOTAL))]
    nxt = str(off + len(page)) if off + len(page) < TOTAL else None
    return page, nxt, True

hubspot._token = lambda: "tok"
hubspot._fetch_page = fake_page

print("=" * 70); print("HUBSPOT PAGINATION QA (500/day via 100-record chunks)"); print("=" * 70)

# T1 — day 1: 500 in one call, 5 chunks of 100, cursor -> 500
calls["n"] = 0
rows, nxt = hubspot.fetch_contacts(limit=500, after=0)
ck("T1 day-1 returns 500 contacts", len(rows) == 500, f"got {len(rows)}")
ck("T1 paged in exactly 5 requests (5x100)", calls["n"] == 5, f"calls={calls['n']}")
ck("T1 ids span 0..499 (no gaps/overlap)", rows[0]["id"] == "0" and rows[-1]["id"] == "499")
ck("T1 next cursor advanced to 500", nxt == "500", f"nxt={nxt}")

# T2 — day 2: after=500 -> only 30 remain (500..529), stop at end of data
calls["n"] = 0
rows, nxt = hubspot.fetch_contacts(limit=500, after=500)
ck("T2 day-2 returns the remaining 30", len(rows) == 30, f"got {len(rows)}")
ck("T2 ids 500..529 (continues where day-1 left off)", rows[0]["id"] == "500" and rows[-1]["id"] == "529")
ck("T2 next cursor None at end of data", nxt is None, f"nxt={nxt}")

# T3 — past end -> empty (the 'no new data' path)
rows, nxt = hubspot.fetch_contacts(limit=500, after=530)
ck("T3 past end -> empty", rows == [])

# T4 — small target (<100) -> single chunk
calls["n"] = 0
rows, _ = hubspot.fetch_contacts(limit=50, after=0)
ck("T4 limit 50 -> 50 rows in 1 request", len(rows) == 50 and calls["n"] == 1, f"rows={len(rows)} calls={calls['n']}")

# T5 — limit exactly 100 -> single chunk
calls["n"] = 0
rows, _ = hubspot.fetch_contacts(limit=100, after=0)
ck("T5 limit 100 -> 1 request", len(rows) == 100 and calls["n"] == 1)

# T6 — no token -> ([], after) without any page fetch
hubspot._token = lambda: ""
calls["n"] = 0
rows, nxt = hubspot.fetch_contacts(limit=500, after=7)
ck("T6 no token -> ([], after), zero page calls", rows == [] and nxt == 7 and calls["n"] == 0)
hubspot._token = lambda: "tok"

# T7 — a mid-stream API error (empty page) stops gracefully with what we have
def flaky_page(limit, after):
    off = int(after or 0)
    if off >= 200:
        return [], None, False     # simulate API error after 200
    return ([{"id": str(i), "email": f"p{i}@x.com", "name": "", "company": "",
              "title": "", "industry": "", "city": "", "country": ""}
             for i in range(off, off + int(limit))], str(off + int(limit)), True)
hubspot._fetch_page = flaky_page
rows, nxt = hubspot.fetch_contacts(limit=500, after=0)
ck("T7 mid-stream error AFTER progress -> returns the 200 gathered, no crash", len(rows) == 200, f"got {len(rows)}")

# T8 — error on the FIRST page (nothing gathered) -> (None, after) error signal
def err_page(limit, after):
    return [], after, False
hubspot._fetch_page = err_page
rows, nxt = hubspot.fetch_contacts(limit=500, after=42)
ck("T8 first-page error -> (None, after) signals failure (not 'caught up')",
   rows is None and nxt == 42, f"rows={rows} nxt={nxt}")

print("=" * 70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("=" * 70)
