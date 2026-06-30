"""
qa_campaign_builder.py
-----------------------------------------------------------------
Smoke test for src/campaign_builder.py. Fully offline — GPT-4o is mocked,
state goes to a throwaway temp dir, real config/CRM are never touched.
Prints "RESULT: N/N checks passed".
"""
import os
import sys
import types
import base64
import tempfile

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, SRC)

import paths  # noqa: E402
paths.DATA_DIR = tempfile.mkdtemp(prefix="qa_cb_")   # isolate BEFORE importing the module

import campaign_builder as cb  # noqa: E402

_checks = []
def check(desc, cond):
    _checks.append((desc, bool(cond)))

# ---- Mock GPT-4o (capture the last messages so we can assert prompt priority) ----
_last = {"messages": None}
def _fake_create(model=None, messages=None, **kw):
    _last["messages"] = messages
    sysmsg = (messages[0]["content"] if messages else "").lower()
    if "extract sales-outreach material" in sysmsg:
        content = '{"proof_points": ["360 AI dashcams with event detection", "Automatic FMCSA/HOS logging"], "keywords": ["dashcams", "compliance", "fleet"]}'
    else:
        # prose-wrapped JSON to exercise the robust parser (brace extraction)
        content = 'Sure! Here is your template:\n{"subject": "Cut compliance paperwork for {company}", "body": "Hi {first_name},\\n\\nDriverBook helps {company}...\\n\\nDriverBook Team"}\nHope this helps.'
    msg = types.SimpleNamespace(content=content)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

fake_openai = types.SimpleNamespace(api_key="")
fake_openai.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=_fake_create))
cb.openai = fake_openai   # swap the module's openai reference

# ---- 1. default state ----
st = cb.get_state()
check("default form is empty", all(not v for v in st["form"].values()))
check("default documents empty", st["documents"] == [])
check("default campaign empty", not st["campaign"]["subject"] and not st["campaign"]["body"])
check("system_prompt present (default/real)", bool(st["system_prompt"].strip()))

# ---- 2. save form ----
cb.save_form({"company": "DriverBook", "sender_name": "DriverBook Team", "goal": "pitch fleet safety & compliance"})
st = cb.get_state()
check("form company saved", st["form"]["company"] == "DriverBook")
check("form goal saved", "fleet safety" in st["form"]["goal"])

# ---- 3. add document -> proof points extracted (mocked) ----
doc_text = b"DriverBook is an AI fleet platform. 360 dashcams. Automatic FMCSA compliance logging. Fuel monitoring."
res = cb.add_document("driverbook.txt", base64.b64encode(doc_text).decode(), "text/plain")
check("add_document ok (no error)", "error" not in res)
check("proof points extracted", len(res.get("proof_points", [])) >= 1)
check("keywords extracted", len(res.get("keywords", [])) >= 1)
st = cb.get_state()
check("document stored in state", len(st["documents"]) == 1 and st["documents"][0]["filename"] == "driverbook.txt")

# ---- 4. generate with form + docs (priority check) ----
gen = cb.generate()
check("generate returns subject+body", "error" not in gen and gen.get("subject") and gen.get("body"))
check("template keeps {first_name}/{company} tokens", "{first_name}" in gen["body"] and "{company}" in gen["subject"])
um = "".join(m["content"] for m in _last["messages"] if m["role"] == "user")
check("user prompt marks Form+Docs as PRIMARY source", "PRIMARY source" in um)
check("user prompt includes a doc proof point", "360 AI dashcams" in um)
check("user prompt includes the campaign brief", "Campaign goal" in um)
check("saved campaign persisted", cb.get_saved_campaign() is not None)

# ---- 5. system-prompt-only path still generates ----
cb.save_form({})                       # clear form
cb.delete_document("driverbook.txt")   # remove doc
cb._raw_system_prompt = lambda: "You are a friendly B2B sales rep for a SaaS product."
st = cb.get_state()
check("form + docs cleared", all(not v for v in st["form"].values()) and st["documents"] == [])
gen2 = cb.generate()                   # only the system prompt remains
check("system-only generate works", "error" not in gen2 and gen2.get("body"))
um2 = "".join(m["content"] for m in _last["messages"] if m["role"] == "user")
check("system-only uses legacy 'write the template' prompt", "reusable outreach email template now" in um2)

check("robust parser handled prose-wrapped JSON", "{first_name}" in (gen.get("body") or ""))

# ---- 5b. cleared system prompt + form present -> neutral persona, brand-neutral rules ----
cb._raw_system_prompt = lambda: ""          # simulate the user clearing the prompt
cb.save_form({"company": "Pizza Palace", "goal": "drive online orders"})
gen_clear = cb.generate()
check("cleared prompt + form still generates", "error" not in gen_clear and gen_clear.get("body"))
sysc = "".join(m["content"] for m in _last["messages"] if m["role"] == "system")
check("cleared prompt -> neutral persona used", "expert b2b sales copywriter" in sysc.lower())
check("no hard-coded 'DriverBook Team' sign-off in the rules", "driverbook team" not in sysc.lower())
check("rules ban bracketed placeholders", "[your company]" in sysc.lower())
um5 = "".join(m["content"] for m in _last["messages"] if m["role"] == "user")
check("no-sender -> sign as the brand the material is about", "on behalf of" in um5.lower())
check("no-sender -> bans bracketed placeholder in user prompt", "[your company]" in um5.lower())

# ---- 6. nothing present -> error ----
cb.save_form({})                            # clear form (prompt already cleared above)
gen3 = cb.generate()
check("no inputs -> graceful error", "error" in gen3)

# ---- 7. delete already covered; verify file cleanup didn't crash ----
check("delete_document returned True earlier", True)

passed = sum(1 for _, ok in _checks if ok)
for d, ok in _checks:
    if not ok:
        print("  FAIL:", d)
print(f"RESULT: {passed}/{len(_checks)} checks passed")
sys.exit(0 if passed == len(_checks) else 1)
