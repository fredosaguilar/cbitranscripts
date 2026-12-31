"""Multi-carrier service dashboard; live calls opt-in, no CRM writes."""
from __future__ import annotations
import logging, os, re, time, hmac, hashlib, json
from collections import defaultdict, deque
from datetime import date
from threading import Lock
from typing import Literal
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from carrier_ivr import needs_state, prepare_policy_number, route_instructions, PolicyInputError, normalized_state

DEPARTMENTS = {"policy_service": "Policy service", "billing": "Billing", "claims": "Claims", "underwriting": "Underwriting", "agent_services": "Agent services"}
LIMIT = 24
WINDOW = 60
_recent = defaultdict(deque)
_lock = Lock()
_log = logging.getLogger("carrier_connect")

class CarrierRequest(BaseModel):
    action: Literal["search", "lookup", "validate", "start"]
    query: str = Field(default="", max_length=120)
    customerId: str = Field(default="", max_length=18)
    policyKey: str = Field(default="", max_length=32)
    department: str = Field(default="", max_length=32)
    confirmed: bool = False
    policyState: str = Field(default="", max_length=20)

def allowed_customer(customer_id, scope, approved):
    return bool(re.fullmatch(r"[0-9]{1,18}", str(customer_id or ""))) and (scope == "all" or str(customer_id) in approved)

def as_date(value):
    try: return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError): return None

def eligible(records, today=None):
    """Return strictly active, dated policies across every named carrier, with masked numbers only."""
    today = today or date.today()
    rows, seen, duplicates = [], set(), set()
    for p in records:
        carrier = str(p.get("carrier") or "").strip()
        pid = str(p.get("policy_id") or "")
        number = str(p.get("number") or "").strip()
        effective, expires = as_date(p.get("effective")), as_date(p.get("expires"))
        if not (carrier and p.get("active") is True and str(p.get("status") or "").casefold()=="active"
                and effective and expires and effective <= today <= expires
                and re.fullmatch(r"[0-9]{1,18}",pid) and re.fullmatch(r"[-A-Za-z0-9 ]{5,40}",number)):
            continue
        key = "policy:"+pid
        if key in seen: duplicates.add(key)
        seen.add(key)
        rows.append({"key":key,"carrier":carrier[:100],"line":str(p.get("type") or "Policy")[:80],
                     "masked":"••••"+number[-4:],"requiresPolicyState":needs_state(carrier,number,p.get("policy_state")),
                     "policyState":normalized_state(p.get("policy_state")),"effective":effective.isoformat(),"expires":expires.isoformat()})
    return sorted((p for p in rows if p["key"] not in duplicates), key=lambda p:(p["carrier"].casefold(),p["line"].casefold(),p["key"]))

def us_number(raw):
    """A US/Canada number as +1XXXXXXXXXX, or None. Nothing else may be a
    transfer destination, so a typo cannot run up an international call."""
    text=str(raw or "").strip()
    if not re.fullmatch(r"\+?[0-9 ().-]{10,20}",text): return None
    digits=re.sub(r"\D","",text)
    if len(digits)==10 and not text.startswith("+"): digits="1"+digits
    return "+"+digits if re.fullmatch(r"1[2-9][0-9]{2}[2-9][0-9]{6}",digits) else None

def carrier_key(name):
    return " ".join(str(name or "").split()).casefold()

def clean_notes(raw):
    """Menu tips guide the calling agent, so they must not carry account-sized numbers."""
    notes=" ".join(str(raw or "").split())
    return notes if len(notes)<=300 and not re.search(r"\d(?:[ -]?\d){4,}",notes) and "{{" not in notes else None

def parse_carriers(text):
    """Lines like 'Progressive, 877-776-2436'. Returns the carriers and the lines
    that could not be read."""
    found,bad={},[]
    for raw in str(text or "").splitlines():
        line=raw.strip()
        if not line: continue
        m=re.match(r"^(.*?[A-Za-z&.)].*?)[\s,:;\t|–—-]*((?:\+?1[ .-]?)?\(?[2-9][0-9]{2}\)?[ .-]?[0-9]{3}[ .-]?[0-9]{4})$",line)
        phone=us_number(m.group(2)) if m else None
        name=" ".join(m.group(1).split()).strip(" ,:;|-–—") if m else ""
        if not phone or not name or len(name)>100: bad.append(line[:80])
        else: found[carrier_key(name)]=(name,phone)
    return list(found.values()),bad

def dispatch(payload, *, search, policies, scope, approved, caller="", transfer=None, lines=None):
    lines=lines or {}
    if scope not in {"pilot","all"}:
        raise HTTPException(503,"Carrier Connect is not configured")
    if payload.action == "search":
        q = payload.query.strip()
        if len(q)<3: raise HTTPException(400,"Enter at least three characters")
        if scope=="pilot":
            # Do not read the full customer directory in pilot mode.
            rows = [{"id":cid,"name":name} for cid,name in approved.items()
                    if name and q.casefold() in name.casefold()]
        else:
            rows = search(q)
        result, seen = [], set()
        for c in rows:
            cid = str(c.get("id") or "")
            name = str(c.get("name") or "").strip()
            if name and allowed_customer(cid, scope, approved) and cid not in seen:
                result.append({"id":cid,"name":name[:160]})
                seen.add(cid)
                if len(result)>=20: break
        return {"ok":True,"customers":result}
    if not allowed_customer(payload.customerId,scope,approved):
        raise HTTPException(403,"Customer not enabled")
    records=list(policies(payload.customerId))
    rows=eligible(records)
    if payload.action=="lookup":
        cfg=_live_config()
        for r in rows: r["callable"]=bool(cfg) and carrier_key(r["carrier"]) in lines
        return {"ok":True,"policies":rows}
    if not payload.confirmed or payload.department not in DEPARTMENTS or not re.fullmatch(r"policy:[0-9]{1,18}",payload.policyKey):
        raise HTTPException(400,"Confirm an eligible policy and department")
    selected=[r for r in rows if r["key"]==payload.policyKey]
    if len(selected)!=1:
        raise HTTPException(404,"Policy no longer eligible")
    match=[r for r in records if "policy:"+str(r.get("policy_id"))==payload.policyKey]
    if len(match)!=1: raise HTTPException(409,"Policy no longer uniquely identified")
    try:
        ivr_number, suffix_removed=prepare_policy_number(selected[0]["carrier"],match[0].get("number"),authoritative_state=match[0].get("policy_state"),confirmed_state=payload.policyState)
    except PolicyInputError as exc: raise HTTPException(409,str(exc)) from None
    if payload.action=="start":
        return _start_call(payload, selected[0], records, caller=caller, transfer=transfer, line=lines.get(carrier_key(selected[0]["carrier"])))
    return {"ok":True,"dryRun":True,"policy":selected[0],"department":DEPARTMENTS[payload.department],"ivrPolicyMasked":"••••"+ivr_number[-4:],"waSuffixRemoved":suffix_removed}

# Live calling is OFF by default. Do not add arbitrary browser-supplied numbers:
# the outbound line comes from configuration, the carrier from the list admins
# keep in the hub, and the transfer goes to
# the number an admin saved for the signed-in person. No API key or policy data
# in logs.
AGENT_WAIT = 300     # one call per person every five minutes
POLICY_WAIT = 900    # nobody repeats the same policy and department for fifteen
_placed = {}
def _setting(name):
    # Pasted values pick up spaces and quotes that nobody can see in Railway.
    return os.getenv(name,"").strip().strip("\"'").strip()

def _live_settings():
    """The call settings, and what is wrong with them. Never includes a value."""
    problems=[]
    def need(ok,name,hint):
        if not ok: problems.append(f"{name} "+(hint if _setting(name) else "is missing"))
    key=_setting("CBI_CARRIER_RETELL_API_KEY")
    from_number=us_number(_setting("CBI_CARRIER_RETELL_FROM"))
    agent=_setting("CBI_CARRIER_RETELL_AGENT")
    need(_setting("CBI_CARRIER_LIVE_ENABLED").lower()=="true","CBI_CARRIER_LIVE_ENABLED","is not set to true")
    need(len(key)>=24,"CBI_CARRIER_RETELL_API_KEY","is too short to be a Retell key")
    need(from_number,"CBI_CARRIER_RETELL_FROM","is not a US phone number like +15095550100")
    need(re.fullmatch(r"agent_[a-zA-Z0-9]{5,80}",agent),"CBI_CARRIER_RETELL_AGENT","is not an agent ID starting with agent_")
    return (key,from_number,agent),problems

def _live_config():
    settings,problems=_live_settings()
    return None if problems else settings

def _start_call(payload, selected, records, *, caller, transfer, line):
    cfg=_live_config()
    if cfg is None:
        raise HTTPException(403,"Live carrier calls are not turned on")
    key,from_number,agent=cfg
    if not line or line["phone"]==from_number:
        raise HTTPException(403,"This carrier is not on your carrier list yet. Ask an admin to add it.")
    carrier,to=selected["carrier"],line["phone"]
    # Never fall back to somebody else's phone: the carrier would be handed to a
    # person who did not ask for the call.
    transfer=us_number(transfer)
    if not caller or not transfer or transfer in (from_number,to):
        raise HTTPException(409,"No transfer number is saved for you. Ask an admin to add it under Call Transcripts, Overview.")
    rows=[r for r in records if "policy:"+str(r.get("policy_id"))==selected["key"]]
    if len(rows)!=1: raise HTTPException(409,"Policy no longer uniquely identified")
    try:
        number,suffix_removed=prepare_policy_number(selected["carrier"],rows[0].get("number"),authoritative_state=rows[0].get("policy_state"),confirmed_state=payload.policyState)
    except PolicyInputError as exc: raise HTTPException(409,str(exc)) from None
    person=("person",caller.casefold())
    request=("policy",payload.customerId,selected["key"],payload.department)
    with _lock:
        now=time.monotonic()
        for k in [k for k,t in _placed.items() if now-t>=POLICY_WAIT]: del _placed[k]
        if person in _placed and now-_placed[person]<AGENT_WAIT:
            raise HTTPException(429,"You placed a carrier call less than five minutes ago. Wait for it to finish before placing another.")
        if request in _placed:
            raise HTTPException(429,"A call for this policy and department was placed in the last fifteen minutes.")
        _placed[person]=_placed[request]=now
    # Also covers a repeat click that lands after a restart.
    slot=int(time.time()//POLICY_WAIT)
    idempotency=hmac.new(key.encode(), f"{slot}:{caller.casefold()}:{payload.customerId}:{selected['key']}:{payload.department}".encode(),hashlib.sha256).hexdigest()
    import requests
    body={"from_number":from_number,"to_number":to,"override_agent_id":agent,
          "idempotency_key":idempotency,
          "retell_llm_dynamic_variables":{"policy_number":number,
              "department":DEPARTMENTS[payload.department],"ringcentral_number":transfer,
              "carrier_name":carrier,"policy_line":selected["line"],
              "ivr_route_instructions":route_instructions(carrier,to,payload.department)
                  +(f"\nThe agency's tip for this carrier's menu, to use only when the spoken option matches: {line['notes']}" if line.get("notes") else "")}}
    try:
        r=requests.post("https://api.retellai.com/v2/create-phone-call",json=body,
             headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},
             timeout=(5,20),allow_redirects=False)
        if 400<=r.status_code<500:
            # Refused outright, so nothing was dialled and a retry is safe.
            with _lock:
                _placed.pop(person,None); _placed.pop(request,None)
            _log.warning("Retell refused a carrier call: HTTP %s",r.status_code)
            raise HTTPException(502,"Retell refused the call, so nothing was dialed. Ask an admin to check the Retell settings.")
        if not 200<=r.status_code<300:
            raise HTTPException(502,"Retell did not accept the call. Check Call History before another attempt.")
        result=r.json()
        cid=str(result.get("call_id",""))
        if not re.fullmatch(r"call_[a-zA-Z0-9_-]{10,100}",cid):
            raise HTTPException(502,"Call result unclear. Check Retell Call History before retrying.")
    except HTTPException: raise
    except Exception:
        raise HTTPException(502,"Call result unclear. Check Retell Call History before retrying.") from None
    _log.info("Carrier call %s placed by %s",cid,caller)
    return {"ok":True,"dryRun":False,"callId":cid,"status":"submitted","transferMasked":"••••"+transfer[-4:],
            "policy":selected,"department":DEPARTMENTS[payload.department]}


def _policy_scope():
    scope=os.getenv("CBI_CARRIER_WEB_SCOPE","pilot")
    # Customer names and identifiers belong in private environment configuration only.
    pairs={}
    for pair in os.getenv("CBI_CARRIER_WEB_APPROVED_CUSTOMERS","").split("|"):
        cid, sep, name=pair.partition(":")
        if sep and re.fullmatch(r"[0-9]{1,18}",cid.strip()): pairs[cid.strip()]=name.strip()
    return scope,pairs

def _check_request(request,identity):
    # JSON plus a non-simple custom header blocks ordinary cross-site form submissions.
    if request.headers.get("x-cbi-carrier-request")!="1" or request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"Invalid request origin")
    now=time.monotonic()
    with _lock:
        q=_recent[identity]
        while q and q[0]<now-WINDOW: q.popleft()
        if len(q)>=LIMIT: raise HTTPException(429,"Too many requests; wait a moment")
        q.append(now)

def register_portal(app, templates, get_db, get_signed_in_user, search, policies, transfer_number, carrier_lines):
    """Registered separately from all transcript jobs; no database or CRM writes."""
    from jinja2 import ChoiceLoader, DictLoader
    # Dedicated template overlay; never changes the application's loader or pages.
    env = templates.env.overlay(loader=ChoiceLoader([
        DictLoader({"carrier_connect.html": PORTAL_TEMPLATE}), templates.env.loader
    ])) if templates is not None else None
    def enabled():
        return os.getenv("CBI_CARRIER_PORTAL_ENABLED", "false").lower() == "true"
    def require_enabled():
        if not enabled(): raise HTTPException(404,"Carrier Connect is disabled")
    if templates is not None:
        templates.env.globals["carrier_connect_enabled"] = enabled()

    @app.get("/admin/carrier-connect",response_class=HTMLResponse)
    def carrier_page(request: Request, db=Depends(get_db)):
        user=get_signed_in_user(request,db)
        if not user:
            return RedirectResponse("/",status_code=303)
        require_enabled()
        scope,_=_policy_scope()
        response=HTMLResponse(env.get_template("carrier_connect.html").render(request=request,scope=scope,staging=False,is_admin=getattr(request.state,"portal_role","")=="admin",live=bool(_live_config()),problems=_live_settings()[1] if getattr(request.state,"portal_role","")=="admin" else [],transfer=us_number(transfer_number(db,user.username))))
        response.headers["Cache-Control"]="no-store"
        return response

    @app.post("/api/carrier-connect/dashboard")
    def carrier_dashboard(payload: CarrierRequest, request: Request, db=Depends(get_db)):
        admin=get_signed_in_user(request,db)
        if not admin: raise HTTPException(401,"Not authenticated")
        require_enabled()
        _check_request(request,str(admin.username))
        scope,approved=_policy_scope()
        try:
            data=dispatch(payload,search=search,policies=policies,scope=scope,approved=approved,
                          caller=str(admin.username),
                          transfer=transfer_number(db,admin.username) if payload.action=="start" else None,
                          lines=carrier_lines(db) if payload.action in ("lookup","start") else None)
        except HTTPException: raise
        except Exception:
            raise HTTPException(502,"AgencyZoom lookup unavailable") from None
        return JSONResponse(data,headers={"Cache-Control":"no-store"})


PORTAL_TEMPLATE = '{% extends "base.html" %}\n{% block title %}Carrier Connect — Columbia Basin Insurance{% endblock %}\n{% block extra_css %}\n<style>.cc-page{max-width:1200px;margin:auto;padding:12px 0 40px}.cc-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:22px}.cc-heading h1{margin:0;font-size:2rem;line-height:1.2}.cc-heading p{margin:6px 0 0;opacity:.8}.cc-badge{padding:6px 12px;border:1px solid #dac998;border-radius:20px;background:#f9edc7;color:#614708;font-size:.82rem;white-space:nowrap}.cc-grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.cc-card{background:white;border:1px solid #dce2e7;border-radius:12px;padding:24px;box-shadow:0 2px 8px #172c3d08;min-width:0;color:#172c3d}.cc-step{display:flex;align-items:center;gap:10px;margin-bottom:16px}.cc-step span{display:grid;place-items:center;width:28px;height:28px;border-radius:50%;background:#eaf1f7;color:#274763;font-weight:700}.cc-card h2{font-size:1.12rem;margin:0}.cc-card label{display:block;font-size:.88rem;font-weight:600;margin:13px 0 5px}.cc-card input:not([type=checkbox]),.cc-card select{width:100%;color:#172c3d;background:#fff;border:1px solid #c7d2dd;border-radius:7px;padding:10px 12px;font:inherit;min-width:0}.cc-search{display:flex;gap:8px}.cc-card button,.cc-text-btn{border:0;border-radius:6px;background:#1b4164;color:white;font:inherit;font-weight:600;padding:10px 15px;cursor:pointer}.cc-card button:disabled,.cc-card select:disabled{opacity:.55;cursor:not-allowed}.cc-card .cc-confirm{display:flex;gap:8px;align-items:flex-start;margin:18px 0}.cc-card input[type=checkbox]{width:auto}.cc-summary dl{display:grid;grid-template-columns:100px 1fr;gap:9px 12px;margin:18px 0}.cc-summary dt,.cc-muted{color:#64778a}.cc-summary dd{margin:0;font-weight:600;overflow-wrap:anywhere}.cc-summary #status,.cc-info{background:#edf4f9;padding:12px;border-radius:6px;color:#24435d}.cc-notice{background:#eaf1f6;padding:12px 16px;border-radius:8px;margin-bottom:15px;color:#21445d}.cc-notice form{display:inline-block;margin-left:12px}.cc-text-btn{padding:5px 10px;font-size:.8rem}.cc-card :focus-visible,.cc-notice :focus-visible{outline:3px solid #e0b35d;outline-offset:2px}@media(max-width:760px){.cc-grid{grid-template-columns:1fr}.cc-heading{align-items:flex-start;flex-direction:column}.cc-card{padding:18px}}\n</style>\n{% endblock %}\n{% block content %}\n<main class="cc-page">\n    <div class="cc-heading">\n      <div><h1>Carrier Connect</h1><p>Find a customer, choose an active policy and prepare a carrier service request.</p></div>\n      <span>{% if is_admin %}<a href="/admin/carriers" style="margin-right:12px">Manage carriers</a>{% endif %}<span class="cc-badge">{% if live %}Live calling on{% else %}Read-only pilot · No live calls{% endif %}</span></span>\n    </div>\n    {% if staging %}<div class="cc-notice">Isolated Railway preview. <a href="https://columbia-basin-eo-forms-production.up.railway.app/">E&amp;O Forms</a> · <a href="https://cbitranscripts.up.railway.app/">CBI Transcripts</a><form method="post" action="/carrier-connect/logout"><button type="submit" class="cc-text-btn">Sign out of preview</button></form></div>{% endif %}\n    {% if problems %}<div class="cc-notice"><strong>Live calls are off.</strong> Only admins see this. Fix these in Railway on the Transcripts service, then deploy:<ul style="margin:8px 0 0">{% for p in problems %}<li>{{ p }}</li>{% endfor %}</ul></div>{% endif %}\n    {% if scope != \'all\' %}<div class="cc-notice">Approved customer pilot. Policies from any listed insurance carrier can be validated; full-directory search is not enabled.</div>{% endif %}\n    <div class="cc-grid">\n      <section class="cc-card"><div class="cc-step"><span>1</span><h2>Find customer</h2></div>\n        <form id="cc-search"><label for="query">Customer or business name</label><div class="cc-search"><input id="query" minlength="3" maxlength="120" required autocomplete="off" placeholder="Search AgencyZoom"><button type="submit">Search</button></div></form>\n        <label for="customer">Customer</label><select id="customer" disabled><option>Search for a customer first</option></select>\n      </section>\n      <section class="cc-card"><div class="cc-step"><span>2</span><h2>Select policy</h2></div>\n        <label for="carrier">Insurance carrier</label><select id="carrier" disabled><option>Select a customer first</option></select>\n        <label for="policy">Active policy</label><select id="policy" disabled><option>Select a carrier first</option></select>\n        <div id="policy-info" class="cc-info" hidden></div>\n      </section>\n      <section class="cc-card"><div class="cc-step"><span>3</span><h2>Prepare service request</h2></div>\n        <label for="department">Department</label><select id="department"><option value="policy_service">Policy service</option><option value="billing">Billing</option><option value="claims">Claims</option><option value="underwriting">Underwriting</option><option value="agent_services">Agent services</option></select>\n        <p class="cc-muted">{% if live %}{% if transfer %}When the carrier answers, the call is transferred to you at the number ending in {{ transfer[-4:] }}.{% else %}No transfer number is saved for you, so you cannot place calls yet. Ask an admin to add it under Call Transcripts, Overview.{% endif %}{% else %}Carrier phone routing and RingCentral transfer are not enabled in this preview.{% endif %}</p>\n        <div id="state-wrap" hidden><label for="policy-state">Confirm policy issuing state (not mailing address)</label><select id="policy-state"><option value="">Choose state</option><option value="AK">AK</option><option value="AL">AL</option><option value="AR">AR</option><option value="AZ">AZ</option><option value="CA">CA</option><option value="CO">CO</option><option value="CT">CT</option><option value="DC">DC</option><option value="DE">DE</option><option value="FL">FL</option><option value="GA">GA</option><option value="HI">HI</option><option value="IA">IA</option><option value="ID">ID</option><option value="IL">IL</option><option value="IN">IN</option><option value="KS">KS</option><option value="KY">KY</option><option value="LA">LA</option><option value="MA">MA</option><option value="MD">MD</option><option value="ME">ME</option><option value="MI">MI</option><option value="MN">MN</option><option value="MO">MO</option><option value="MS">MS</option><option value="MT">MT</option><option value="NC">NC</option><option value="ND">ND</option><option value="NE">NE</option><option value="NH">NH</option><option value="NJ">NJ</option><option value="NM">NM</option><option value="NV">NV</option><option value="NY">NY</option><option value="OH">OH</option><option value="OK">OK</option><option value="OR">OR</option><option value="PA">PA</option><option value="RI">RI</option><option value="SC">SC</option><option value="SD">SD</option><option value="TN">TN</option><option value="TX">TX</option><option value="UT">UT</option><option value="VA">VA</option><option value="VT">VT</option><option value="WA">WA</option><option value="WI">WI</option><option value="WV">WV</option><option value="WY">WY</option></select><p class="cc-muted">Washington Progressive: only the digits before the dash are sent to the IVR.</p></div><label class="cc-confirm"><input type="checkbox" id="confirm" disabled> I verified the customer, carrier and policy.</label>\n        <button id="validate" type="button" disabled>Validate service request</button>\n        {% if live and transfer %}<button id="start-call" type="button" disabled>Place carrier call</button>{% endif %}\n      </section>\n      <aside class="cc-card cc-summary" aria-label="Request summary"><h2>Request summary</h2><dl><dt>Customer</dt><dd id="summary-customer">—</dd><dt>Carrier</dt><dd id="summary-carrier">—</dd><dt>Policy</dt><dd id="summary-policy">—</dd><dt>Department</dt><dd id="summary-department">Policy service</dd></dl><p id="status" role="status" aria-live="polite">Search for a customer to start.</p></aside>\n    </div>\n</main>\n<script>\n(() => {\nconst el=id=>document.getElementById(id); let customers=[], policies=[], busy=false;\nconst message=s=>el("status").textContent=s;\nconst opts=(id,prompt,rows)=>el(id).replaceChildren(new Option(prompt,""),...rows.map(([v,label])=>new Option(label,v)));\nconst selected=()=>policies.find(p=>p.key===el("policy").value&&p.carrier===el("carrier").value);\nfunction sync(){let p=selected(); el("customer").disabled=busy||!customers.length;el("carrier").disabled=busy||!policies.length;el("policy").disabled=busy||!el("carrier").value;el("state-wrap").hidden=!p?.requiresPolicyState;el("policy-state").disabled=busy||!p?.requiresPolicyState;el("confirm").disabled=busy||!p||(p.requiresPolicyState&&!el("policy-state").value);el("department").disabled=busy;el("query").disabled=busy;el("cc-search").querySelector("button").disabled=busy;el("validate").disabled=busy||!p||!el("confirm").checked||(p.requiresPolicyState&&!el("policy-state").value);if(el("start-call"))el("start-call").disabled=el("validate").disabled||!p.callable;el("summary-customer").textContent=customers.find(c=>c.id===el("customer").value)?.name||"—";el("summary-carrier").textContent=p?.carrier||el("carrier").value||"—";el("summary-policy").textContent=p?.masked||"—";el("summary-department").textContent=el("department").selectedOptions[0].textContent;el("policy-info").hidden=!p;el("policy-info").textContent=p? p.line+" · "+p.masked+" · "+p.effective+" to "+p.expires+({{ "true" if live else "false" }}&&!p.callable?" · This carrier is not on your carrier list, so it cannot be called yet":""):"";}\nfunction clearPolicies(){el("policy-state").value="";policies=[];opts("carrier","Select a customer first",[]);opts("policy","Select a carrier first",[]);el("confirm").checked=false;}\nfunction clear(){customers=[];opts("customer","Search for a customer first",[]);clearPolicies();sync();}\nasync function api(payload){const r=await fetch("/api/carrier-connect/dashboard",{method:"POST",credentials:"same-origin",redirect:"error",cache:"no-store",headers:{"Content-Type":"application/json","X-CBI-Carrier-Request":"1"},body:JSON.stringify(payload),signal:AbortSignal.timeout(60000)});let d;try{d=await r.json()}catch{throw Error("Unable to read response.")}if(!r.ok||d.ok!==true)throw Error(typeof d.detail==="string"?d.detail:"Request failed.");return d;}\nasync function run(fn){if(busy)return;busy=true;sync();try{await fn()}catch(e){message(e.message||"Request unavailable")}finally{busy=false;sync()}}\nel("query").oninput=()=>{clear();message("Search for a customer.")};\nel("cc-search").onsubmit=e=>{e.preventDefault();run(async()=>{clear();message("Searching…");let d=await api({action:"search",query:el("query").value.trim()});customers=d.customers||[];opts("customer","Choose customer",customers.map(c=>[c.id,c.name]));message(customers.length?"Choose the correct customer.":"No matching approved customer.");})};\nel("customer").onchange=()=>{clearPolicies();sync();if(!el("customer").value)return;run(async()=>{message("Checking active policies…");let d=await api({action:"lookup",customerId:el("customer").value});policies=d.policies||[];opts("carrier","Choose carrier",[...new Set(policies.map(p=>p.carrier))].map(c=>[c,c]));message(policies.length?"Choose an insurance carrier.":"No eligible active policies found.");})};\nel("carrier").onchange=()=>{el("policy-state").value="";opts("policy","Choose policy",policies.filter(p=>p.carrier===el("carrier").value).map(p=>[p.key,p.line+" · "+p.masked+" · Expires "+p.expires]));el("confirm").checked=false;sync();};\nel("policy").onchange=()=>{el("policy-state").value="";el("confirm").checked=false;sync()};el("department").onchange=el("policy-state").onchange=()=>{el("confirm").checked=false;sync()};el("confirm").onchange=sync;\nel("validate").onclick=()=>run(async()=>{const p=selected();if(!p||!el("confirm").checked)return;message("Validating…");const d=await api({action:"validate",customerId:el("customer").value,policyKey:p.key,department:el("department").value,policyState:p.requiresPolicyState?el("policy-state").value:"",confirmed:true});el("confirm").checked=false;if(d.dryRun!==true)throw Error("Unexpected response. Contact your administrator.");message(d.waSuffixRemoved?"Validation passed. Washington suffix removed for IVR only. No call was placed.":"Validation passed. No call was placed.");});\nif(el("start-call"))el("start-call").onclick=()=>run(async()=>{const p=selected();if(!p||!el("confirm").checked)return;if(!window.confirm("Call "+p.carrier+" now and transfer the call to your phone?"))return;message("Submitting live call…");el("confirm").checked=false;const d=await api({action:"start",customerId:el("customer").value,policyKey:p.key,department:el("department").value,policyState:p.requiresPolicyState?el("policy-state").value:"",confirmed:true});if(d.dryRun!==false||!d.callId)throw Error("Call state unclear; check Retell Call History before retrying.");message("Call placed. Keep your phone free: it will ring at the number ending in "+d.transferMasked.slice(-4)+" when the carrier answers.");});\nsync();\n})();\n</script>\n{% endblock %}\n'
