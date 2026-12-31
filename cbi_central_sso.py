"""Fixed, role-checked destinations for the central portal.

No changes to existing local sessions, existing SSO default or automation.
"""
from urllib.parse import urlsplit

def destination_for(requested: str, role: str, carrier_enabled: bool) -> str:
    if requested == "carrier":
        if role not in ("admin", "agent") or not carrier_enabled:
            raise PermissionError("Carrier Connect is not enabled for this account")
        return "/admin/carrier-connect"
    if requested:
        raise ValueError("Unknown portal destination")
    return "/admin/dashboard" if role == "admin" else "/admin/transcripts"

HUB_COOKIE = "cbi_hub"
LEGACY_HUB = "https://columbia-basin-eo-forms-production.up.railway.app"

def valid_origin(raw: str | None) -> str | None:
    """A bare https origin, or None."""
    try:
        return portal_return_url(raw)[:-len("/portal")] if raw else None
    except ValueError:
        return None

def hub_origin(cookie: str | None, configured: str | None) -> str:
    """Where the shared menu's forms pages live. The forms app answers on more
    than one address and its sign-in belongs to one of them, so go back to the
    address the user came from."""
    return valid_origin(cookie) or valid_origin(configured) or LEGACY_HUB

def portal_return_url(raw: str) -> str:
    try:
        u = urlsplit(raw)
        if (u.scheme != "https" or not u.hostname or u.username or u.password
            or u.path not in ("", "/") or u.query or u.fragment
            or u.port not in (None,443) or any(c.isspace() for c in raw)):
            raise ValueError("Invalid portal origin")
        return raw.rstrip("/") + "/portal"
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Invalid portal origin") from exc
