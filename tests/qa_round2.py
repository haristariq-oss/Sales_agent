"""Round-2 ADVERSARIAL QA — new edge cases not covered by the earlier harnesses.
Probes: non-ASCII subject/body in the send path, partial-batch fetch failure,
messy model output. Real gmail.Gmail / apollo_agent funcs, mocked transport.
"""
import base64, sys, tempfile, os, io, contextlib
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
from gmail import Gmail
from googleapiclient.errors import HttpError
try:
    sys.stdout.reconfigure(encoding="utf-8"); sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass
import apollo_agent

results, findings = [], []
def check(name, cond, evidence="", finding=False):
    cond = bool(cond); results.append(cond)
    tag = "PASS" if cond else ("**FINDING**" if finding else "**FAIL**")
    print(f"[{tag}] {name}")
    if evidence: print(f"        {evidence}")
    if not cond and finding: findings.append((name, evidence))

# ---- fake Gmail transport ----
class _Exec:
    def __init__(s,v): s._v=v
    def execute(s): return s._v
class Msgs:
    def __init__(s, store): s.store=store; s.sent=[]
    def list(s,**k): return _Exec(s.store.get("list",{"messages":[]}))
    def get(s,userId,id,format=None,metadataHeaders=None):
        v = s.store["msgs"][id]
        if isinstance(v,Exception): raise v
        return _Exec(v)
    def send(s,userId,body): s.sent.append(body); return _Exec({"id":"x","threadId":body.get("threadId","t")})
class Users:
    def __init__(s,store): s.m=Msgs(store)
    def messages(s): return s.m
class Svc:
    def __init__(s,store): s.u=Users(store)
    def users(s): return s.u
def make(store):
    g=Gmail.__new__(Gmail); g._service=Svc(store); return g

print("="*72); print("ROUND-2 ADVERSARIAL QA — email send/fetch edge cases"); print("="*72)

# N1 — send_reply with NON-ASCII subject + body (intl names, accents, emoji)
store1={"msgs":{"in1":{"threadId":"tX","payload":{"headers":[
  {"name":"From","value":"José Muñoz <jose@buyer.com>"},
  {"name":"Subject","value":"Café résumé 🎉 — пример"},
  {"name":"Message-ID","value":"<abc@buyer.com>"}]}}}}
g1=make(store1)
try:
    ok=g1.send_reply("in1","Voilà — naïve café ☕ résumé, спасибо 你好")
    raw=base64.urlsafe_b64decode(g1._service.users().messages().sent[-1]["raw"])
    check("N1 send_reply with non-ASCII subject+body", ok is True and len(raw)>0,
          f"ok={ok}, raw_bytes={len(raw)}", finding=True)
except Exception as e:
    check("N1 send_reply with non-ASCII subject+body", False,
          f"RAISED {type(e).__name__}: {e}", finding=True)

# N2 — send_new_email with NON-ASCII subject (campaign/follow-up to intl lead)
g2=make({})
try:
    ok=g2.send_new_email("señor@empresa.es","Société Générale — café ☕","Bonjour, ça va? 你好")
    raw=base64.urlsafe_b64decode(g2._service.users().messages().sent[-1]["raw"])
    check("N2 send_new_email with non-ASCII subject+body", ok is True and len(raw)>0,
          f"ok={ok}, raw_bytes={len(raw)}", finding=True)
except Exception as e:
    check("N2 send_new_email with non-ASCII subject+body", False,
          f"RAISED {type(e).__name__}: {e}", finding=True)

# N2b — verify the subject is actually present/encoded (not silently dropped)
try:
    import email as _email
    raw=base64.urlsafe_b64decode(g2._service.users().messages().sent[-1]["raw"])
    parsed=_email.message_from_bytes(raw)
    subj=str(_email.header.make_header(_email.header.decode_header(parsed["Subject"])))
    check("N2b non-ASCII subject round-trips intact", subj=="Société Générale — café ☕",
          f"decoded subject={subj!r}", finding=True)
except Exception as e:
    check("N2b non-ASCII subject round-trips intact", False, f"{type(e).__name__}: {e}", finding=True)

# N3 — fetch_recent_emails when ONE message get() raises HttpError
def http_err():
    return HttpError(type("R",(),{"status":503,"reason":"busy"})(), b'{}')
goodmsg=lambda i:{"id":i,"threadId":"t","labelIds":["INBOX"],
  "payload":{"mimeType":"text/plain","headers":[{"name":"From","value":"a@x.com"},{"name":"Subject","value":"S"}],
             "body":{"data":base64.urlsafe_b64encode(b"hi").decode()}}}
store3={"list":{"messages":[{"id":"ok1"},{"id":"bad"},{"id":"ok2"}]},
        "msgs":{"ok1":goodmsg("ok1"),"bad":http_err(),"ok2":goodmsg("ok2")}}
g3=make(store3)
out=g3.fetch_recent_emails(top=10)
check("N3 one bad message does NOT drop the whole fetch batch", len(out)==2,
      f"returned {len(out)}/2 good messages (0 => whole batch lost on a single get() error)",
      finding=True)

# N4 — generate_campaign_draft with JSON + trailing prose / uppercase fence
class _M:
    def __init__(s,c): s.message=type("x",(),{"content":c})()
class _R:
    def __init__(s,c): s.choices=[_M(c)]
class FakeOpenAI:
    def __init__(s,c): s.chat=type("x",(),{"completions":type("y",(),{"create":staticmethod(lambda **k:_R(c))})()})()
fd,path=tempfile.mkstemp(suffix=".json"); os.close(fd); apollo_agent.JSON_FILE=path
apollo_agent.save_contacts([{"email":"p@x.com","name":"Pat","status":"Lead Fetched"}])
apollo_agent.openai=FakeOpenAI('Sure! Here is the email:\n{"subject":"Hi","body":"Body"}')
with contextlib.redirect_stdout(io.StringIO()):
    res=apollo_agent.generate_campaign_draft("p@x.com")
check("N4 model adds prose around JSON -> handled (parsed OR clean error)",
      ("subject" in res) or ("error" in res),
      f"result keys={list(res.keys())}", finding=True)

os.remove(path)
print("="*72)
print(f"RESULT: {sum(results)}/{len(results)} checks passed")
if findings:
    print(f"\nNEW FINDINGS ({len(findings)}):")
    for n,e in findings: print(f"  - {n}\n      {e}")
print("="*72)
