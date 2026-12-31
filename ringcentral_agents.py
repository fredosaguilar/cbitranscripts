"""Each person's direct number from RingCentral, lined up with the agent list."""
from __future__ import annotations
import logging
from carrier_connect_portal import us_number
from ringcentral_utils import ringcentral_api_get

logger = logging.getLogger(__name__)


class DirectoryError(RuntimeError):
    """Safe to show to an admin."""


def _records(path: str, params: dict) -> list[dict]:
    rows, page = [], 1
    while page <= 20:
        try:
            response = ringcentral_api_get(path, {**params, "perPage": 500, "page": page})
        except Exception:
            logger.exception("RingCentral directory lookup failed")
            raise DirectoryError("RingCentral could not be reached. Try again in a minute.") from None
        if response.status_code in (401, 403):
            logger.warning("RingCentral directory refused %s: %s", path, response.text[:300])
            raise DirectoryError("RingCentral will not share its user list with this app. "
                                 "In the RingCentral developer console, give the app the Read Accounts permission.")
        if response.status_code != 200:
            logger.warning("RingCentral directory error %s on %s", response.status_code, path)
            raise DirectoryError(f"RingCentral answered with an error ({response.status_code}). Try again in a minute.")
        body = response.json()
        rows += body.get("records") or []
        if page >= int((body.get("paging") or {}).get("totalPages") or 1):
            break
        page += 1
    return rows


def fetch_directory() -> list[dict]:
    """Enabled people with an extension: extension, name, email, direct numbers."""
    numbers: dict[str, list[str]] = {}
    for row in _records("account/~/phone-number", {"usageType": "DirectNumber"}):
        extension = str((row.get("extension") or {}).get("extensionNumber") or "")
        number = us_number(row.get("phoneNumber"))
        if row.get("usageType") == "DirectNumber" and extension and number and number not in numbers.setdefault(extension, []):
            numbers[extension].append(number)
    people = []
    for row in _records("account/~/extension", {"type": "User", "status": "Enabled"}):
        extension = str(row.get("extensionNumber") or "")
        if extension and row.get("type") == "User" and row.get("status") == "Enabled":
            people.append({"extension": extension, "name": str(row.get("name") or "").strip(),
                           "email": str((row.get("contact") or {}).get("email") or "").strip().lower(),
                           "numbers": numbers.get(extension, [])})
    return people


def build_plan(users, people) -> list[dict]:
    """One row per agent. What an admin already saved is never replaced."""
    directory = {p["extension"]: p for p in people}
    plan, listed = [], set()
    for user in users:
        extension = str(user.user_id or "").strip()
        listed.add(extension)
        person = directory.get(extension) or {}
        found = person.get("numbers") or []
        number = user.transfer_number or (found[0] if len(found) == 1 else "")
        email = user.email or person.get("email", "")
        plan.append({"token_id": user.token_id, "extension": extension,
                     "name": user.display_name or user.agency_zoom_employee_name or person.get("name", ""),
                     "email": email, "number": number, "choices": found, "existing": True,
                     "pick": bool(number) and (number != user.transfer_number or email != (user.email or ""))})
    for person in people:
        if person["extension"] not in listed:
            found = person["numbers"]
            plan.append({"token_id": "", "extension": person["extension"], "name": person["name"],
                         "email": person["email"], "number": found[0] if len(found) == 1 else "",
                         "choices": found, "existing": False, "pick": False})
    return plan
