"""QA harness for the email flows after the Gmail migration.
Drives the REAL gmail.Gmail methods with a fake Gmail API `service` object
(no network, no OAuth) plus the live main-loop filter/dedup logic.
Each check prints PASS/FAIL/BUG with evidence.
"""
import base64, sys, traceback
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))

from gmail import Gmail

def b64u(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode()

# ---- Fake Gmail API service (method-chaining) ---------------------------
class _Exec:
    def __init__(self, val): self._val = val
    def execute(self): return self._val

class FakeMessages:
    def __init__(self, store): self.store = store; self.sent = []
    def list(self, **kw): return _Exec(self.store.get("list", {"messages": []}))
    def get(self, userId, id, format=None, metadataHeaders=None):
        return _Exec(self.store["msgs"][id])
    def send(self, userId, body): self.sent.append(body); return _Exec({"id": "sent1", "threadId": body.get("threadId","t")})
    def modify(self, userId, id, body): return _Exec({"id": id})
    def attachments(self): return self
    # attachments().get(...)
    def _att_get(self): pass
class FakeAttach:
    def __init__(self, data): self.data = data
    def get(self, userId, messageId, id): return _Exec({"data": self.data})

class FakeUsers:
    def __init__(self, store): self._m = FakeMessages(store); self._store = store
    def messages(self): return self._m
    def threads(self):
        outer = self
        class T:
            def get(self, userId, id, format=None): return _Exec(outer._store["threads"][id])
        return T()
    def getProfile(self, userId): return _Exec(self._store.get("profile", {"emailAddress":"me@x.com"}))
class FakeService:
    def __init__(self, store): self._u = FakeUsers(store)
    def users(self): return self._u

def make(store):
    g = Gmail.__new__(Gmail)
    g._service = FakeService(store)
    # patch attachments().get to return canned data per test where needed
    return g

results = []
def check(name, cond, evidence=""):
    tag = "PASS" if cond else "**BUG/FAIL**"
    results.append(cond)
    print(f"[{tag}] {name}")
    if evidence: print(f"        {evidence}")

print("="*70); print("EMAIL FLOW QA"); print("="*70)

# T1 — plain text parse, bare sender, conversation_id alias
msg_plain = {"id":"m1","threadId":"t1","labelIds":["INBOX","UNREAD"],"snippet":"s",
  "payload":{"mimeType":"text/plain",
    "headers":[{"name":"From","value":"Jane Doe <jane@acme.com>"},
               {"name":"Subject","value":"Re: Quote"},
               {"name":"Date","value":"Mon, 22 Jun 2026 10:00:00 +0000"}],
    "body":{"data": b64u("Hello, please send pricing.")}}}
g = make({})
p = g._parse_message(msg_plain)
check("T1 sender is bare email", p["sender"]=="jane@acme.com", f"sender={p['sender']!r}")
check("T1 conversation_id == threadId", p["conversation_id"]=="t1" and p["thread_id"]=="t1")
check("T1 body decoded", p["body"]=="Hello, please send pricing.", f"body={p['body']!r}")
check("T1 is_read False when UNREAD", p["is_read"] is False)

# T2 — HTML-only email (no text/plain part)
msg_html = {"id":"m2","threadId":"t2","labelIds":["INBOX"],"snippet":"s",
  "payload":{"mimeType":"multipart/alternative",
    "headers":[{"name":"From","value":"bob@acme.com"},{"name":"Subject","value":"Hi"}],
    "parts":[{"mimeType":"text/html","body":{"data": b64u("<html><body><p>Hello <b>there</b></p><a href='x'>link</a></body></html>")}}]}}
p2 = g._parse_message(msg_html)
html_clean = ("<" not in p2["body"])
check("T2 HTML email body is stripped to text", html_clean, f"body={p2['body']!r}")

# T2b — top-level HTML-only message (no parts) used to return EMPTY body
msg_html_top = {"id":"m2b","threadId":"t2b","labelIds":["INBOX"],
  "payload":{"mimeType":"text/html",
    "headers":[{"name":"From","value":"c@acme.com"},{"name":"Subject","value":"Hi"}],
    "body":{"data": b64u("<div>Quote for <b>50 units</b> &amp; shipping</div>")}}}
p2b = g._parse_message(msg_html_top)
check("T2b top-level HTML message yields text (was empty)",
      p2b["body"] and "<" not in p2b["body"] and "&amp;" not in p2b["body"],
      f"body={p2b['body']!r}")

# T2c — script/style contents removed, entities decoded
msg_html_noise = {"id":"m2c","threadId":"t2c","labelIds":["INBOX"],
  "payload":{"mimeType":"text/html",
    "headers":[{"name":"From","value":"c@acme.com"}],
    "body":{"data": b64u(
       "<html><head><style>.x{color:red}</style>"
       "<script>var a=1;</script></head>"
       "<body><p>Hi&nbsp;there</p><p>Best,&#39;Team&#39;</p></body></html>")}}}
p2c = g._parse_message(msg_html_noise)
ok2c = ("color:red" not in p2c["body"] and "var a" not in p2c["body"]
        and "&nbsp;" not in p2c["body"] and "&#39;" not in p2c["body"]
        and "Hi there" in p2c["body"])
check("T2c script/style dropped + entities decoded", ok2c, f"body={p2c['body']!r}")

# T3 — unpadded base64 body (a documented Gmail quirk)
unpadded = b64u("Hi")  # 'SGk=' -> strip padding to simulate Gmail omission
unpadded = unpadded.rstrip("=")
msg_unpadded = {"id":"m3","threadId":"t3","labelIds":["INBOX"],
  "payload":{"mimeType":"text/plain",
    "headers":[{"name":"From","value":"x@acme.com"},{"name":"Subject","value":"S"}],
    "body":{"data": unpadded}}}
try:
    p3 = g._parse_message(msg_unpadded)
    check("T3 unpadded base64 decodes safely", p3["body"]=="Hi", f"body={p3['body']!r}")
except Exception as e:
    check("T3 unpadded base64 decodes safely", False, f"RAISED {type(e).__name__}: {e}")

# T3b — does it propagate out of fetch_recent_emails (only HttpError caught)?
store = {"list":{"messages":[{"id":"m3"}]}, "msgs":{"m3":msg_unpadded}}
g3 = make(store)
try:
    out = g3.fetch_recent_emails(top=10)
    check("T3b malformed email doesn't crash batch fetch", True, f"returned {len(out)} msg(s)")
except Exception as e:
    check("T3b malformed email doesn't crash batch fetch", False,
          f"fetch_recent_emails RAISED {type(e).__name__}: {e} (one bad email kills the whole poll)")

# T4 — nested attachment (inside multipart/mixed -> nested part)
msg_nested_att = {"id":"m4","threadId":"t4","labelIds":["INBOX"],
  "payload":{"mimeType":"multipart/mixed",
    "headers":[{"name":"From","value":"x@acme.com"},{"name":"Subject","value":"S"}],
    "parts":[
      {"mimeType":"multipart/alternative","parts":[
         {"mimeType":"text/plain","body":{"data": b64u("see attached")}},
         {"mimeType":"application/pdf","filename":"deep.pdf","body":{"attachmentId":"AID_DEEP","size":100}},
      ]},
    ]}}
store4 = {"msgs":{"m4":msg_nested_att}}
g4 = make(store4)
atts = g4.fetch_email_attachments("m4")
check("T4 nested attachment is found", len(atts)==1,
      f"found {len(atts)} (nested PDF missed if 0)")
check("T4 has_attachments true for nested", g4._has_attachments(msg_nested_att["payload"]) is True,
      f"_has_attachments={g4._has_attachments(msg_nested_att['payload'])}")

# T4b — deeply nested attachment (mixed -> mixed -> alternative -> pdf), 2 attachments
msg_deep = {"id":"m4b","threadId":"t4b","labelIds":["INBOX"],
  "payload":{"mimeType":"multipart/mixed","headers":[{"name":"From","value":"x@acme.com"}],
    "parts":[
      {"mimeType":"multipart/mixed","parts":[
         {"mimeType":"multipart/alternative","parts":[
            {"mimeType":"text/plain","body":{"data": b64u("body")}},
            {"mimeType":"text/html","body":{"data": b64u("<p>body</p>")}},
         ]},
         {"mimeType":"application/pdf","filename":"deep1.pdf","body":{"attachmentId":"A1","size":10}},
      ]},
      {"mimeType":"image/png","filename":"logo.png","body":{"attachmentId":"A2","size":20}},
    ]}}
g4b = make({"msgs":{"m4b":msg_deep}})
deep = g4b.fetch_email_attachments("m4b")
check("T4b deeply nested attachments all found", {a["name"] for a in deep}=={"deep1.pdf","logo.png"},
      f"found={[a['name'] for a in deep]}")

# T5 — top-level attachment (positive control)
msg_top_att = {"id":"m5","threadId":"t5","labelIds":["INBOX"],
  "payload":{"mimeType":"multipart/mixed",
    "headers":[{"name":"From","value":"x@acme.com"}],
    "parts":[
      {"mimeType":"text/plain","body":{"data": b64u("hi")}},
      {"mimeType":"application/pdf","filename":"top.pdf","body":{"attachmentId":"AID_TOP","size":50}},
    ]}}
g5 = make({"msgs":{"m5":msg_top_att}})
check("T5 top-level attachment found (control)", len(g5.fetch_email_attachments("m5"))==1)

# T7 — send_reply addresses the original sender + threads
store7 = {"msgs":{"in1":{"threadId":"tX","payload":{"headers":[
    {"name":"From","value":"cust@buyer.com"},{"name":"Subject","value":"Pricing?"},
    {"name":"Message-ID","value":"<abc@buyer.com>"}]}}}}
g7 = make(store7)
ok = g7.send_reply("in1", "Here is your pricing.")
sent = g7._service.users().messages().sent[-1]
raw = base64.urlsafe_b64decode(sent["raw"]).decode()
check("T7 send_reply returns True", ok is True)
check("T7 reply To = original sender", "cust@buyer.com" in raw, f"threadId={sent.get('threadId')!r}")
check("T7 reply keeps threadId", sent.get("threadId")=="tX")
check("T7 subject prefixed Re:", "Subject: Re: Pricing?" in raw)

# T8 — campaign-recipient filter (live main-loop expression)
campaign_recipients = {"jane@acme.com": {}, "bob@buyer.com": {}}
def passes_filter(email, processed):
    return (email.get("id") and email.get("id") not in processed
            and (email.get("sender") or "").lower() in campaign_recipients)
e_match   = {"id":"a","sender":"jane@acme.com"}
e_caps    = {"id":"b","sender":"JANE@ACME.COM"}   # case
e_nomatch = {"id":"c","sender":"random@spam.com"}
e_dup     = {"id":"a","sender":"jane@acme.com"}
check("T8 known recipient passes", passes_filter(e_match, set()))
check("T8 case-insensitive match", passes_filter(e_caps, set()))
check("T8 unknown sender ignored", not passes_filter(e_nomatch, set()))
check("T8 already-processed id skipped", not passes_filter(e_dup, {"a"}))

# T9 — conversation history ordering + empty guard
store9 = {"threads":{"t9":{"messages":[
   {"id":"h1","threadId":"t9","payload":{"headers":[{"name":"From","value":"a@x.com"},{"name":"Date","value":"d1"}],"mimeType":"text/plain","body":{"data":b64u("first")}}},
   {"id":"h2","threadId":"t9","payload":{"headers":[{"name":"From","value":"me@x.com"},{"name":"Date","value":"d2"}],"mimeType":"text/plain","body":{"data":b64u("second")}}},
]}}}
g9 = make(store9)
hist = g9.fetch_conversation_history("t9")
check("T9 history returns all msgs in order", [h["body"] for h in hist]==["first","second"])
check("T9 empty thread_id -> []", g9.fetch_conversation_history("")==[])

# T10 — download_attachment_bytes urlsafe + unpadded
g10 = make({})
class _AttExec:
    def get(self, userId, messageId, id): return _Exec({"data": b64u("PDFBYTES").rstrip("=")})
# monkeypatch attachments()
g10._service.users().messages().attachments = lambda: _AttExec()
try:
    data = g10.download_attachment_bytes("m","aid")
    check("T10 attachment unpadded decode", data==b"PDFBYTES", f"got {data!r}")
except Exception as e:
    check("T10 attachment unpadded decode", False, f"RAISED {type(e).__name__}: {e}")

print("="*70)
print(f"RESULT: {sum(results)}/{len(results)} checks passed")
print("="*70)
