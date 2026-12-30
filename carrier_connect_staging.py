"""Standalone Carrier Connect test service; never import the production app or database."""
import os
import hmac
import re
import time
from collections import deque
from datetime import date
from threading import Lock
from typing import Literal, Optional
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

app = FastAPI(title="CBI Carrier Connect Staging", docs_url=None, redoc_url=None, openapi_url=None)
recent = deque()
lock = Lock()
DEPARTMENTS = {"Commercial auto policy servicing", "Agent services", "Billing", "Personal auto policy servicing"}

class PolicyRequest(BaseModel):
    action: Literal["lookup", "start"]
    customerId: str = Field(pattern=r"^[0-9]{1,18}$")
    policyKey: Optional[str] = Field(default=None, pattern=r"^policy:[0-9]{1,18}$")
    department: Optional[str] = None
    confirmed: bool = False

def authorize(value):
    expected = os.getenv("CBI_CARRIER_CONNECT_KEY", "")
    if len(expected) < 32:
        raise HTTPException(503, "Not configured")
    if not value or not hmac.compare_digest(value.encode(), expected.encode()):
        raise HTTPException(401, "Not authenticated")
    now = time.monotonic()
    with lock:
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= 20:
            raise HTTPException(429, "Rate limit exceeded")
        recent.append(now)

def as_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None

def eligible(records, names):
    accepted, seen, duplicates = [], set(), set()
    today = date.today()
    for p in records:
        number = str(p.get("number") or "").strip()
        pid = str(p.get("policy_id") or "")
        carrier = str(p.get("carrier") or "").strip().casefold()
        start, end = as_date(p.get("effective")), as_date(p.get("expires"))
        if not (carrier in names and p.get("active") is True and str(p.get("status") or "").casefold() == "active" and start and end and start <= today <= end and re.fullmatch(r"[0-9]{1,18}", pid) and re.fullmatch(r"[-A-Za-z0-9 ]{5,40}", number)):
            continue
        key = "policy:" + pid
        if key in seen:
            duplicates.add(key)
        seen.add(key)
        label = str(p.get("type") or "Policy")[:80] + " · ••••" + number[-4:] + " · " + end.isoformat()
        accepted.append({"key": key, "number": number, "label": label})
    return [p for p in accepted if p["key"] not in duplicates]

@app.get("/healthz")
def health():
    return {"ok": True, "service": "carrier-connect-staging", "mode": os.getenv("CBI_CARRIER_CONNECT_MODE", "synthetic")}

@app.post("/api/carrier-connect/policies")
def lookup(payload: PolicyRequest, response: Response, x_cbi_carrier_connect_key: Optional[str] = Header(default=None)):
    authorize(x_cbi_carrier_connect_key)
    response.headers["Cache-Control"] = "no-store"
    mode = os.getenv("CBI_CARRIER_CONNECT_MODE", "synthetic")
    if payload.action == "start" and (not payload.confirmed or not payload.policyKey or payload.department not in DEPARTMENTS):
        raise HTTPException(400, "Explicit selection and confirmation required")
    if mode == "synthetic":
        records = [{"policy_id": 11, "number": "TEST-123456", "type": "Synthetic test policy", "carrier": "Progressive", "status": "Active", "active": True, "effective": "2020-01-01", "expires": "2099-12-31"}] if payload.customerId == "1" else []
        names = {"progressive"}
    elif mode == "read-only":
        allowed = {v.strip() for v in os.getenv("CBI_CARRIER_CONNECT_TEST_CUSTOMERS", "").split("|") if v.strip()}
        if payload.customerId not in allowed:
            raise HTTPException(403, "Customer not approved for this test")
        names = {v.strip().casefold() for v in os.getenv("CBI_PROGRESSIVE_CARRIER_NAMES", "").split("|") if v.strip()}
        if not names:
            raise HTTPException(503, "Approved carriers not configured")
        try:
            from zoom_agency_utils import list_agency_zoom_policies
            records = list_agency_zoom_policies(payload.customerId)
        except Exception:
            raise HTTPException(502, "AgencyZoom policy lookup failed") from None
    else:
        raise HTTPException(503, "Invalid deployment mode")
    policies = eligible(records, names)
    if payload.action == "lookup":
        return {"ok": True, "policies": [{"key": p["key"], "label": p["label"]} for p in policies]}
    selected = next((p for p in policies if p["key"] == payload.policyKey), None)
    if selected is None:
        raise HTTPException(404, "Selected policy is not eligible")
    return {"ok": True, "policyNumber": selected["number"]}


# Isolated web preview; old API and production database remain unchanged.
from carrier_connect_portal import register_staging_preview

def web_search(query):
    from zoom_agency_utils import search_agency_zoom_customers
    return search_agency_zoom_customers(query)

def web_policies(customer_id):
    from zoom_agency_utils import list_agency_zoom_policies
    return list_agency_zoom_policies(customer_id)

register_staging_preview(app, web_search, web_policies)
