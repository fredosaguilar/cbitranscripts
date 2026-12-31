"""Carrier-specific IVR inputs and reviewed routes. No network, CRM, or secret access."""
from __future__ import annotations
from datetime import date
import re

US_STATES = frozenset("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())
DASH = re.compile(r"[-\u2010-\u2015\u2212]")
POLICY = re.compile(r"[A-Za-z0-9 -]{5,40}")
PROGRESSIVE_AGENT_LINE = "+18777762436"
# These facts confirm the destination and historical outcomes, NOT menu digits.
# https://www.foragentsonlylogin.progressive.com/registration/verifyinfo/registrationhelp/
ROUTE_MAP = {
    "version": "progressive-agent-v0.1-unmapped",
    "carrier": "Progressive",
    "destination": PROGRESSIVE_AGENT_LINE,
    "department": "policy_service",
    "status": "unmapped",
    "historical_candidates": [{"department":"agent_services","digit":"2","label":"Agency services",
        "source_date":"2019-11-06","source":"https://myglobalfirst.com/wp-content/uploads/2024/02/Progressive-Commercial.pdf#page=3",
        "live_verified":False}],
    "observed_outcomes": ["transfer_reported", "agent_hangup"],
    "steps": [],
}

class PolicyInputError(ValueError):
    pass

def is_progressive(carrier):
    return str(carrier or "").strip().casefold() == "progressive"

def normalized_state(value):
    state = str(value or "").strip().upper()
    if state == "WASHINGTON":
        return "WA"
    if state and state not in US_STATES:
        raise PolicyInputError("Choose a valid policy issuing state.")
    return state

def needs_state(carrier, number, authoritative_state=None):
    return is_progressive(carrier) and bool(DASH.search(str(number or ""))) and not normalized_state(authoritative_state)

def prepare_policy_number(carrier, number, *, authoritative_state=None, confirmed_state=None):
    """Apply the agency's WA Progressive IVR rule only; do not edit source records.
    State must be a trusted policy-level field or an employee-confirmed issuing state.
    """
    if not isinstance(number, str):
        raise PolicyInputError("Policy number must be a string to preserve leading zeros.")
    raw = number.strip()
    canonical = DASH.sub("-", raw)
    if not POLICY.fullmatch(canonical):
        raise PolicyInputError("Invalid policy number.")
    state = normalized_state(authoritative_state)
    confirmed = normalized_state(confirmed_state)
    if state and confirmed and state != confirmed:
        raise PolicyInputError("Confirmed state conflicts with the policy record.")
    state = state or confirmed
    changed = False
    if is_progressive(carrier) and "-" in canonical:
        if not state:
            raise PolicyInputError("Confirm the policy issuing state before dialing.")
        if state == "WA":
            base, _, suffix = canonical.partition("-")
            if not re.fullmatch(r"[0-9]{5,40}", base.strip()) or not suffix.strip():
                raise PolicyInputError("Washington Progressive policy base is ambiguous; verify it manually.")
            raw = base.strip()
            changed = True
    return raw, changed

def route_instructions(carrier, to, department, route=None, today=None):
    """Only use reviewed, fresh, exact route evidence. Never guess menu digits."""
    route = ROUTE_MAP if route is None else route
    today = today or date.today()
    fallback = ("Listen for the current menu. Respond only to an actual matching spoken option. "
                "Use the authorized policy input only if explicitly requested; never guess digits, "
                "try alternate policy numbers, or use credentials. Stay silent on hold. "
                "If the IVR changes or loops twice, stop or hand off; transfer only after a live representative assents.")
    if not (is_progressive(carrier) and to == PROGRESSIVE_AGENT_LINE
            and route.get("carrier") == "Progressive" and route.get("destination") == to
            and route.get("department") == department and route.get("status") == "reviewed"):
        return fallback
    try:
        age = (today - date.fromisoformat(route["reviewed_on"])).days
        steps = route["steps"]
        if not (0 <= age <= 30 and isinstance(steps, list) and 1 <= len(steps) <= 12):
            return fallback
        if not all(isinstance(s, dict) and isinstance(s.get("prompt"), str)
                   and 8 <= len(s["prompt"]) <= 240 and re.fullmatch(r"[0-9*#]", s.get("digit", ""))
                   and s.get("observed_twice") is True for s in steps):
            return fallback
    except (KeyError, TypeError, ValueError):
        return fallback
    return ("Use reviewed route only when its next prompt is audibly confirmed; "
            "if prompt differs, use live menu fallback. Never send a sequence blindly.\n" +
            "\n".join(f"On prompt {s['prompt']!r}, press {s['digit']} once." for s in steps)
            + "\n" + fallback)

def review_observations(first, second, *, reviewed_on, reviewer_confirmed=False):
    """Build a candidate from two independently observed public menu paths.
    Operator must explicitly confirm the paths; this never deploys or dials.
    Observation input contains only the public prompt and selected single digit.
    """
    if not reviewer_confirmed:
        raise ValueError("Independent human review required.")
    if not isinstance(first, list) or first != second or not 1 <= len(first) <= 12:
        raise ValueError("Two matching observed paths are required.")
    steps = []
    for step in first:
        if not isinstance(step, dict) or set(step) != {"prompt", "digit"}:
            raise ValueError("Only public prompt and option digit allowed.")
        prompt, digit = step["prompt"], step["digit"]
        if not isinstance(prompt, str) or not 8 <= len(prompt) <= 240 or re.search(r"\d{5,}|@|https?://", prompt):
            raise ValueError("Prompt must contain only a short, redacted menu phrase.")
        if not isinstance(digit,str) or not re.fullmatch(r"[0-9*#]",digit):
            raise ValueError("Exactly one observed keypad choice required.")
        steps.append({"prompt":prompt,"digit":digit,"observed_twice":True})
    review_date=date.fromisoformat(reviewed_on)
    if review_date>date.today():
        raise ValueError("Review date cannot be in the future.")
    return {**ROUTE_MAP,"version":f"progressive-agent-{review_date.isoformat()}",
            "status":"reviewed","reviewed_on":review_date.isoformat(),"steps":steps}


def summarize_calls(calls):
    """Aggregate sanitized stage durations/costs. No caller, customer, policy, or call IDs."""
    count=0; transferred=0; seconds=0.0; pennies=0
    for row in calls:
        if set(row) != {"result","seconds","cost_cents"}:
            raise ValueError("Only result, seconds, and integer cost cents accepted.")
        if row["result"] not in {"transfer_reported","failed","timeout","closed","unknown"}:
            raise ValueError("Unsupported call result.")
        duration=row["seconds"]; cents=row["cost_cents"]
        if type(duration) not in (int,float) or not 0 <= duration <= 3600 or type(cents) is not int or not 0 <= cents <= 100000:
            raise ValueError("Invalid duration or cost.")
        count+=1; transferred+=row["result"]=="transfer_reported";seconds+=duration;pennies+=cents
    return {"attempts":count,"reported_transfers":transferred,"mean_seconds":round(seconds/count,1) if count else None,
            "cost_per_reported_transfer_cents":round(pennies/transferred,2) if transferred else None}
