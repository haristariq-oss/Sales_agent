"""Round-4 QA — last untested corners of the email flow:
handle_attachments() branches + mark_as_read failure handling.
Real main.handle_attachments / gmail.Gmail.mark_as_read, mocked deps.
"""
import io, sys, contextlib
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import main
from gmail import Gmail
from googleapiclient.errors import HttpError

results=[]
def check(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")
def silent(fn,*a,**k):
    with contextlib.redirect_stdout(io.StringIO()): return fn(*a,**k)

class FakeResult:
    def __init__(s, mk, msg=None): s.is_marketing_product_document=mk; s.linkedin_message=msg
class FG:
    def __init__(s, atts, blob): s.atts=atts; s.blob=blob
    def fetch_email_attachments(s, eid): return s.atts
    def download_attachment_bytes(s, eid, aid): return s.blob

sent_dms=[]
main.send_dm.send_dm = lambda msg, **k: (sent_dms.append(msg) or True)

print("="*68); print("ROUND-4 QA — handle_attachments + mark_as_read"); print("="*68)

# P1 — no attachments -> ("", [])
g=FG([], None)
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P1 no attachments -> empty context, no messages", ctx=="" and msgs==[])

# P2 — attachment present but download returns None -> skipped, no crash
g=FG([{"id":"a","name":"f.pdf","contentType":"application/pdf"}], None)
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P2 failed download is skipped gracefully", ctx=="" and msgs==[])

# P3 — non-marketing attachment with text -> context populated, NO DM sent
sent_dms.clear()
main.marketing_campaign_agent.extract_text  = lambda fb,n,ct: "PDF BODY TEXT"
main.marketing_campaign_agent.analyze_attachment = lambda fb,n,ct: FakeResult(False)
g=FG([{"id":"a","name":"spec.pdf","contentType":"application/pdf"}], b"bytes")
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P3 non-marketing doc -> attachment text in context, no DM",
      "PDF BODY TEXT" in ctx and "spec.pdf" in ctx and msgs==[] and sent_dms==[],
      f"ctx={ctx!r}")

# P4 — marketing attachment, LinkedIn DISABLED (default): message kept for the
# email draft, but NO DM sent (LinkedIn flow gated off).
sent_dms.clear()
main.LINKEDIN_ENABLED = False
main.marketing_campaign_agent.analyze_attachment = lambda fb,n,ct: FakeResult(True, "LINKEDIN DM MSG")
g=FG([{"id":"a","name":"launch.pdf","contentType":"application/pdf"}], b"bytes")
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P4 marketing doc + LinkedIn disabled -> message kept, NO DM sent",
      msgs==["LINKEDIN DM MSG"] and sent_dms==[],
      f"msgs={msgs}, sent_dms={sent_dms}")

# P4b — same input but LinkedIn ENABLED -> DM is sent
sent_dms.clear()
main.LINKEDIN_ENABLED = True
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P4b marketing doc + LinkedIn enabled -> DM sent", sent_dms==["LINKEDIN DM MSG"],
      f"sent_dms={sent_dms}")
main.LINKEDIN_ENABLED = False  # restore disabled default

# P5 — analyze_attachment returns None (unreadable) -> skipped, no crash
main.marketing_campaign_agent.extract_text  = lambda fb,n,ct: ""
main.marketing_campaign_agent.analyze_attachment = lambda fb,n,ct: None
g=FG([{"id":"a","name":"x.bin","contentType":"application/octet-stream"}], b"bytes")
ctx,msgs = silent(main.handle_attachments, g, {"id":"E"})
check("P5 unanalyzable attachment -> skipped, no crash", ctx=="" and msgs==[])

# P6 — mark_as_read failure (HttpError) is non-fatal -> returns False, no crash
class _Modify:
    def execute(s): raise HttpError(type("R",(),{"status":500,"reason":"x"})(), b'{}')
class _Msgs:
    def modify(s,**k): return _Modify()
class _Svc:
    def users(s): return type("U",(),{"messages":lambda self2:_Msgs()})()
gm=Gmail.__new__(Gmail); gm._service=_Svc()
try:
    r=silent(gm.mark_as_read,"m")
    check("P6 mark_as_read failure is non-fatal", r is False, f"returned {r}")
except Exception as e:
    check("P6 mark_as_read failure is non-fatal", False, f"RAISED {type(e).__name__}: {e}")

print("="*68); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*68)
