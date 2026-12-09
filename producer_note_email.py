"""Email the client's producer a summary of the note left on their client's file.

A call is often taken by whoever picks up, not by the producer who wrote the
client's policy. The note lands on the client's file in Agency Zoom either way,
but nobody tells the producer it is there -- so a client of theirs can call in,
change something, and the producer hears about it at renewal. This sends them
a short summary when the call is approved, with the full note beneath it.

The note is internal already, written for the file, so unlike the client email
it goes without a separate review.
"""

import hashlib
import logging
import os
import re
from typing import Any, Optional

import requests

import client_note_email

logger = logging.getLogger(__name__)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
SUMMARY_MODEL = os.getenv("PRODUCER_SUMMARY_MODEL", os.getenv("TRANSLATE_MODEL", "gpt-4.1"))
SUMMARY_TIMEOUT = int(os.getenv("PRODUCER_SUMMARY_TIMEOUT", "60"))

_SUMMARY_RULES = (
    "You summarize an insurance agency's call note for the producer who wrote the "
    "client's policy. Write 2 to 4 short bullet points, each starting with '- ': why "
    "the client called, what was done or decided, and anything the producer should "
    "follow up on. Use only facts stated in the note. Keep names, dates, amounts, "
    "vehicles and policy numbers exactly as written. Never state that coverage was "
    "bound, added or changed unless the note says so. Reply with the bullets only."
)

_summaries: dict[str, str] = {}


def _note_body(note: Optional[str]) -> str:
    """The note as written for the file, without the stock disclaimers or the Client: line."""
    text = client_note_email.strip_boilerplate(note or "")
    return re.sub(r"^\s*Client:.*(?:\r?\n)+", "", text, count=1, flags=re.IGNORECASE).strip()


def summarize(note: str) -> Optional[str]:
    """A few bullets on the note, or None if no summary could be made.

    None costs the producer the summary, not the email: the full note still goes.
    """
    if not note or not OPENAI_API_KEY:
        return None
    key = hashlib.sha256(note.encode("utf-8")).hexdigest()
    if key in _summaries:
        return _summaries[key]
    try:
        response = requests.post(
            f"{OPENAI_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={
                "model": SUMMARY_MODEL,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": _SUMMARY_RULES},
                    {"role": "user", "content": note},
                ],
            },
            timeout=SUMMARY_TIMEOUT,
        )
        response.raise_for_status()
        summary = (response.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        logger.exception("Could not summarize a call note for the producer")
        return None
    if summary:
        _summaries[key] = summary
    return summary or None


def compose(transcript: Any, producer: dict, client_name: Optional[str],
            handled_by: Optional[str], link: Optional[str]) -> tuple[str, str]:
    """The subject and plain-text body of the email to the producer."""
    client = client_name or getattr(transcript, "client_name", None) or "your client"
    note = _note_body(getattr(transcript, "crm_note", None))
    when = client_note_email.format_call_time(getattr(transcript, "start_time", None), long=True)
    first_name = (producer.get("name") or "").split(" ")[0] or "there"

    if getattr(transcript, "on_behalf_of_client", None):
        party = client_note_email.other_party_name(transcript)
        opening = f"{handled_by or 'We'} spoke with {party} on {client}'s behalf"
        if when:
            opening += f" on {when}"
    else:
        opening = f"{client} called"
        if when:
            opening += f" on {when}"
        if handled_by:
            opening += f" and spoke with {handled_by}"
    policy = producer.get("policy")
    reason = f"You're the producer on their {policy} policy" if policy else "You're their producer"

    lines = [
        f"Hi {first_name},",
        "",
        f"{opening}. {reason}, so here is the note that was added to their file.",
    ]
    summary = summarize(note)
    if summary:
        lines += ["", "Summary", summary]
    lines += ["", "Full note", note or "(The note is empty.)"]
    if link:
        lines += ["", f"Open the call: {link}"]
    return f"Call note for your client: {client}", "\n".join(lines) + "\n"
