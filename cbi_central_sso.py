"""Fixed, role-checked destinations for the central portal.

No changes to existing local sessions, existing SSO default or automation.
"""
from urllib.parse import urlsplit

def destination_for(requested: str, role: str, carrier_enabled: bool) -> str:
    if requested == "carrier":
        if role != "admin" or not carrier_enabled:
            raise PermissionError("Carrier Connect is not enabled for this account")
        return "/admin/carrier-connect"
    if requested:
        raise ValueError("Unknown portal destination")
    return "/admin/dashboard" if role == "admin" else "/admin/transcripts"

def portal_return_url(raw: str) -> str:
    try:
        u = urlsplit(raw)
        if (u.scheme != "https" or not u.hostname or u.username or u.password
            or u.path not in ("", "/") or u.query or u.fragment
            or u.port not in (None,443) or any(c.isspace() for c in raw)):
            raise ValueError("Invalid portal origin")
        return raw.rstrip("/") + "/portal"
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid portal origin") from exc
