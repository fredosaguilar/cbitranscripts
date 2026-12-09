"""Email a client the file note kept from their call.

This is the written record in a different envelope from the recap text. Where a
recap is a short summary written for a phone screen, this sends the CRM note
itself -- the same words that go on the file -- so what the agency wrote down and
what the client was told are provably the same thing.

That is also the risk. The note is drafted for the file, not for the client, and
a note written for internal use can carry an assessment of the caller, a doubt
about what they said, or an E&O flag raised for the agency's own benefit. None of
that improves for being emailed to them. So nothing here sends on its own: the
note is composed into a message, put in front of an agent, and goes only when
someone has read it and pressed Send.
"""

import hashlib
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

AGENCY_NAME = os.getenv("AGENCY_NAME", "Columbia Basin Insurance")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
TRANSLATE_MODEL = os.getenv("CLIENT_EMAIL_TRANSLATE_MODEL", os.getenv("TRANSLATE_MODEL", "gpt-4.1"))
TRANSLATE_TIMEOUT = int(os.getenv("CLIENT_EMAIL_TRANSLATE_TIMEOUT", "60"))

# Whisper reports the spoken language as a name or a code depending on the
# model, so both are accepted.
_LANGUAGE_CODES = {
    "en": "en", "eng": "en", "english": "en",
    "es": "es", "spa": "es", "spanish": "es", "espanol": "es", "español": "es", "castellano": "es",
    "pt": "pt", "por": "pt", "portuguese": "pt", "portugues": "pt", "português": "pt",
    "fr": "fr", "fra": "fr", "french": "fr", "francais": "fr", "français": "fr",
    "ru": "ru", "rus": "ru", "russian": "ru",
    "uk": "uk", "ukr": "uk", "ukrainian": "uk",
    "vi": "vi", "vie": "vi", "vietnamese": "vi",
    "ar": "ar", "ara": "ar", "arabic": "ar",
    "zh": "zh", "chi": "zh", "chinese": "zh", "mandarin": "zh",
    "tl": "tl", "tgl": "tl", "tagalog": "tl", "filipino": "tl",
    "de": "de", "deu": "de", "german": "de",
    "pa": "pa", "pan": "pa", "punjabi": "pa",
}

LANGUAGE_NAMES = {
    "en": "English", "es": "Spanish", "pt": "Portuguese", "fr": "French",
    "ru": "Russian", "uk": "Ukrainian", "vi": "Vietnamese", "ar": "Arabic",
    "zh": "Chinese", "tl": "Tagalog", "de": "German", "pa": "Punjabi",
}

# The address a client would reasonably write back to, which is not the mailbox
# the app authenticates as.
CLIENT_EMAIL_FROM = (os.getenv("CLIENT_EMAIL_FROM") or "info@columbiabasininsurance.com").strip()

SUBJECT = os.getenv("CLIENT_NOTE_EMAIL_SUBJECT", "Notes Added to Your File").strip()

BUSINESS_TZ = os.getenv("BUSINESS_TZ", "America/Los_Angeles")

AGENCY_PHONE = os.getenv("AGENCY_PHONE", "509-765-8839").strip()
AGENCY_ADDRESS = os.getenv("AGENCY_ADDRESS", "21 D St SW, Suite A, Quincy, WA 98848").strip()

# The licensing line is not decoration. This email carries the file note, and a
# client reading a summary of their own policy should be told in the same breath
# that the policy language is what governs -- the same sentence the agency's
# other mail already closes with.
_LICENCE_LINE = (
    "Licensed in Washington State and Oregon. Coverage descriptions here are "
    "summaries only - your policy language governs."
)


def signature() -> str:
    """The agency's sign-off, matching the one on its other client mail.

    Set CLIENT_EMAIL_SIGNATURE to replace the whole block; otherwise it is built
    from the same agency details the rest of the app already knows, so changing
    the phone number in one place changes it here too.
    """
    override = (os.getenv("CLIENT_EMAIL_SIGNATURE") or "").strip()
    if override:
        return override
    return "\n".join([
        AGENCY_NAME,
        f"Phone: {AGENCY_PHONE}",
        f"Email: {CLIENT_EMAIL_FROM}",
        f"Office: {AGENCY_ADDRESS}",
        "",
        _LICENCE_LINE,
    ])

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

_NO_DATA_VALUES = {
    "", "none", "n/a", "na", "no", "-", "not mentioned", "none noted",
    "not applicable", "no data available", "no data available.", "nothing noted",
    "unknown", "not identified", "not discussed",
}


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in _NO_DATA_VALUES:
        return None
    return text


def normalize_email(value: Any) -> Optional[str]:
    cleaned = _clean(value)
    if not cleaned:
        return None
    candidate = cleaned.strip().strip("<>").strip()
    return candidate if _EMAIL_PATTERN.match(candidate) else None


# A first name is friendlier, but half of one is not a name at all: "Hello
# Ochoa," to Ochoa Farms LLC reads as a mistake, because it is one. Anything
# carrying a company marker is addressed in full.
_BUSINESS_MARKERS = {
    "llc", "l.l.c.", "llp", "pllc", "inc", "inc.", "incorporated", "corp", "corp.",
    "corporation", "ltd", "ltd.", "limited", "co", "co.", "company", "&", "and",
    "farms", "farm", "ranch", "ranches", "orchards", "dairy", "trucking", "transport",
    "construction", "services", "enterprises", "holdings", "group", "partners",
    "properties", "rentals", "landscaping", "contracting", "trust", "estate",
}

# Carrier labels and placeholders. None of these is anybody's name.
_NOT_A_NAME = {"wireless", "unknown", "caller", "cell", "toll", "no", "anonymous",
               "restricted", "private", "mobile", "spam", "unavailable"}


def _is_staff(name: str | None, staff_names: Optional[set[str]]) -> bool:
    """Whether this name belongs to somebody who works at the agency.

    Caller ID on an outbound call is the agency's own line, and the analysis
    sometimes reports the agent as the caller, so without this a client can be
    greeted by the name of the person who rang them. Matched on the full name
    and on the first name alone, because "Alfredo" and "Alfredo Aguilar" are the
    same problem.
    """
    if not name or not staff_names:
        return False
    cleaned = name.replace(",", " ").strip().lower()
    if cleaned in staff_names:
        return True
    words = cleaned.split()
    return bool(words) and words[0] in staff_names


def greeting_name(transcript: Any, staff_names: Optional[set[str]] = None) -> str:
    """What to call the client, falling back to something that is never wrong.

    The name on the linked Agency Zoom record comes first. That is the name the
    agency itself files this client under, and the one on any paperwork they
    have already been sent -- where caller ID gives whatever the phone company
    happened to publish, which on a business line is often the account holder
    rather than the person, and on a mobile is frequently "Wireless Caller".

    An agency name is never used, whichever field it came from. Opening a letter
    to a client with the name of the agent who called them is not a cosmetic
    slip: it is the agency's own record saying the wrong person was on the phone.
    """
    candidates = [
        _clean(getattr(transcript, "agency_zoom_customer_name", None)),
        _clean(getattr(transcript, "client_name", None)),
        _clean(getattr(transcript, "from_name", None)),
    ]
    name = next((c for c in candidates if c and not _is_staff(c, staff_names)), None)
    if not name:
        return "there"

    words = name.replace(",", " ").split()
    if any(word.lower().strip(".,") in _BUSINESS_MARKERS for word in words):
        return name

    # "Lopez, Maria" is a filing convention, not how anyone is addressed. The
    # given name follows the comma, so taking the first word would greet a
    # client by their surname.
    if "," in name:
        after_comma = name.split(",", 1)[1].split()
        if after_comma:
            words = after_comma

    first = words[0]
    if first.lower() in _NOT_A_NAME:
        return "there"
    return first.capitalize() if first.islower() or first.isupper() else first


# Sentences the analysis adds to cover itself rather than to record the call.
# They say nothing about what happened, they are identical on every note, and a
# client reading their own file note does not need to be told what was not
# discussed. The note is for what was.
_BOILERPLATE = [
    # What was not bound, changed, quoted or confirmed
    r"no coverages?\s+(?:was|were)\s+(?:bound|changed|added|removed|modified|altered)[^.]*\.",
    r"no\s+(?:specific\s+)?(?:coverages?|limits?|premiums?|rates?)[^.]{0,120}?"
    r"(?:was|were)\s+(?:discussed|confirmed|quoted|bound|provided|reviewed)[^.]*\.",
    r"no\s+(?:specific\s+)?(?:coverages?|limits?|premiums?)\s*,[^.]{0,120}\.",
    r"no\s+(?:new\s+)?(?:policy|policies|binders?|endorsements?)\s+(?:was|were)\s+"
    r"(?:issued|bound|written|created|added)[^.]*\.",
    r"no\s+changes?\s+(?:was|were)\s+(?:made|requested|applied|processed)[^.]*\.",
    r"no\s+(?:quotes?|rates?)\s+(?:was|were)\s+(?:given|provided|quoted|offered)[^.]*\.",
    r"nothing\s+(?:was|were)\s+(?:bound|changed|added|discussed|confirmed|quoted|agreed|finalized|finalised)[^.]*\.",

    # What was not confirmed or decided
    r"(?:the\s+)?effective\s+dates?[^.]{0,80}?(?:was|were)\s+not\s+(?:confirmed|provided|discussed|set|established)[^.]*\.",
    r"no\s+(?:final\s+)?decisions?\s+(?:was|were)\s+(?:made|reached|taken)[^.]*\.",
    r"(?:the\s+)?(?:client|customer|insured)\s+did\s+not\s+"
    r"(?:request|require|make|authorize|authorise|confirm)\s+any[^.]*\.",

    # What is not owed afterwards
    r"no\s+(?:further\s+)?(?:follow[\s-]?ups?|actions?)\s+(?:is|are|was|were)\s+"
    r"(?:required|needed|necessary|outstanding|pending)[^.]*\.",
    r"no\s+further\s+(?:follow[\s-]?ups?|actions?|steps?)[^.]*\.",

    # Disclaimers about the note itself
    r"this (?:call|note|summary) (?:does not|doesn't|did not|didn't) (?:constitute|confirm|represent|serve)[^.]*\.",
]

_BOILERPLATE_PATTERN = re.compile("|".join(f"(?:{p})" for p in _BOILERPLATE), re.IGNORECASE)


def strip_boilerplate(note: str | None) -> str:
    """Remove the analysis's stock disclaimers, keeping the account of the call.

    Only sentences that state what did NOT happen in these fixed forms go. A
    sentence recording something real -- a premium that was quoted, a change the
    client asked for -- says what happened and does not match.
    """
    if not note:
        return ""
    cleaned = _BOILERPLATE_PATTERN.sub("", note)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    # A removed sentence can leave a dangling connector or a doubled space
    cleaned = re.sub(r"\s+([.,;])", r"\1", cleaned)
    return "\n".join(line.strip() for line in cleaned.splitlines()).strip()


_MONTHS = {
    "january": "enero", "february": "febrero", "march": "marzo", "april": "abril",
    "may": "mayo", "june": "junio", "july": "julio", "august": "agosto",
    "september": "septiembre", "october": "octubre", "november": "noviembre",
    "december": "diciembre",
}

# Words that begin a sentence or are simply common, so finding one capitalised
# in the note says nothing about whether it was invented.
_NOT_EVIDENCE = {
    "the", "a", "an", "he", "she", "they", "it", "this", "that", "there", "client",
    "customer", "agent", "policy", "coverage", "premium", "call", "caller", "insured",
    "yes", "no", "ok", "okay", "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday", "autopay", "vin", "cdl", "once", "when", "if", "and", "but",
    "she", "his", "her", "their", "both", "one", "two", "three", "after", "before",
    "during", "please", "thank", "thanks", "correct", "also", "well", "so", "then",
    "however", "additionally", "furthermore", "finally", "following", "regarding",
    "these", "those", "each", "another", "several", "since", "while", "because",
    "confirmed", "requested", "explained", "discussed", "advised", "provided",
    "billing", "payment", "renewal", "account", "certificate", "trailer", "truck",
}


def unsupported_details(note: str | None, *transcripts: str | None,
                        known_names: Optional[set[str]] = None) -> list[str]:
    """Specifics in the note that do not appear anywhere in the call.

    The analysis fills gaps. A call that only ever says "el 24" comes back as
    "Monday, June 24th", and a caller with no name given becomes "Maria" -- both
    read as facts, and both go on a customer's file and into an email to them.

    This does not judge the summary, only whether a month or a name it states
    can be found in what was actually said. Everything it reports is something
    a person should look at; nothing is changed automatically.
    """
    if not note:
        return []

    spoken = " ".join(t for t in transcripts if t).lower()
    if not spoken:
        return []

    safe = {name.lower() for name in (known_names or set())}
    found: list[str] = []

    for english, spanish in _MONTHS.items():
        if re.search(rf"\b{english}\b", note, re.IGNORECASE) and english not in spoken and spanish not in spoken:
            found.append(english.capitalize())

    # A capitalised word is usually a name. Sentence position is not used to
    # decide that: an invented name is most often the subject of the sentence --
    # "Maria called to request..." -- so skipping the first word would miss the
    # very case this exists for. Ordinary openers are handled by the stop list.
    for word in re.findall(r"\b([A-Z][a-z]{2,})\b", note):
        lowered = word.lower()
        if lowered in _NOT_EVIDENCE or lowered in safe or lowered in _MONTHS:
            continue
        if lowered not in spoken and word not in found:
            found.append(word)

    return found[:6]


def format_call_time(value: Any, long: bool = False) -> Optional[str]:
    """A call's start time as the agency reads it.

    "Thu, Oct 8, 2026 at 10:42 AM PDT", or with long=True the spelled-out
    "Thursday, October 8, 2026 at 10:42 AM PDT" a letter to a client wants.
    Call times are stored as naive UTC; shown raw, a morning call would read as
    an afternoon one.
    """
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        moment = moment.astimezone(ZoneInfo(BUSINESS_TZ))
    except Exception:
        moment = moment.astimezone(timezone.utc)
    day = moment.strftime("%A, %B" if long else "%a, %b")
    hour = moment.strftime("%I").lstrip("0")
    return f"{day} {moment.day}, {moment.year} at {hour}:{moment.strftime('%M %p %Z')}"


def has_note(transcript: Any) -> bool:
    return bool(_clean(getattr(transcript, "crm_note", None)))


def note_fingerprint(transcript: Any, assigned_name: Optional[str] = None,
                     staff_names: Optional[set[str]] = None,
                     tag_language_code: Optional[str] = None) -> str:
    """Identifies the inputs the email is made from.

    Stored against the draft so a note corrected after the email was composed
    does not leave the client receiving the version the agent has since fixed.
    Everything that changes the wording goes in: the note, who the call is
    attributed to, the language, and the name the client is greeted by.
    """
    parts = [
        _clean(getattr(transcript, "crm_note", None)) or "",
        agent_name(transcript, assigned_name) or "",
        resolve_language(transcript, tag_language_code),
        greeting_name(transcript, staff_names),
        "on-behalf:" + (other_party_name(transcript) if getattr(transcript, "on_behalf_of_client", None) else ""),
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:32]


def agent_name(transcript: Any, assigned_name: Optional[str] = None) -> Optional[str]:
    """Who the client spoke to, named the way they would recognise.

    The agent the call is assigned to comes first, since that is the person now
    answerable for it. The RingCentral extension name is the fallback: on a call
    that was never assigned it is still the name of whoever's line it came in
    on, which is who the client actually talked to.
    """
    name = _clean(assigned_name) or _clean(getattr(transcript, "extension_name", None))
    if not name:
        return None
    # Extension names are often "Fred Aguilar - Sales" or "Quincy Office (101)"
    name = re.split(r"\s+[-–|(]", name)[0].strip()
    return name or None


# A tag is rarely just the language: "Spanish Speaking", "Habla Espanol" and
# "Prefers English" all name one, and all are the agency saying which language
# this client reads.
_TAG_LANGUAGE_MARKERS = {
    "spanish": "es", "espanol": "es", "español": "es", "castellano": "es", "hispano": "es",
    "english": "en", "ingles": "en", "inglés": "en",
    "portuguese": "pt", "portugues": "pt", "português": "pt",
    "russian": "ru", "ruso": "ru",
    "ukrainian": "uk",
    "vietnamese": "vi",
    "arabic": "ar",
    "punjabi": "pa",
    "tagalog": "tl", "filipino": "tl",
    "mandarin": "zh", "chinese": "zh",
    "french": "fr", "frances": "fr", "francés": "fr",
    "german": "de",
}


def tag_language(tags: Any) -> Optional[str]:
    """The language an Agency Zoom tag names, if one of them names a language.

    Read from the words in the tag rather than by matching a whole tag, because
    no two agencies write the same tag the same way -- and a tag that says
    "Spanish Speaking" is saying exactly what a tag that says "Spanish" says.

    With both a Spanish and an English tag on one record, Spanish wins. That
    client then gets both copies, where guessing English would send someone who
    may not read it a letter about their own policy in a language they cannot
    check.
    """
    if not tags:
        return None
    if isinstance(tags, str):
        tags = [tags]

    found: list[str] = []
    for tag in tags:
        text = _clean(tag)
        if not text:
            continue
        lowered = text.lower()
        # Whole words only: a client tagged "English" is not everyone whose tag
        # happens to contain those letters
        words = re.findall(r"[a-záéíóúüñ]+", lowered)
        for word in words:
            code = _TAG_LANGUAGE_MARKERS.get(word)
            if code and code not in found:
                found.append(code)

    if not found:
        return None
    # Any named language other than English means a second copy is wanted, so
    # English only wins when it is the only language named
    return next((code for code in found if code != "en"), "en")


def resolve_language(transcript: Any, tag_language_code: Optional[str] = None) -> str:
    """The language to write the client's copy in, as a short code.

    The Agency Zoom tag wins over the language the call was spoken in. The tag
    is the agency's own standing record of what this client reads; the spoken
    language is evidence from one call, where a detection can be wrong and where
    a bilingual client may well have taken this particular call in the other
    language. So a client tagged English is written to in English even if this
    call was in Spanish, and a client tagged Spanish gets both copies even if
    they spoke English this time.

    With no tag either way it falls back to the call, which is what it always
    did. Defaults to English.
    """
    if tag_language_code:
        return _LANGUAGE_CODES.get(tag_language_code.lower(), "en")
    spoken = (_clean(getattr(transcript, "original_language", None)) or "").lower()
    return _LANGUAGE_CODES.get(spoken, "en")


def language_name(code: str | None) -> str:
    return LANGUAGE_NAMES.get((code or "en").lower(), (code or "en"))


# One translation per wording, kept for as long as the process lives. The panel
# and the list preview both ask for this text, and on every page load -- paying
# a model call each time to render the same unchanged note would be absurd.
_translations: dict[str, str] = {}

_TRANSLATE_RULES = (
    "Translate this message from an insurance agency to their client into {language}. "
    "It is a record of a phone call, so accuracy matters more than fluency: keep every "
    "name, date, amount, policy number and coverage term exactly as given, translate "
    "nothing into a claim that was not made, and never state that coverage exists where "
    "the original does not. Keep the line breaks and the paragraph structure. Reply with "
    "the translated message only."
)

# The agency's clients are in central Washington and overwhelmingly Mexican, so
# a Castilian translation reads as though it came from somewhere else. Address
# them as usted: this is a business writing about somebody's policy, and tú from
# an insurer is too familiar for the register.
_SPANISH_RULES = (
    " Use Mexican Spanish as spoken in the United States, and address the client "
    "formally as usted throughout -- never tú or vosotros. Use the vocabulary a "
    "Mexican client would use for insurance: póliza, cobertura, prima, deducible, "
    "aseguranza, remolque, plataforma. Avoid wording that reads as Castilian."
)


def _translation_rules(language: str) -> str:
    rules = _TRANSLATE_RULES.format(language=language_name(language))
    return rules + _SPANISH_RULES if language == "es" else rules


def translate(text: str, language: str) -> Optional[str]:
    """The message in the client's language, or None if it could not be made.

    Returning None rather than raising is deliberate: a translation that cannot
    be produced should cost the client the second copy, not the email.
    """
    if not text or language == "en" or not OPENAI_API_KEY:
        return None

    key = hashlib.sha256(f"{language}\n{text}".encode("utf-8")).hexdigest()
    if key in _translations:
        return _translations[key]

    try:
        response = requests.post(
            f"{OPENAI_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={
                "model": TRANSLATE_MODEL,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": _translation_rules(language)},
                    {"role": "user", "content": text},
                ],
            },
            timeout=TRANSLATE_TIMEOUT,
        )
        response.raise_for_status()
        translated = (response.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        logger.exception("Could not translate a client note email into %s", language)
        return None

    if translated:
        _translations[key] = translated
    return translated or None


def other_party_name(transcript: Any) -> str:
    """Who an on-behalf call was with, as the client would read it."""
    return _clean(getattr(transcript, "other_party", None)) or "your insurance company"


def _message(transcript: Any, assigned_name: Optional[str],
             staff_names: Optional[set[str]] = None) -> str:
    """The client-facing wording, without the sign-off."""
    # Stripped here too, for notes written before it was stripped at ingest
    note = strip_boilerplate(_clean(getattr(transcript, "crm_note", None)))
    # The "Client: <name>" line heads the note so the agency can file it. The
    # client already knows who they are, and a letter to them opening with their
    # own name as a field label reads like a database row.
    note = re.sub(r"^\s*Client:.*(?:\r?\n)+", "", note, count=1, flags=re.IGNORECASE).strip()
    who = agent_name(transcript, assigned_name)
    when = format_call_time(getattr(transcript, "start_time", None), long=True)

    if getattr(transcript, "on_behalf_of_client", None):
        # The client was not on this call: say who we spoke to for them, so
        # the email reads as an update on their behalf, not a recap of a
        # conversation they do not remember having
        opening = f"{who} from our office" if who else "Our office"
        opening += f" spoke with {other_party_name(transcript)} on your behalf"
        if when:
            opening += f" on {when}"
        return (
            f"Hello {greeting_name(transcript, staff_names)},\n\n"
            f"{opening}. Here is a summary of that call, which we added to your file "
            f"for our record retention:\n\n"
            f"{note}"
        )

    # Without a name the sentence has to stand on its own rather than trail off
    # into "your conversation with ." or name the agency twice over.
    conversation = f"your conversation with {who}" if who else "your call"
    # When the call took place, so the client can tell which conversation this
    # is and the email stands as a dated record on their side as well as ours
    if when:
        conversation = f"{conversation} on {when}"
    conversation = f"{conversation} and the notes" if who or when else "the notes"
    return (
        f"Hello {greeting_name(transcript, staff_names)},\n\n"
        f"Here is a summary of {conversation} we added to your file for our record retention:\n\n"
        f"{note}"
    )


def compose(transcript: Any, assigned_name: Optional[str] = None,
            staff_names: Optional[set[str]] = None,
            tag_language_code: Optional[str] = None) -> str:
    """The message body, signed off, in both languages when English is not the one.

    The client's own language goes first because that is the copy they will
    read. The English follows it rather than replacing it: the note was written
    in English and that is the wording on the file, so sending only a machine
    translation would mean the agency's record and the client's copy are not the
    same words. Both together, and either one can be checked against the other.
    """
    english = _message(transcript, assigned_name, staff_names)
    language = resolve_language(transcript, tag_language_code)

    # English gets one copy, and never asks a model for anything
    translated = translate(english, language) if language != "en" else None

    if language == "es" and not translated:
        raise ValueError("The Spanish email could not be prepared. Please retry before sending.")
    if not translated:
        return f"{english}\n\n{signature()}\n"

    return (
        f"{translated}\n\n"
        f"{'-' * 40}\n\n"
        f"{english}\n\n"
        f"{signature()}\n"
    )


def resolve_client_email(transcript: Any, agency_zoom_email: Optional[str] = None) -> Optional[str]:
    """The best address on file for this client, if there is one.

    Nothing on the transcript itself holds a client's email, so this is whatever
    the linked Agency Zoom record carries. When there is none the agent types it,
    which is the honest outcome -- guessing an address for a letter about
    somebody's policy is not a thing to do quietly.
    """
    return normalize_email(agency_zoom_email)
