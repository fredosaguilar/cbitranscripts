from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import json
import logging
import math
import os
import uuid

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
import re
import threading
import time
from urllib.parse import quote

import requests
from typing import List, Optional
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, func, or_
from sqlalchemy import true as sqlalchemy_true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from database import SessionLocal, engine
import auth
import models
from schemas import (ClientNoteEmailSend, ClientNoteEmailUpdate, TranscriptCreate,
                     UpdateTranscriptRequest, FollowUpTaskUpdate)
from send_notification import send_push_notification
import alerts
import client_note_email
import producer_note_email
import transcription
from ringcentral_utils import (
    LOCAL_AUDIO_CACHE_DIR,
    build_ringcentral_recording_url,
    cache_audio_file,
    delete_local_audio_file,
    fetch_audio_stream,
    get_existing_local_audio_path,
    guess_audio_content_type,
    is_ringcentral_url,
    resolve_local_audio_absolute_path,
    resolve_transcript_audio_url,
)
from zoom_agency_utils import (
    create_agency_zoom_customer_note_for_transcript,
    find_agency_zoom_employee_by_email,
    find_agency_zoom_producer,
    list_agency_zoom_employees,
    list_agency_zoom_employees_with_error,
    create_agency_zoom_task_for_transcript,
    normalize_follow_up_task,
    resolve_transcript_agency_zoom_match,
    search_agency_zoom_customers,
    attach_agency_zoom_policies,
    find_agency_zoom_customers_by_policy_number,
    search_agency_zoom_leads,
)

models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="Admin Panel API")


def _build_fingerprint() -> str:
    """A short hash of the app's own source files.

    Deploying here is a manual step, and "is the running app the code I just
    merged?" has been answered by inference more than once -- reading a sent
    message for wording only the new code produces, or checking whether a button
    is still on a page. Inference is slow and it has been wrong. This changes
    whenever the source does, needs no version to be remembered and bumped, and
    turns the question into one unauthenticated request.
    """
    base = os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha256()
    for name in ("main.py", "client_note_email.py", "transcription.py",
                 "ringcentral_utils.py", "templates/transcript_detail.html"):
        try:
            with open(os.path.join(base, name), "rb") as handle:
                # Line endings are normalised because git on Windows rewrites
                # them on checkout. Without this the same commit hashes one way
                # deployed from a Windows clone and another from the repository,
                # which makes the value useless for the comparison it exists for.
                digest.update(handle.read().replace(b"\r\n", b"\n"))
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()[:12]


BUILD_FINGERPRINT = _build_fingerprint()


@app.get("/healthz")
# Unauthenticated on purpose: it says nothing about the data, only which build
# is answering, and it has to be readable from a browser without logging in.
def healthz():
    return JSONResponse(content={"status": "ok", "build": BUILD_FINGERPRINT})


@app.on_event("startup")
def on_startup():
    from sqlalchemy import text
    migrations = [
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS assigned_to VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS caller_number VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS from_name VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS usage_type VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS usage_sec INTEGER",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS start_time TIMESTAMP",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS call_type VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS direction VARCHAR",
        'ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS "to_phoneNumber" VARCHAR',
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS to_name VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS local_audio_path VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS insured_intent TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS material_risk_facts TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS coverage_discussed TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS monetary_values TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS options_presented TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS client_selection TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agent_recommendation TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS eo_red_flags TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agent_statements_liability TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS missing_information TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS confidence_score INTEGER",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS transcription_original TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_customer_id VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_customer_type VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_customer_name VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_due_date VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_note_posted_at TIMESTAMP",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS producer_note_emailed_at TIMESTAMP",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS producer_note_emailed_to VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS agency_zoom_policy_number VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS on_behalf_of_client BOOLEAN",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS other_party VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS extension_number VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS extension_name VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS queue_name VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS original_language VARCHAR",
        "ALTER TABLE users_tokens ADD COLUMN IF NOT EXISTS email VARCHAR",
        "ALTER TABLE users_tokens ADD COLUMN IF NOT EXISTS display_name VARCHAR",
        "ALTER TABLE users_tokens ADD COLUMN IF NOT EXISTS agency_zoom_employee_id VARCHAR",
        "ALTER TABLE users_tokens ADD COLUMN IF NOT EXISTS agency_zoom_employee_name VARCHAR",
        "ALTER TABLE users_tokens ADD COLUMN IF NOT EXISTS transfer_number VARCHAR",
        "CREATE TABLE IF NOT EXISTS reprocess_requests (recording_id VARCHAR PRIMARY KEY, start_time TIMESTAMP, requested_at TIMESTAMP)",
        """CREATE TABLE IF NOT EXISTS deleted_recordings (
            recording_id VARCHAR PRIMARY KEY,
            client_name VARCHAR,
            start_time TIMESTAMP,
            deleted_at TIMESTAMP
        )""",
        "CREATE TABLE IF NOT EXISTS transcription_attempts (recording_id VARCHAR PRIMARY KEY, attempts INTEGER DEFAULT 0, last_error TEXT, updated_at TIMESTAMP)",
        """CREATE TABLE IF NOT EXISTS client_recaps (
            id UUID PRIMARY KEY,
            transcript_id UUID NOT NULL,
            body TEXT NOT NULL,
            language VARCHAR,
            english_gloss TEXT,
            to_number VARCHAR,
            from_number VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'draft',
            source VARCHAR,
            provider VARCHAR,
            provider_message_id VARCHAR,
            provider_status VARCHAR,
            error TEXT,
            sent_by VARCHAR,
            sent_at TIMESTAMP,
            created_at TIMESTAMP,
            updated_at TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_client_recaps_transcript_id ON client_recaps (transcript_id)",
        "ALTER TABLE client_recaps ADD COLUMN IF NOT EXISTS language VARCHAR",
        "ALTER TABLE client_recaps ADD COLUMN IF NOT EXISTS english_gloss TEXT",
        "CREATE TABLE IF NOT EXISTS sms_opt_outs (phone_e164 VARCHAR PRIMARY KEY, note TEXT, recorded_by VARCHAR, created_at TIMESTAMP)",
        """CREATE TABLE IF NOT EXISTS client_note_emails (
            id UUID PRIMARY KEY,
            transcript_id UUID NOT NULL,
            subject VARCHAR NOT NULL,
            body TEXT NOT NULL,
            to_email VARCHAR,
            from_email VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'draft',
            error TEXT,
            sent_by VARCHAR,
            sent_at TIMESTAMP,
            created_at TIMESTAMP,
            updated_at TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_client_note_emails_transcript_id ON client_note_emails (transcript_id)",
        "ALTER TABLE client_note_emails ADD COLUMN IF NOT EXISTS note_fingerprint VARCHAR",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS follow_up_task_state TEXT",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS crm_reviewed_at TIMESTAMP",
        "ALTER TABLE transcript_responses ADD COLUMN IF NOT EXISTS crm_reviewed_by VARCHAR",
        # A user may be email-only, with no Pushover key
        "ALTER TABLE users_tokens ALTER COLUMN token DROP NOT NULL",
    ]
    with engine.connect() as conn:
        for sql in migrations:
            try:
                conn.execute(text(sql))
                conn.commit()
                logging.info(f"Migration OK: {sql[:60]}")
            except Exception as e:
                logging.error(f"Migration failed: {sql[:60]} — {e}")
                conn.rollback()

UNKNOWN_VALUE = "Unknown"


def render_template(request: Request, template_name: str, context: dict | None = None, status_code: int = 200):
    context = context or {}
    context.setdefault("request", request)
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    accepts_html = "text/html" in request.headers.get("accept", "")
    if accepts_html and not request.url.path.startswith("/api"):
        back_url = request.headers.get("referer") or "/"
        error_message = "Page not found." if exc.status_code == 404 else exc.detail
        return render_template(
            request,
            "error.html",
            {"error_message": error_message, "back_url": back_url},
            status_code=exc.status_code,
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    accepts_html = "text/html" in request.headers.get("accept", "")
    if accepts_html and not request.url.path.startswith("/api"):
        back_url = request.headers.get("referer") or "/"
        return render_template(
            request,
            "error.html",
            {
                "error_message": "Invalid form submission. Please check your fields and try again.",
                "back_url": back_url,
            },
            status_code=400,
        )
    return JSONResponse({"detail": exc.errors()}, status_code=400)
N8N_WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL")
N8N_WEBHOOK_DELAY_SECONDS = int(os.getenv("WEBHOOK_SCHEDULER_INTERVAL_SECONDS", "60"))
WEBHOOK_SCHEDULER_ENABLED = os.getenv("WEBHOOK_SCHEDULER_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
# RingCentral recordings may become available after a newer call has already
# advanced the saved cursor. Revisit a bounded window so those calls get retried.
WEBHOOK_LOOKBACK_MINUTES = max(0, int(os.getenv("WEBHOOK_LOOKBACK_MINUTES", "120")))

# Calls shorter than this are kept but not listed: a few seconds is a wrong
# number, a hang-up or a voicemail drop, and a review queue full of them is one
# nobody reads to the bottom.
#
# Off by default, and deliberately. usage_sec is whatever the ingesting
# workflow puts there -- nothing here computes or checks it -- so a threshold
# in seconds is an assumption about somebody else's field. Turned on at 20
# against data that was not in seconds, it emptied the list completely.
# Set it once you have confirmed what that column actually holds.
MIN_CALL_SECONDS = max(0, int(os.getenv("MIN_CALL_SECONDS", "0")))


def _env_flag(name: str, default: str = "true") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


# The pipeline runs around the clock by default. Set BUSINESS_HOURS_ENABLED=true
# to restrict polling to the window below.
BUSINESS_HOURS_ENABLED = _env_flag("BUSINESS_HOURS_ENABLED", "false")
BUSINESS_HOURS_START = int(os.getenv("BUSINESS_HOURS_START", "7"))
BUSINESS_HOURS_END = int(os.getenv("BUSINESS_HOURS_END", "19"))
# Monday=0 ... Sunday=6; default Monday-Saturday
BUSINESS_DAYS = {
    int(day) for day in (os.getenv("BUSINESS_DAYS") or "0,1,2,3,4,5").split(",") if day.strip().isdigit()
}
BUSINESS_TZ = os.getenv("BUSINESS_TZ", "America/Los_Angeles")

# Every review message goes to the agent the Agency Zoom task is assigned to.
# Shared inboxes are never valid review recipients, even if one was previously
# saved on an extension record.
RED_FLAG_MIN_CONFIDENCE = int(os.getenv("RED_FLAG_MIN_CONFIDENCE", "40"))

ASSIGNMENT_EMAIL_BLOCKLIST = {
    address.strip().lower()
    for address in (
        os.getenv("ASSIGNMENT_EMAIL_BLOCKLIST")
        or "info@columbiabasininsurance.com"
    ).split(",")
    if address.strip()
}

# Email the assigned agent when a call lands on their extension
ASSIGNMENT_EMAILS_ENABLED = _env_flag("ASSIGNMENT_EMAILS_ENABLED")
# Email the client's producer a summary of the note when a call is approved
PRODUCER_NOTE_EMAILS_ENABLED = _env_flag("PRODUCER_NOTE_EMAILS_ENABLED")
# Optional startup seeding: "101:henry@example.com,102:fred@example.com"
EXTENSION_EMAIL_MAP = os.getenv("EXTENSION_EMAIL_MAP", "")

# Who each extension belongs to, for the screen. Only ever fills a name that is
# blank, so a name corrected on the dashboard is not overwritten on the next
# deploy; edit it there, or set this, and either way it sticks.
EXTENSION_NAME_MAP = os.getenv(
    "EXTENSION_NAME_MAP",
    "101:Henry Hernandez,102:Alfredo Aguilar,103:Jesus Quintero",
)

# Follow-up tasks reach Agency Zoom only when an agent adds them, so nothing is
# pushed into the CRM without a person deciding it belongs there.
AGENCY_ZOOM_TASK_DISPATCH_INTERVAL_SECONDS = int(
    os.getenv("AGENCY_ZOOM_TASK_DISPATCH_INTERVAL_SECONDS", "60")
)
# The time of day, in BUSINESS_TZ, that a task due today is sent to Agency Zoom
AGENCY_ZOOM_TASK_DISPATCH_TIME = os.getenv("AGENCY_ZOOM_TASK_DISPATCH_TIME", "10:00").strip()

# A reprocess request holds the scheduler cursor until the call is transcribed
# again; abandoned after this long so one bad call cannot hold it forever.
REPROCESS_HOLD_HOURS = int(os.getenv("REPROCESS_HOLD_HOURS", "24"))

# Cached audio retention
AUDIO_CACHE_RETENTION_DAYS = int(os.getenv("AUDIO_CACHE_RETENTION_DAYS", "90"))

# How many times to refuse a poor transcript before accepting it, so one
# unintelligible recording cannot be retried on every sync forever.
MAX_TRANSCRIBE_ATTEMPTS = int(os.getenv("MAX_TRANSCRIBE_ATTEMPTS", "3"))

# A claim remains while n8n transcribes, analyzes, and stores a call. If an
# execution crashes before saving, the lease expires so a later sync can retry.
TRANSCRIPTION_CLAIM_TTL_MINUTES = int(os.getenv("TRANSCRIPTION_CLAIM_TTL_MINUTES", "30"))

# Use the RingCentral extension as owner_id when the workflow reports one, so
# agents sharing a phone number are told apart. Set false to keep phone numbers.
OWNER_ID_FROM_EXTENSION = _env_flag("OWNER_ID_FROM_EXTENSION")

# Assign a new transcript to the user registered under its extension/owner id
AUTO_ASSIGN_FROM_OWNER = _env_flag("AUTO_ASSIGN_FROM_OWNER")

FRONTEND_BASE_URL = (os.getenv("FRONTEND_BASE_URL") or "").rstrip("/")

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
WEBHOOK_STATE_KEY = "latest_start_time"


# Normalize optional string values before storing or comparing them.
def _clean_string(value):
    if value is None:
        return None
    value = str(value).strip()
    return value if value else None


# Wording the model uses when a field has no content; store nothing instead so
# the page shows an empty field rather than "NOT MENTIONED".
_PLACEHOLDER_TEXT = {
    "not mentioned", "none", "none mentioned", "n/a", "na", "not applicable",
    "not provided", "not specified", "not discussed", "no follow-up needed",
    "no follow up needed", "no follow-up required", "no follow-up tasks",
    "no tasks", "unknown", "no data available", "-",
}


def _blank_if_placeholder(value):
    cleaned = _clean_string(value)
    if cleaned and cleaned.strip().strip(".").lower() in _PLACEHOLDER_TEXT:
        return None
    return cleaned


# Extract a labeled field value from transcript text lines.
def _extract_labeled_value(transcription: str, labels):
    if not transcription:
        return None
    label_pattern = "|".join(re.escape(label) for label in labels)
    regex = re.compile(rf"^\s*(?:{label_pattern})\s*[:\-]\s*(.+)$", re.IGNORECASE)
    for line in transcription.splitlines():
        match = regex.match(line.strip())
        if match:
            return _clean_string(match.group(1))
    return None


# Find a phone number in transcript text using common caller labels.
def _extract_phone(transcription: str):
    if not transcription:
        return None
    phone_regex = re.compile(r"(\+?\d[\d\-\s\(\)]{6,}\d)")
    labels = ["caller number", "phone number", "phone", "client number"]
    for line in transcription.splitlines():
        line_stripped = line.strip()
        if not line_stripped:
            continue
        for label in labels:
            if line_stripped.lower().startswith(label):
                match = phone_regex.search(line_stripped)
                if match:
                    return _clean_string(match.group(1))
    return None


# Convert transcript follow-up intent text into a boolean flag.
def _extract_follow_up_needed(transcription: str):
    value = _extract_labeled_value(transcription, ["follow up needed", "follow-up needed"])
    if not value:
        return None
    normalized = value.strip().lower()
    if normalized in {"yes", "y", "true", "needed"}:
        return True
    if normalized in {"no", "n", "false", "not needed"}:
        return False
    return None


# Pull the first sentiment word from transcript text.
def _extract_sentiment(transcription: str):
    value = _extract_labeled_value(transcription, ["customer sentiment", "sentiment"])
    if not value:
        return None
    first_word = value.split()[0]
    return _clean_string(first_word.capitalize())


# Build a structured transcript payload from explicit fields or parsed text.
def _extract_structured_fields(data: TranscriptCreate):
    transcription = data.transcription or ""
    provided_sentiment = _clean_string(data.customer_sentiment)
    if provided_sentiment:
        provided_sentiment = provided_sentiment.split()[0].capitalize()

    client_name = _clean_string(data.client_name) or _extract_labeled_value(
        transcription, ["client name", "caller name", "name"]
    )
    caller_number = _clean_string(data.client_number) or _extract_phone(transcription)
    policy_type = _clean_string(data.policy_type) or _extract_labeled_value(
        transcription, ["policy type", "policy"]
    )
    reason_for_call = _clean_string(data.reason_for_call) or _extract_labeled_value(
        transcription, ["reason for call", "reason"]
    )
    key_points = _clean_string(data.key_points) or _extract_labeled_value(
        transcription, ["key points", "highlights"]
    )
    customer_sentiment = provided_sentiment or _extract_sentiment(transcription)
    follow_up_needed = (
        data.follow_up_needed
        if data.follow_up_needed is not None
        else _extract_follow_up_needed(transcription)
    )
    follow_up_task = _clean_string(data.follow_up_task) or _extract_labeled_value(
        transcription, ["follow up task", "follow-up task", "next step", "next steps"]
    )
    crm_note = _clean_string(data.crm_note) or _extract_labeled_value(
        transcription, ["crm note", "note"]
    )

    return {
        "client_name": client_name or UNKNOWN_VALUE,
        "callerNumber": caller_number or UNKNOWN_VALUE,
        "policy_type": policy_type or UNKNOWN_VALUE,
        "reason_for_call": reason_for_call or UNKNOWN_VALUE,
        "key_points": key_points or UNKNOWN_VALUE,
        "customer_sentiment": customer_sentiment or UNKNOWN_VALUE,
        "follow_up_needed": follow_up_needed if follow_up_needed is not None else False,
        "follow_up_task": follow_up_task or UNKNOWN_VALUE,
        "crm_note": crm_note or UNKNOWN_VALUE,
    }


def _format_utc_timestamp(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ensure_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _to_utc_naive(value: datetime | None) -> datetime | None:
    normalized_value = _ensure_utc_datetime(value)
    if normalized_value is None:
        return None
    return normalized_value.replace(tzinfo=None)


def _parse_iso_datetime(value: str | None):
    cleaned_value = _clean_string(value)
    if not cleaned_value:
        return None
    try:
        parsed_value = datetime.fromisoformat(cleaned_value.replace("Z", "+00:00"))
        return _to_utc_naive(parsed_value)
    except ValueError:
        logger.warning("Invalid ISO datetime received for start_time: %s", value)
        return None


def _load_initial_webhook_start_time() -> datetime | None:
    db = SessionLocal()
    try:
        webhook_state = (
            db.query(models.WebhookState)
            .filter(models.WebhookState.state_key == WEBHOOK_STATE_KEY)
            .first()
        )
    finally:
        db.close()

    return _ensure_utc_datetime(webhook_state.start_time) if webhook_state else None


def _load_initial_webhook_start_time_raw() -> str | None:
    db = SessionLocal()
    try:
        webhook_state = (
            db.query(models.WebhookState)
            .filter(models.WebhookState.state_key == WEBHOOK_STATE_KEY)
            .first()
        )
    finally:
        db.close()

    return _clean_string(webhook_state.start_time_raw) if webhook_state else None



def _purge_expired_reprocess_requests(db: Session) -> None:
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=REPROCESS_HOLD_HOURS)
    stale = db.query(models.ReprocessRequest).filter(models.ReprocessRequest.requested_at < cutoff).all()
    for request in stale:
        logger.warning("Giving up on reprocessing %s after %s hours", request.recording_id, REPROCESS_HOLD_HOURS)
        db.delete(request)
    if stale:
        db.commit()


def _oldest_pending_reprocess_time() -> datetime | None:
    """Earliest call still waiting to be transcribed again, if any."""
    db = SessionLocal()
    try:
        _purge_expired_reprocess_requests(db)
        row = (
            db.query(models.ReprocessRequest)
            .filter(models.ReprocessRequest.start_time.isnot(None))
            .order_by(models.ReprocessRequest.start_time.asc())
            .first()
        )
        return _ensure_utc_datetime(row.start_time) if row else None
    finally:
        db.close()


def _remember_deleted_recording(db: Session, transcript) -> None:
    """Record that this call was deleted deliberately.

    Without it the next sync brings the call straight back, because the only
    thing that stopped a re-import was a transcript already existing for that
    recording -- and deleting it removed exactly that.
    """
    recording_id = _clean_string(getattr(transcript, "recordingID", None))
    if not recording_id:
        # Nothing to remember it by. A call with no recording id cannot be
        # re-imported under one either, so it stays deleted regardless.
        return
    db.merge(models.DeletedRecording(
        recording_id=recording_id,
        client_name=_clean_string(getattr(transcript, "client_name", None)),
        start_time=getattr(transcript, "start_time", None),
        deleted_at=datetime.utcnow(),
    ))


def _is_deleted_recording(db: Session, recording_id: str | None) -> bool:
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return False
    return db.query(models.DeletedRecording).filter(
        models.DeletedRecording.recording_id == cleaned).first() is not None


def _forget_deleted_recording(db: Session, recording_id: str | None) -> None:
    """Let a call be fetched again, for a reprocess that asked for exactly that."""
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return
    row = db.query(models.DeletedRecording).filter(
        models.DeletedRecording.recording_id == cleaned).first()
    if row is not None:
        db.delete(row)


def _clear_reprocess_request(recording_id: str | None) -> bool:
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return False
    db = SessionLocal()
    try:
        request = (
            db.query(models.ReprocessRequest)
            .filter(models.ReprocessRequest.recording_id == cleaned)
            .first()
        )
        if request:
            db.delete(request)
            db.commit()
            logger.info("Reprocessing of %s completed", cleaned)
            return True
        return False
    finally:
        db.close()



def _advance_cursor_to_newest_transcript() -> None:
    """Catch the cursor up after a reprocess hold is released.

    Calls saved while the hold was in place could not move the cursor, so
    without this the next sweep would refetch everything since the reprocessed
    call and rely on the duplicate check to discard it.
    """
    db = SessionLocal()
    try:
        newest = (
            db.query(func.max(models.TranscriptResponse.start_time)).scalar()
        )
    finally:
        db.close()
    if newest is not None:
        _set_latest_webhook_start_time(newest)


def _rewind_webhook_start_time(value: datetime) -> bool:
    """Move the scheduler cursor back so a call is fetched again.

    _set_latest_webhook_start_time deliberately only moves forward; reprocessing
    a call is the one case where the cursor must go backwards.
    """
    normalized_value = _ensure_utc_datetime(value)
    if normalized_value is None:
        return False
    target = normalized_value - timedelta(seconds=1)

    db = SessionLocal()
    try:
        webhook_state = (
            db.query(models.WebhookState)
            .filter(models.WebhookState.state_key == WEBHOOK_STATE_KEY)
            .first()
        )
        if webhook_state is None:
            webhook_state = models.WebhookState(state_key=WEBHOOK_STATE_KEY)
            db.add(webhook_state)
        current = _ensure_utc_datetime(webhook_state.start_time)
        if current is not None and current <= target:
            return False  # already far enough back
        webhook_state.start_time = _to_utc_naive(target)
        webhook_state.start_time_raw = _format_utc_timestamp(target)
        db.commit()
    finally:
        db.close()

    app.state.latest_webhook_start_time = target
    app.state.latest_webhook_start_time_raw = _format_utc_timestamp(target)
    logger.info("Rewound scheduler cursor to %s for reprocessing", _format_utc_timestamp(target))
    return True


def _set_latest_webhook_start_time(value: datetime | None, raw_value: str | None = None):
    normalized_value = _ensure_utc_datetime(value)
    if normalized_value is None:
        return False
    cleaned_raw_value = _clean_string(raw_value) or _format_utc_timestamp(normalized_value)

    db = SessionLocal()
    try:
        webhook_state = (
            db.query(models.WebhookState)
            .filter(models.WebhookState.state_key == WEBHOOK_STATE_KEY)
            .first()
        )
        if webhook_state is None:
            webhook_state = models.WebhookState(state_key=WEBHOOK_STATE_KEY)
            db.add(webhook_state)
            current_start_time = None
        else:
            current_start_time = _ensure_utc_datetime(webhook_state.start_time)

        # A call awaiting reprocessing must stay inside the fetch window, so the
        # cursor is not allowed past it no matter what else has been saved.
        pending_from = _oldest_pending_reprocess_time()
        if pending_from is not None and normalized_value >= pending_from:
            logger.info(
                "Holding webhook start_time at %s while a call awaits reprocessing",
                _format_utc_timestamp(pending_from),
            )
            return False

        # Only move the scheduler cursor forward. Older or equal transcript start
        # times must not overwrite the latest webhook/db state.
        if current_start_time is not None and normalized_value <= current_start_time:
            logger.info(
                "Skipping webhook start_time update because incoming %s is not greater than current %s",
                cleaned_raw_value,
                _format_utc_timestamp(current_start_time),
            )
            return False

        webhook_state.start_time = _to_utc_naive(normalized_value)
        webhook_state.start_time_raw = cleaned_raw_value
        db.commit()
    finally:
        db.close()

    app.state.latest_webhook_start_time = normalized_value
    app.state.latest_webhook_start_time_raw = cleaned_raw_value
    return True


def _get_webhook_start_time_from_cache() -> str | None:
    cached_start_time = getattr(app.state, "latest_webhook_start_time", None)
    cached_start_time_raw = getattr(app.state, "latest_webhook_start_time_raw", None)
    cached_start_time = _ensure_utc_datetime(cached_start_time)
    if not cached_start_time:
        return None
    return cached_start_time_raw or _format_utc_timestamp(cached_start_time)


def _get_webhook_fetch_start_time() -> str | None:
    """Fetch slightly before the cursor to recover late or failed calls.

    A manual rescan can rewind the cursor farther back; the lookback then
    follows that earlier cursor until the replay catches up.
    """
    cursor = _get_webhook_start_time_from_cache()
    parsed = _parse_iso_datetime(cursor) if cursor else None
    if parsed is None:
        return cursor
    return _format_utc_timestamp(
        _ensure_utc_datetime(parsed) - timedelta(minutes=WEBHOOK_LOOKBACK_MINUTES)
    )


def _trigger_n8n_webhook(start_time: str):
    if not N8N_WEBHOOK_URL:
        logger.warning("Skipping n8n webhook because N8N_WEBHOOK_URL is not configured")
        return False

    payload = {"start_time": start_time}
    headers = {"Content-Type": "application/json"}

    try:
        response = requests.request(
            "GET",
            N8N_WEBHOOK_URL,
            headers=headers,
            params=payload,
            data=json.dumps(payload),
            timeout=30, 
        )
        response.raise_for_status()
        logger.info(
            "Triggered n8n webhook at %s with status %s and response %s",
            start_time,
            response.status_code,
            response.text,
        )
        return True
    except requests.RequestException:
        logger.exception("Failed to trigger n8n webhook for %s. Will retry in %s seconds.", start_time, N8N_WEBHOOK_DELAY_SECONDS)
        return False


def _within_business_hours() -> bool:
    if not BUSINESS_HOURS_ENABLED:
        return True
    try:
        local_now = datetime.now(ZoneInfo(BUSINESS_TZ))
    except Exception:
        logger.warning("Unknown BUSINESS_TZ %s; ignoring business-hours window", BUSINESS_TZ)
        return True
    return local_now.weekday() in BUSINESS_DAYS and BUSINESS_HOURS_START <= local_now.hour < BUSINESS_HOURS_END


def _trigger_n8n_webhook_after_delay():
    while True:
        if not _within_business_hours():
            time.sleep(N8N_WEBHOOK_DELAY_SECONDS)
            continue

        start_time = _get_webhook_fetch_start_time()
        if start_time:
            _trigger_n8n_webhook(start_time)
        else:
            logger.info("Skipping n8n webhook because no transcript start_time is available yet")

        time.sleep(N8N_WEBHOOK_DELAY_SECONDS)



BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


def hub_url(request: Request) -> str:
    from cbi_central_sso import HUB_COOKIE, hub_origin
    return hub_origin(request.cookies.get(HUB_COOKIE), os.getenv("PORTAL_BASE_URL"))


templates.env.globals["hub_url"] = hub_url


def format_call_time(value) -> str:
    """A call's time as the agency would say it: their date, their clock.

    Call times are stored as naive UTC, which is right for comparing and
    ordering them and wrong for reading. Shown raw, a mid-morning call reads as
    an evening one -- so the conversion happens here rather than being left to
    whoever is looking at the page to do in their head.
    """
    if not value:
        return "-"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        moment = moment.astimezone(ZoneInfo(BUSINESS_TZ))
    except Exception:
        # An unknown BUSINESS_TZ should cost the reader the local time, not the
        # whole page
        logger.warning("Unknown BUSINESS_TZ %s; showing the call time in UTC", BUSINESS_TZ)
    return moment.strftime("%b %d, %Y · %I:%M %p").replace(" 0", " ")


templates.env.filters["call_time"] = format_call_time


# Provide a database session for each request lifecycle.
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_logged_in_admin(request: Request, db: Session):
    token = request.cookies.get("access_token")
    if not token or not auth.SECRET_KEY:
        return None

    try:
        payload = auth.jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
    except auth.JWTError:
        return None

    username = _clean_string(payload.get("sub"))
    if not username:
        return None
    request.state.portal_role = _clean_string(payload.get("portal_role")) or "admin"
    request.state.portal_name = _clean_string(payload.get("portal_name")) or username
    return db.query(models.Admin).filter(models.Admin.username == username).first()


def get_logged_in_transcript_admin(request: Request, db: Session):
    """Local transcript admins and portal admins may change configuration."""
    admin = get_logged_in_admin(request, db)
    if not admin or getattr(request.state, "portal_role", "admin") != "admin":
        return None
    return admin


@app.on_event("startup")
def start_webhook_scheduler():
    if not WEBHOOK_SCHEDULER_ENABLED:
        logger.info("Webhook scheduler is disabled")
        return

    if not hasattr(app.state, "latest_webhook_start_time"):
        initial_start_time = _load_initial_webhook_start_time()
        app.state.latest_webhook_start_time = initial_start_time
        app.state.latest_webhook_start_time_raw = _load_initial_webhook_start_time_raw()
        if initial_start_time and not app.state.latest_webhook_start_time_raw:
            app.state.latest_webhook_start_time_raw = _format_utc_timestamp(initial_start_time)

    webhook_thread = getattr(app.state, "webhook_thread", None)
    if webhook_thread and webhook_thread.is_alive():
        return

    app.state.webhook_thread = threading.Thread(
        target=_trigger_n8n_webhook_after_delay,
        name="n8n-webhook-loop",
        daemon=True,
    )
    app.state.webhook_thread.start()


def _last_ten_digits(value) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def _call_digits(transcript) -> str:
    return _last_ten_digits(transcript.client_number) or _last_ten_digits(transcript.caller_number)


def _known_third_party(db: Session, transcript):
    """The carrier or mortgagee this call's number belongs to, if it is one we know."""
    digits = _call_digits(transcript)
    if not digits:
        return None
    return db.query(models.ThirdPartyNumber).filter(models.ThirdPartyNumber.digits == digits).first()


def _apply_known_third_party(db: Session, transcript) -> bool:
    """Mark a call with a known carrier or mortgagee number as made on a client's behalf.

    Only when nobody has said either way for this call, so an agent's choice
    on the call page is never overridden.
    """
    if getattr(transcript, "on_behalf_of_client", None) is not None:
        return False
    known = _known_third_party(db, transcript)
    if known is None:
        return False
    transcript.on_behalf_of_client = True
    transcript.other_party = known.name
    return True


# Words that turn up when an agent is on the phone with a carrier or lender
# about a client. Only ever a suggestion on the page; the agent decides.
_ON_BEHALF_HINTS = re.compile(
    r"\b(on behalf of|our (?:mutual )?(?:client|insured)|the insured|named insured|mortgagee|lienholder|"
    r"loss payee|escrow|underwrit\w*|agency code|agent code|producer code|calling from \w+ insurance)\b",
    re.IGNORECASE)


def _looks_on_behalf(transcript) -> bool:
    text = " ".join(filter(None, [getattr(transcript, "transcription", None),
                                  getattr(transcript, "reason_for_call", None)]))
    return len(_ON_BEHALF_HINTS.findall(text[:20000])) >= 2


def _reuse_known_agency_zoom_link(db: Session, transcript) -> bool:
    """Copy an Agency Zoom link from an earlier call with the same number.

    Linking a caller once should keep every later call from that number
    attached to the same customer or lead.
    """
    digits = _call_digits(transcript)
    if not digits:
        return False
    # A carrier's or lender's number is shared by every client they call about
    if getattr(transcript, "on_behalf_of_client", None) or _known_third_party(db, transcript):
        return False

    candidates = (
        db.query(models.TranscriptResponse)
        .filter(models.TranscriptResponse.agency_zoom_customer_id.isnot(None))
        .filter(models.TranscriptResponse.id != transcript.id)
        .filter(or_(models.TranscriptResponse.on_behalf_of_client.is_(None),
                    models.TranscriptResponse.on_behalf_of_client.is_(False)))
        .filter(
            or_(
                models.TranscriptResponse.client_number.like(f"%{digits[-7:]}%"),
                models.TranscriptResponse.caller_number.like(f"%{digits[-7:]}%"),
            )
        )
        .order_by(desc(models.TranscriptResponse.created_at))
        .limit(25)
        .all()
    )

    for candidate in candidates:
        candidate_digits = _last_ten_digits(candidate.client_number) or _last_ten_digits(candidate.caller_number)
        if candidate_digits == digits:
            transcript.agency_zoom_customer_id = candidate.agency_zoom_customer_id
            transcript.agency_zoom_customer_type = candidate.agency_zoom_customer_type
            transcript.agency_zoom_customer_name = candidate.agency_zoom_customer_name
            return True
    return False


_NO_DATA_VALUES = {
    "", "none", "n/a", "na", "no", "-", "not mentioned", "none noted",
    "not applicable", "no data available", "no data available.", "nothing noted",
}


def _has_meaningful_value(value) -> bool:
    cleaned = _clean_string(value)
    return bool(cleaned) and cleaned.strip().lower() not in _NO_DATA_VALUES


def _transcript_red_flag_reasons(data) -> list[str]:
    """Warnings worth flagging on a call; accepts a payload or a stored row."""
    reasons = []
    red_flags = getattr(data, "eo_red_flags", None)
    liability = getattr(data, "agent_statements_liability", None)
    confidence = getattr(data, "confidence_score", None)

    if _has_meaningful_value(red_flags):
        prefix = "HIGH RISK — " if "high risk" in red_flags.lower() else ""
        reasons.append(f"{prefix}E&O red flags: {red_flags[:400]}")
    if _has_meaningful_value(liability):
        reasons.append(f"Agent statement implying coverage/binding: {liability[:400]}")
    if confidence is not None and confidence < RED_FLAG_MIN_CONFIDENCE:
        reasons.append(f"Low analysis confidence score: {confidence} (threshold {RED_FLAG_MIN_CONFIDENCE})")
    return reasons


def _send_assignment_email(transcript, user_email: str):
    """Tell the agent a call landed on their extension and needs review."""
    link = f"{FRONTEND_BASE_URL}/user/transcripts/{transcript.id}" if FRONTEND_BASE_URL else str(transcript.id)
    client = _clean_string(transcript.client_name) or _clean_string(transcript.client_number) or "Unknown caller"
    lines = [
        f"A call assigned to you is ready for review: {client}",
        "",
        f"Client: {client}",
        f"Number: {_clean_string(transcript.client_number) or 'Unknown'}",
        f"Reason for call: {_clean_string(transcript.reason_for_call) or 'Not identified'}",
        f"Call time: {transcript.start_time or 'Unknown'}",
    ]
    if transcript.queue_name:
        lines.append(f"Arrived via: {transcript.queue_name}")
    follow_up = _clean_string(transcript.follow_up_task)
    if follow_up:
        lines += ["", "Follow-up noted on the call:", follow_up]
    warnings = _transcript_red_flag_reasons(transcript)
    if warnings:
        lines += ["", "Worth a closer look on this call:"] + [f"  - {warning}" for warning in warnings]

    lines += [
        "",
        "Please review the transcription and the notes, correct anything the AI got wrong,",
        "and approve the transcript when it is accurate.",
        "",
        f"Open the call: {link}",
    ]

    alerts.send_email_async(
        subject=f"Review your call: {client}",
        body_text="\n".join(lines),
        to_addresses=[user_email],
    )


def _seed_extension_names():
    """Fill in blank agent names from EXTENSION_NAME_MAP.

    Unlike the email seeding below this runs on every start, because it can
    only ever fill a name that is empty. That makes it safe in the way
    re-seeding emails was not: there is no deletion to undo, and a name edited
    on the dashboard is left exactly as it was edited.
    """
    entries = [entry.strip() for entry in EXTENSION_NAME_MAP.split(",") if entry.strip()]
    if not entries:
        return

    wanted = {}
    for entry in entries:
        if ":" not in entry:
            logger.warning("Ignoring malformed EXTENSION_NAME_MAP entry: %s", entry)
            continue
        extension, name = (part.strip() for part in entry.split(":", 1))
        if extension and name:
            wanted[extension] = name
    if not wanted:
        return

    db = SessionLocal()
    try:
        filled = 0
        for user in db.query(models.UserToken).all():
            name = wanted.get(_clean_string(user.user_id) or "")
            if name and not _clean_string(user.display_name):
                user.display_name = name
                filled += 1
        if filled:
            db.commit()
            logger.info("Named %s extension(s) from EXTENSION_NAME_MAP", filled)
    except Exception:
        logger.exception("Failed to seed extension names")
    finally:
        db.close()


def agent_display_name(user) -> str:
    """What to call this person, falling back to the number on their line."""
    if user is None:
        return ""
    return (_clean_string(getattr(user, "display_name", None))
            or _clean_string(getattr(user, "agency_zoom_employee_name", None))
            or _clean_string(getattr(user, "user_id", None))
            or "")


def _agent_choices(db: Session) -> list[dict]:
    """Every assignable agent, as the extension to store and the name to show."""
    users = db.query(models.UserToken).order_by(models.UserToken.user_id).all()
    seen, choices = set(), []
    for user in users:
        extension = _clean_string(user.user_id)
        if not extension or extension in seen:
            continue
        seen.add(extension)
        choices.append({"id": extension, "name": agent_display_name(user)})
    return choices


def _viewer_extension(db: Session, admin) -> Optional[str]:
    """The extension of whoever is looking at the page, if it can be told.

    The portal signs people in by email, and users_tokens is what ties an email
    to the line their calls arrive on. Without that link there is no honest way
    to say which calls are theirs -- so the page shows everything rather than
    guessing, which is the right way round: seeing too much is a nuisance,
    seeing nothing looks like the app is broken.
    """
    email = _clean_string(getattr(admin, "username", None))
    if not email:
        return None
    user = (
        db.query(models.UserToken)
        .filter(func.lower(models.UserToken.email) == email.lower())
        .first()
    )
    return _clean_string(user.user_id) if user else None


def _seed_extension_emails():
    """Create user records from EXTENSION_EMAIL_MAP the first time the app runs.

    Seeding runs only while there are no users at all. Re-seeding on every
    start would undo deletions: a user removed on the dashboard came back on
    the next deploy, so deleting never appeared to work. Once any user exists
    the dashboard is the only thing that decides who is registered.
    """
    entries = [entry.strip() for entry in EXTENSION_EMAIL_MAP.split(",") if entry.strip()]
    if not entries:
        return

    db = SessionLocal()
    try:
        if db.query(models.UserToken).first() is not None:
            return

        for entry in entries:
            if ":" not in entry:
                logger.warning("Ignoring malformed EXTENSION_EMAIL_MAP entry: %s", entry)
                continue
            extension, email = (part.strip() for part in entry.split(":", 1))
            if not extension or not email:
                continue
            db.add(models.UserToken(token_id=str(uuid.uuid4()), user_id=extension, email=email))
            logger.info("Registered extension %s for assignment emails", extension)
        db.commit()
    except Exception:
        logger.exception("Failed to seed extension emails")
    finally:
        db.close()


def _local_tz():
    try:
        return ZoneInfo(BUSINESS_TZ)
    except Exception:
        return timezone.utc


def _cleanup_audio_cache_once():
    cache_dir = os.path.abspath(LOCAL_AUDIO_CACHE_DIR)
    if not os.path.isdir(cache_dir):
        return
    cutoff = time.time() - AUDIO_CACHE_RETENTION_DAYS * 86400
    removed = 0
    for filename in os.listdir(cache_dir):
        path = os.path.join(cache_dir, filename)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            logger.warning("Could not remove cached audio file %s", path)
    if removed:
        logger.info("Audio cache cleanup removed %s file(s) older than %s days", removed, AUDIO_CACHE_RETENTION_DAYS)

    # Clear stale local_audio_path references so playback falls back to RingCentral
    db = SessionLocal()
    try:
        rows = (
            db.query(models.TranscriptResponse)
            .filter(models.TranscriptResponse.local_audio_path.isnot(None))
            .all()
        )
        changed = False
        for row in rows:
            if not get_existing_local_audio_path(row.local_audio_path):
                row.local_audio_path = None
                changed = True
        if changed:
            db.commit()
    finally:
        db.close()


def _audio_cache_cleanup_loop():
    while True:
        try:
            _cleanup_audio_cache_once()
        except Exception:
            logger.exception("Audio cache cleanup failed")
        time.sleep(86400)


@app.on_event("startup")
def bootstrap_admin_account():
    # One-time admin recovery: set ADMIN_BOOTSTRAP_USERNAME and
    # ADMIN_BOOTSTRAP_PASSWORD in the environment, deploy, log in, then
    # remove both variables.
    username = _clean_string(os.getenv("ADMIN_BOOTSTRAP_USERNAME"))
    password = os.getenv("ADMIN_BOOTSTRAP_PASSWORD") or ""
    if not username or len(password) < 8:
        return

    db = SessionLocal()
    try:
        admin = db.query(models.Admin).filter(models.Admin.username == username).first()
        if admin:
            admin.password_hash = auth.hash_password(password)
            logger.info("Bootstrap: reset password for admin '%s'", username)
        else:
            db.add(models.Admin(
                admin_id=str(uuid.uuid4()),
                username=username,
                password_hash=auth.hash_password(password),
            ))
            logger.info("Bootstrap: created admin '%s'", username)
        db.commit()
    except Exception:
        logger.exception("Bootstrap admin failed")
    finally:
        db.close()


@app.on_event("startup")
def seed_extension_emails_on_startup():
    _seed_extension_emails()
    _seed_extension_names()


@app.on_event("startup")
def start_background_jobs():
    threading.Thread(target=_audio_cache_cleanup_loop, name="audio-cache-cleanup", daemon=True).start()


@app.get("/", response_class=HTMLResponse)
# Render the admin login page.
def login_page(request: Request):
    # Someone who came from the hub has no password here. Their sign-in lasts an
    # hour; the hub renews it, after checking the account is still active.
    from cbi_central_sso import HUB_COOKIE, valid_origin
    hub = valid_origin(request.cookies.get(HUB_COOKIE))
    if hub and not request.cookies.get("access_token"):
        return RedirectResponse(url=f"{hub}/transcripts", status_code=303, headers={"Cache-Control": "no-store"})
    context = {"request": request, "error": None}
    return templates.TemplateResponse(request, "login.html", context)


@app.get("/sso")
def portal_sso(request: Request, code: str = "", destination: str = "", db: Session = Depends(get_db)):
    """Exchange a one-time portal code and create the transcript session."""
    if not code:
        return RedirectResponse(url="/", status_code=303)
    portal = (os.getenv("PORTAL_BASE_URL") or
              "https://columbia-basin-eo-forms-production.up.railway.app").rstrip("/")
    try:
        exchange = requests.post(
            f"{portal}/api/sso/transcripts/exchange",
            json={"code": code}, timeout=10,
        )
        exchange.raise_for_status()
        user = exchange.json().get("user") or {}
        email = _clean_string(user.get("email")).lower()
        if not email:
            raise ValueError("Portal did not return an email address")
        from cbi_central_sso import HUB_COOKIE, destination_for, valid_origin
        role = "admin" if _clean_string(user.get("role")) == "admin" else "agent"
        try:
            target = destination_for(destination, role, os.getenv("CBI_CARRIER_PORTAL_ENABLED", "false").lower() == "true")
        except (ValueError, PermissionError):
            return render_template(
                request, "error.html",
                {"error_message": "Carrier Connect is not turned on yet.",
                 "back_url": hub_url(request)}, status_code=403)
        admin = db.query(models.Admin).filter(models.Admin.username == email).first()
        if not admin:
            # Portal users authenticate only through the one-time handoff. A
            # random unknown password keeps the legacy local login unusable.
            admin = models.Admin(
                admin_id=str(uuid.uuid4()), username=email,
                password_hash=auth.hash_password(uuid.uuid4().hex + uuid.uuid4().hex),
            )
            db.add(admin)
            db.commit()
        access_token = auth.create_access_token(data={
            "sub": email,
            "portal_role": role,
            "portal_name": _clean_string(user.get("agent_name")) or email,
        })
        response = RedirectResponse(url=target, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.set_cookie(
            key="access_token", value=access_token, httponly=True,
            secure=True, samesite="lax", max_age=auth.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        )
        home = valid_origin(user.get("home"))
        if home:
            response.set_cookie(key=HUB_COOKIE, value=home, httponly=True,
                                secure=True, samesite="lax", max_age=8 * 60 * 60)
        return response
    except Exception:
        logger.exception("Portal single sign-on failed")
        return render_template(
            request, "error.html",
            {"error_message": "Portal sign-in could not be completed. Return to the portal and try again.",
             "back_url": portal}, status_code=401,
        )


@app.get("/portal/logout")
def central_portal_logout():
    if os.getenv("CBI_CENTRAL_LOGOUT_ENABLED", "false").lower() != "true":
        raise HTTPException(404, "Central logout is not enabled")
    from cbi_central_sso import portal_return_url
    try:
        target = portal_return_url(os.getenv("PORTAL_BASE_URL", ""))
    except ValueError:
        raise HTTPException(503, "Central portal is not configured") from None
    response = RedirectResponse(url=target, status_code=303,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    response.delete_cookie(key="access_token", path="/", secure=True, httponly=True, samesite="lax")
    return response


@app.post("/admin/login")
# Authenticate an admin user and start the dashboard session.
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    admin = auth.authenticate_admin(db, username, password)
    if not admin:
        context = {"request": request, "error": "Invalid username or password"}
        return templates.TemplateResponse(request, "login.html", context, status_code=401)

    access_token = auth.create_access_token(data={"sub": admin.username})
    response = RedirectResponse(url="/admin/dashboard", status_code=303)
    response.set_cookie(key="access_token", value=access_token, httponly=True,
                        secure=True, samesite="lax", max_age=auth.ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    return response


@app.get("/logout")
# Clear the admin session cookie and return to the login page.
def logout(request: Request):
    # From the hub, signing out here signs out there too.
    from cbi_central_sso import HUB_COOKIE, valid_origin
    hub = valid_origin(request.cookies.get(HUB_COOKIE))
    response = RedirectResponse(url=f"{hub}/logout" if hub else "/", status_code=303)
    response.delete_cookie(key="access_token")
    response.delete_cookie(key=HUB_COOKIE)
    return response


@app.get("/admin/dashboard")
# Render the dashboard with all registered notification users.
def dashboard(request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    users_tokens = db.query(models.UserToken).all()
    registered_ids = {token.user_id for token in users_tokens}

    # Extensions seen on recent calls, so each one can be mapped to an agent
    extension_rows = (
        db.query(
            models.TranscriptResponse.extension_number,
            models.TranscriptResponse.extension_name,
            func.count(models.TranscriptResponse.id).label("call_count"),
        )
        .filter(models.TranscriptResponse.extension_number.isnot(None))
        .group_by(
            models.TranscriptResponse.extension_number,
            models.TranscriptResponse.extension_name,
        )
        .order_by(desc("call_count"))
        .all()
    )
    seen_extensions = [
        {
            "number": row.extension_number,
            "name": row.extension_name or "",
            "calls": row.call_count,
            "registered": row.extension_number in registered_ids,
        }
        for row in extension_rows
    ]

    # When calls stop appearing the cause is almost always one of these three,
    # and none of them were visible anywhere before.
    cursor_state = (
        db.query(models.WebhookState)
        .filter(models.WebhookState.state_key == WEBHOOK_STATE_KEY)
        .first()
    )
    newest_call = db.query(func.max(models.TranscriptResponse.start_time)).scalar()
    sync_status = {
        "cursor": _clean_string(getattr(cursor_state, "start_time_raw", None))
        or _format_utc_timestamp(_ensure_utc_datetime(getattr(cursor_state, "start_time", None))),
        "newest_call": newest_call,
        "pending_reprocess": db.query(models.ReprocessRequest).order_by(
            models.ReprocessRequest.start_time.asc()).all(),
        "stuck_recordings": db.query(models.TranscriptionAttempt).order_by(
            desc(models.TranscriptionAttempt.updated_at)).limit(10).all(),
    }

    context = {
        "request": request,
        "users_tokens": users_tokens,
        "seen_extensions": seen_extensions,
        "sync_status": sync_status,
    }
    return templates.TemplateResponse(request, "dashboard.html", context)


@app.get("/admin/add-user", response_class=HTMLResponse)
# Render the add-user form page.
def add_user_page(request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    employees, employee_error = list_agency_zoom_employees_with_error()
    return templates.TemplateResponse(request, "add_user.html", {
        "request": request, "employees": employees, "employee_error": employee_error})


def _agency_zoom_employee_name(employee_id: str) -> Optional[str]:
    """Name for a hand-entered Agency Zoom user id, so the dashboard reads well."""
    if not employee_id:
        return None
    try:
        for employee in list_agency_zoom_employees():
            if employee.get("id") == employee_id:
                return employee.get("name")
    except Exception:
        logger.exception("Could not name Agency Zoom employee %s", employee_id)
    return None


BAD_TRANSFER = "Nothing+was+saved.+The+transfer+number+must+be+a+10-digit+US+phone+number."


def carrier_transfer_number(db: Session, username: str) -> str | None:
    """The phone a carrier call goes back to for this login, matched by email.

    None when there is no number, or when two entries disagree: a guess would
    connect the carrier to the wrong person."""
    rows = db.query(models.UserToken.transfer_number).filter(
        func.lower(func.trim(models.UserToken.email)) == username.strip().lower(),
        models.UserToken.transfer_number.isnot(None)).distinct().all()
    return rows[0][0] if len(rows) == 1 else None


@app.post("/admin/add-user")
# Save a new notification user token.
def add_user(
    request: Request,
    user_id: str = Form(...),
    display_name: str = Form(""),
    email: str = Form(""),
    user_token: str = Form(""),
    agency_zoom_employee_id: str = Form(""),
    agency_zoom_employee_id_manual: str = Form(""),
    transfer_number: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    from carrier_connect_portal import us_number
    transfer = us_number(transfer_number)
    if _clean_string(transfer_number) and not transfer:
        return RedirectResponse(url="/admin/dashboard?error=" + BAD_TRANSFER, status_code=303)

    chosen = _clean_string(agency_zoom_employee_id_manual) or _clean_string(agency_zoom_employee_id)
    new_user = models.UserToken(
        token_id=str(uuid.uuid4()),
        user_id=_clean_string(user_id),
        display_name=_clean_string(display_name),
        email=_clean_string(email),
        token=_clean_string(user_token),
        agency_zoom_employee_id=chosen,
        agency_zoom_employee_name=_agency_zoom_employee_name(chosen),
        transfer_number=transfer,
    )
    db.add(new_user)
    db.commit()
    return RedirectResponse(url="/admin/dashboard", status_code=303)


@app.get("/admin/import-agents", response_class=HTMLResponse)
# Preview each agent's direct number from RingCentral; saves nothing.
def import_agents_page(request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)
    from ringcentral_agents import DirectoryError, build_plan, fetch_directory
    try:
        users = db.query(models.UserToken).order_by(models.UserToken.user_id).all()
        context = {"plan": build_plan(users, fetch_directory())}
    except DirectoryError as exc:
        context = {"error": str(exc)}
    return templates.TemplateResponse(request, "import_agents.html", {"request": request, **context})


async def _submitted_form(request: Request):
    return await request.form()


@app.post("/admin/import-agents")
# Save the ticked rows, or none of them if any number is unusable.
def import_agents(request: Request, form=Depends(_submitted_form), db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)
    from urllib.parse import quote_plus
    from carrier_connect_portal import us_number

    def back(message):
        return RedirectResponse(url="/admin/dashboard?error=" + quote_plus(message), status_code=303)

    rows = []
    for i in form.getlist("pick"):
        row = {k: _clean_string(form.get(f"{k}_{i}")) for k in ("token_id", "extension", "name", "email", "number")}
        row["transfer"] = us_number(row["number"])
        if not row["extension"] or not row["transfer"]:
            return back(f"Nothing was saved. {row['name'] or row['extension'] or 'One agent'} needs a 10-digit US phone number.")
        rows.append(row)
    if not rows:
        return back("Nothing was saved, because no agents were ticked.")
    for row in rows:
        user = (db.query(models.UserToken).filter(models.UserToken.token_id == row["token_id"]).first()
                if row["token_id"] else None)
        if row["token_id"] and not user:
            continue  # deleted while the page was open
        if not user:
            if db.query(models.UserToken).filter(models.UserToken.user_id == row["extension"]).first():
                continue  # already added, for example by a second click
            user = models.UserToken(token_id=str(uuid.uuid4()), user_id=row["extension"], display_name=row["name"])
            db.add(user)
        user.transfer_number = row["transfer"]
        user.email = row["email"] or user.email
    db.commit()
    return RedirectResponse(url="/admin/dashboard?updated=1", status_code=303)


@app.get("/admin/delete-user/{token_id}")
# Delete a stored notification user token.
def delete_user(token_id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    user = db.query(models.UserToken).filter(models.UserToken.token_id == token_id).first()
    if user is None:
        return RedirectResponse(
            url="/admin/dashboard?error=That+user+no+longer+exists", status_code=303)

    extension = user.user_id
    db.delete(user)
    db.commit()
    logger.info("Deleted user %s", extension)
    return RedirectResponse(url=f"/admin/dashboard?deleted={extension}", status_code=303)


@app.get("/admin/edit-user/{token_id}", response_class=HTMLResponse)
# Render the edit page for a stored user token.
def edit_user_page(token_id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/admin/transcripts", status_code=303)
    user = db.query(models.UserToken).filter(models.UserToken.token_id == token_id).first()
    employees, employee_error = list_agency_zoom_employees_with_error()
    return templates.TemplateResponse(request, "edit_user.html", {
        "request": request, "user": user, "employees": employees,
        "employee_error": employee_error})


@app.post("/admin/edit-user/{token_id}")
# Update an existing notification user token.
def update_user(
    token_id: str,
    request: Request,
    user_id: str = Form(""),
    display_name: str = Form(""),
    email: str = Form(""),
    user_token: str = Form(""),
    agency_zoom_employee_id: str = Form(""),
    agency_zoom_employee_id_manual: str = Form(""),
    transfer_number: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/admin/transcripts", status_code=303)
    user = db.query(models.UserToken).filter(models.UserToken.token_id == token_id).first()
    from carrier_connect_portal import us_number
    transfer = us_number(transfer_number)
    if _clean_string(transfer_number) and not transfer:
        return RedirectResponse(url="/admin/dashboard?error=" + BAD_TRANSFER, status_code=303)
    if user:
        user.transfer_number = transfer
        # Editable because a user saved with an email here matches no call at
        # all, and there was previously no way to correct it
        user.user_id = _clean_string(user_id) or user.user_id
        user.display_name = _clean_string(display_name)
        user.email = _clean_string(email)
        user.token = _clean_string(user_token)
        # A typed id wins, so the mapping is editable even when the picker
        # cannot load; the picker writes into that same field in the browser.
        chosen = _clean_string(agency_zoom_employee_id_manual) or _clean_string(agency_zoom_employee_id)
        if chosen != user.agency_zoom_employee_id:
            user.agency_zoom_employee_id = chosen
            user.agency_zoom_employee_name = _agency_zoom_employee_name(chosen)
        db.commit()
    return RedirectResponse(url="/admin/dashboard?updated=1", status_code=303)


@app.get("/admin/transcripts")
# Render the transcript list for admin review, with server-side filters and pagination.
def list_transcripts(request: Request, db: Session = Depends(get_db)):
    admin = get_logged_in_admin(request, db)
    if not admin:
        return RedirectResponse(url="/", status_code=303)

    params = request.query_params
    q = _clean_string(params.get("q"))
    status_filter = _clean_string(params.get("status"))
    assigned_filter = _clean_string(params.get("assigned_to"))
    date_from = _clean_string(params.get("date_from"))
    date_to = _clean_string(params.get("date_to"))
    try:
        page = max(int(params.get("page") or 1), 1)
    except ValueError:
        page = 1
    try:
        per_page = min(max(int(params.get("per_page") or 50), 10), 200)
    except ValueError:
        per_page = 50

    # Only ever hides a call that positively says it was short. A missing
    # length is not a short call, and neither is a zero -- a zero-second
    # recording is far more likely a field nobody filled in than a call that
    # truly lasted no time. With the threshold off, nothing is hidden at all.
    long_enough = or_(
        models.TranscriptResponse.usage_sec.is_(None),
        models.TranscriptResponse.usage_sec <= 0,
        models.TranscriptResponse.usage_sec >= MIN_CALL_SECONDS,
    ) if MIN_CALL_SECONDS else sqlalchemy_true()

    query = db.query(models.TranscriptResponse).filter(long_enough)
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                models.TranscriptResponse.client_name.ilike(like),
                models.TranscriptResponse.client_number.ilike(like),
                models.TranscriptResponse.caller_number.ilike(like),
                models.TranscriptResponse.from_name.ilike(like),
                models.TranscriptResponse.recordingID.ilike(like),
                models.TranscriptResponse.owner_id.ilike(like),
                models.TranscriptResponse.agency_zoom_customer_name.ilike(like),
            )
        )
    if status_filter in {status.value for status in models.TranscriptStatus}:
        query = query.filter(models.TranscriptResponse.status == status_filter)
    # An agent opening this page wants their own work, not the agency's. The
    # default is theirs plus anything nobody owns yet -- because unassigned
    # calls are precisely the ones that get missed when everybody assumes
    # somebody else can see them. "All assignees" is one click away.
    viewer_extension = _viewer_extension(db, admin)
    unowned = or_(
        models.TranscriptResponse.assigned_to.is_(None),
        models.TranscriptResponse.assigned_to == "",
    )
    if assigned_filter == "unassigned":
        query = query.filter(unowned)
    elif assigned_filter == "all":
        pass
    elif assigned_filter:
        query = query.filter(models.TranscriptResponse.assigned_to == assigned_filter)
    elif viewer_extension:
        query = query.filter(
            or_(models.TranscriptResponse.assigned_to == viewer_extension, unowned))
    parsed_from = _parse_iso_datetime(date_from)
    if parsed_from:
        query = query.filter(models.TranscriptResponse.start_time >= parsed_from)
    parsed_to = _parse_iso_datetime(date_to)
    if parsed_to:
        query = query.filter(models.TranscriptResponse.start_time < parsed_to + timedelta(days=1))

    total_filtered = query.count()
    pages = max(math.ceil(total_filtered / per_page), 1)
    page = min(page, pages)
    transcripts = (
        query.order_by(
            models.TranscriptResponse.start_time.desc().nullslast(),
            desc(models.TranscriptResponse.created_at),
        )
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    total_all = db.query(func.count(models.TranscriptResponse.id)).filter(long_enough).scalar() or 0
    approved_count = (
        db.query(func.count(models.TranscriptResponse.id))
        .filter(long_enough)
        .filter(models.TranscriptResponse.status == models.TranscriptStatus.approved.value)
        .scalar()
    ) or 0
    pending_count = total_all - approved_count

    # The extension is what gets stored; the name is what gets read
    agents = _agent_choices(db)

    filter_params = {
        "q": q or "",
        "status": status_filter or "",
        "assigned_to": assigned_filter or "",
        "date_from": date_from or "",
        "date_to": date_to or "",
        "per_page": per_page,
    }
    base_query_string = "&".join(
        f"{key}={value}" for key, value in filter_params.items() if value not in ("", None)
    )

    return templates.TemplateResponse(request, "transcripts.html", {
        "request": request,
        "transcripts": transcripts,
        "agents": agents,
        "viewer_extension": viewer_extension,
        "viewer_name": next((a["name"] for a in agents if a["id"] == viewer_extension), ""),
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "total_filtered": total_filtered,
        "total_all": total_all,
        "approved_count": approved_count,
        "pending_count": pending_count,
        "filters": filter_params,
        "base_query_string": base_query_string,
        "row_offset": (page - 1) * per_page,
    })


@app.get("/admin/analytics")
# Render call analytics: volume, sentiment, red flags, and per-line breakdowns.
def analytics_page(request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    try:
        days = min(max(int(request.query_params.get("days") or 30), 7), 365)
    except ValueError:
        days = 30
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

    rows = (
        db.query(models.TranscriptResponse)
        .filter(
            or_(
                models.TranscriptResponse.start_time >= cutoff,
                models.TranscriptResponse.start_time.is_(None),
            ),
            models.TranscriptResponse.created_at >= cutoff,
        )
        .all()
    )

    daily_counts: dict[str, int] = {}
    sentiment_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    owner_counts: dict[str, int] = {}
    flagged_count = 0
    follow_up_count = 0
    total_seconds = 0

    for row in rows:
        stamp = row.start_time or row.created_at
        if stamp:
            daily_counts[stamp.strftime("%Y-%m-%d")] = daily_counts.get(stamp.strftime("%Y-%m-%d"), 0) + 1
        sentiment = (_clean_string(row.customer_sentiment) or "Unknown").capitalize()
        sentiment_counts[sentiment] = sentiment_counts.get(sentiment, 0) + 1
        reason = _clean_string(row.reason_for_call) or "Unknown"
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        owner = _clean_string(row.owner_id) or "Unknown"
        owner_counts[owner] = owner_counts.get(owner, 0) + 1
        if _has_meaningful_value(row.eo_red_flags):
            flagged_count += 1
        if row.follow_up_needed:
            follow_up_count += 1
        if row.usage_sec:
            total_seconds += row.usage_sec

    daily_series = sorted(daily_counts.items())
    max_daily = max(daily_counts.values(), default=1)

    def _sorted_counts(counts: dict[str, int], limit: int = 10):
        ordered = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:limit]
        peak = max((count for _, count in ordered), default=1)
        return [(label, count, round(count * 100 / peak)) for label, count in ordered]

    return templates.TemplateResponse(request, "analytics.html", {
        "request": request,
        "days": days,
        "total_calls": len(rows),
        "flagged_count": flagged_count,
        "follow_up_count": follow_up_count,
        "total_minutes": round(total_seconds / 60),
        "daily_series": [(day, count, round(count * 100 / max_daily)) for day, count in daily_series],
        "sentiment_counts": _sorted_counts(sentiment_counts),
        "reason_counts": _sorted_counts(reason_counts),
        "owner_counts": _sorted_counts(owner_counts),
    })


@app.get("/admin/admins")
# Render the admin account management page.
def admins_page(request: Request, db: Session = Depends(get_db)):
    current_admin = get_logged_in_transcript_admin(request, db)
    if not current_admin:
        return RedirectResponse(url="/", status_code=303)

    admins = db.query(models.Admin).order_by(models.Admin.username).all()
    return templates.TemplateResponse(request, "admins.html", {
        "request": request,
        "admins": admins,
        "current_admin": current_admin,
        "error": request.query_params.get("error"),
        "created": request.query_params.get("created"),
    })


@app.post("/admin/admins/add")
# Create an additional admin login.
def add_admin(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    cleaned_username = _clean_string(username)
    if not cleaned_username or len(password) < 8:
        return RedirectResponse(
            url="/admin/admins?error=Username+required+and+password+must+be+at+least+8+characters",
            status_code=303,
        )
    if db.query(models.Admin).filter(models.Admin.username == cleaned_username).first():
        return RedirectResponse(url="/admin/admins?error=Username+already+exists", status_code=303)

    db.add(models.Admin(
        admin_id=str(uuid.uuid4()),
        username=cleaned_username,
        password_hash=auth.hash_password(password),
    ))
    db.commit()
    return RedirectResponse(url="/admin/admins?created=1", status_code=303)


@app.post("/admin/admins/{admin_id}/delete")
# Delete an admin login (cannot delete yourself or the last remaining admin).
def delete_admin(admin_id: str, request: Request, db: Session = Depends(get_db)):
    current_admin = get_logged_in_transcript_admin(request, db)
    if not current_admin:
        return RedirectResponse(url="/", status_code=303)

    if current_admin.admin_id == admin_id:
        return RedirectResponse(url="/admin/admins?error=You+cannot+delete+your+own+account", status_code=303)
    if (db.query(func.count(models.Admin.admin_id)).scalar() or 0) <= 1:
        return RedirectResponse(url="/admin/admins?error=Cannot+delete+the+last+admin", status_code=303)

    target = db.query(models.Admin).filter(models.Admin.admin_id == admin_id).first()
    if target:
        db.delete(target)
        db.commit()
    return RedirectResponse(url="/admin/admins", status_code=303)


@app.post("/admin/transcripts/bulk-delete")
# Delete multiple transcript records at once.
def bulk_delete_transcripts(
    request: Request,
    ids: Optional[List[str]] = Form(None),
    confirmation: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    # Checked server-side as well as in the browser, so deleting a batch of
    # calls cannot happen without someone typing the word.
    if _clean_string(confirmation) != "DELETE":
        return RedirectResponse(
            url="/admin/transcripts?error=Type+DELETE+to+confirm+deleting+these+calls",
            status_code=303,
        )

    deleted = 0
    if ids:
        for id in ids:
            transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
            if transcript:
                _remember_deleted_recording(db, transcript)
                delete_local_audio_file(getattr(transcript, "local_audio_path", None))
                db.delete(transcript)
                deleted += 1
        db.commit()
        logger.info("Deleted %s transcripts in bulk", deleted)

    return RedirectResponse(url=f"/admin/transcripts?deleted={deleted}", status_code=303)


@app.post("/admin/transcripts/{id}/assign")
# Assign a transcript to a user.
def assign_transcript(id: str, assigned_to: str = Form(""), db: Session = Depends(get_db)):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if not transcript:
        return JSONResponse(content={"status": "ok", "emailed": False})

    new_assignee = _clean_string(assigned_to)
    changed = new_assignee != _clean_string(transcript.assigned_to)
    transcript.assigned_to = new_assignee
    db.commit()

    # Assigning by hand should notify the agent, same as an automatic assignment
    emailed = False
    if ASSIGNMENT_EMAILS_ENABLED and changed and new_assignee:
        recipient_email = _assigned_review_email(db, transcript)
        if recipient_email:
            try:
                _send_assignment_email(transcript, recipient_email)
                emailed = True
            except Exception:
                logger.exception("Failed to send assignment email for transcript %s", transcript.id)
        else:
            logger.info(
                "No direct email for the Agency Zoom assignee on user %s; assignment email skipped",
                new_assignee,
            )

    return JSONResponse(content={"status": "ok", "emailed": emailed})


@app.post("/admin/test-email")
# Send a test message so email configuration can be checked without waiting for a call.
def send_test_email(request: Request, user_id: str = Form(""), db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    if not alerts.is_smtp_configured():
        return JSONResponse(status_code=400, content={
            "status": "error",
            "detail": "SMTP is not configured. Set SMTP_HOST, SMTP_USER and SMTP_PASSWORD in Railway.",
        })

    target = _clean_string(user_id)
    query = db.query(models.UserToken).filter(models.UserToken.email.isnot(None))
    if target:
        query = query.filter(models.UserToken.user_id == target)
    recipients = [(user.user_id, user.email) for user in query.all()]

    if not recipients:
        return JSONResponse(status_code=400, content={
            "status": "error",
            "detail": "No users have an email address yet. Add one on this page, "
                      "or set EXTENSION_EMAIL_MAP in Railway.",
        })

    results = []
    for extension, email in recipients:
        # Send synchronously so the real SMTP error can be reported back
        ok = alerts.send_email(
            subject="Test email from CBI Transcripts",
            body_text=(
                f"This is a test message for extension {extension}.\n\n"
                "If you received it, call assignment emails will reach you."
            ),
            to_addresses=[email],
        )
        results.append({"user_id": extension, "email": email, "sent": ok})

    all_sent = all(item["sent"] for item in results)
    return JSONResponse(status_code=200 if all_sent else 502, content={
        "status": "ok" if all_sent else "error",
        "results": results,
        "detail": "" if all_sent else "SMTP rejected the message. Check the deploy logs for the exact error.",
    })


@app.get("/api/transcripts/{id}/agencyzoom/search")
# Search Agency Zoom customers and leads for a transcript, by phone or name.
def agency_zoom_search(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    explicit_query = _clean_string(request.query_params.get("q"))
    if explicit_query:
        attempts = [(explicit_query, "your search")]
    else:
        # Widen automatically: phone first, then the names we know for the call
        attempts = [
            (_clean_string(transcript.client_number), "client number"),
            (_clean_string(transcript.caller_number), "caller number"),
            (_clean_string(transcript.client_name), "client name"),
            (_clean_string(transcript.from_name), "caller name"),
        ]
        if transcript.on_behalf_of_client:
            # The number and caller ID are the carrier's; only the client's
            # name from the call can find the client
            attempts = [(_clean_string(transcript.client_name), "client name")]
        attempts = [(value, label) for value, label in attempts if value]

    if not attempts:
        return JSONResponse(content={"query": None, "query_label": None, "results": []})

    call_digits = _last_ten_digits(transcript.client_number) or _last_ten_digits(transcript.caller_number)
    used_query = attempts[0][0]
    used_label = attempts[0][1]
    unique_results: list[dict] = []

    for value, label in attempts:
        try:
            found = search_agency_zoom_customers(value) + search_agency_zoom_leads(value)
        except Exception as exc:
            logger.exception("Agency Zoom search failed for transcript %s", id)
            raise HTTPException(status_code=502, detail=f"Agency Zoom search failed: {exc}") from exc

        seen: set[str] = set()
        unique_results = []
        for result in found:
            key = f"{result.get('type')}:{result.get('id')}"
            if result.get("id") and key not in seen:
                seen.add(key)
                # A copy: these come from the cached directory, and the
                # policies added below must not stick to the cache
                result = dict(result)
                # Flag records whose phone matches this call exactly
                result["exact_phone"] = bool(
                    call_digits and _last_ten_digits(result.get("phone")) == call_digits
                )
                unique_results.append(result)

        if unique_results:
            used_query, used_label = value, label
            break

    # Nothing by phone, name or email: it may be a policy number
    if not unique_results and explicit_query:
        unique_results = find_agency_zoom_customers_by_policy_number(explicit_query)
        if unique_results:
            used_query, used_label = explicit_query, "policy number"

    # Exact phone matches first, then customers before leads, then by name
    unique_results.sort(
        key=lambda record: (
            not record.get("exact_phone"),
            record.get("type") != "customer",
            (record.get("name") or "").lower(),
        )
    )

    # Each customer shown with its policies and their producers, so the client
    # and the policy the call is about are picked together
    try:
        attach_agency_zoom_policies([r for r in unique_results if "policies" not in r])
    except Exception:
        logger.exception("Could not list policies for the Agency Zoom search on transcript %s", id)

    return JSONResponse(content={
        "query": used_query,
        "query_label": used_label,
        "results": unique_results,
    })


def _clean_stored_note(db: Session, transcript) -> None:
    """Take the analysis's stock disclaimers out of a note already on file.

    Stripping at ingest only helps calls transcribed since. Every note written
    before that still carried the wording, and would have gone on carrying it
    until somebody happened to re-link the call -- so the note is cleaned when
    it is looked at, once, and saved that way.
    """
    if transcript is None:
        return
    original = transcript.crm_note or ""
    if not original.strip():
        return
    cleaned = client_note_email.strip_boilerplate(original)
    if cleaned and cleaned != original:
        transcript.crm_note = cleaned
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not save the cleaned note for transcript %s", transcript.id)


def _task_key(task_text: str) -> str:
    """Identifies a task by its words, so rewording it starts it afresh."""
    return hashlib.sha256(" ".join(task_text.lower().split()).encode("utf-8")).hexdigest()[:16]


def _task_state(transcript) -> dict:
    try:
        return json.loads(transcript.follow_up_task_state or "{}")
    except (ValueError, TypeError):
        return {}


def _save_task_state(transcript, state: dict) -> None:
    transcript.follow_up_task_state = json.dumps(state)


def _agency_now():
    """The agency's local time, not the server's UTC clock."""
    try:
        timezone_info = ZoneInfo(BUSINESS_TZ)
    except Exception:
        timezone_info = timezone.utc
    return datetime.now(timezone_info)


def _agency_today():
    """The agency's calendar day, not the server's UTC date."""
    return _agency_now().date()


def _task_dispatch_time():
    """The time of day a scheduled task is sent to Agency Zoom, in agency time."""
    try:
        return datetime.strptime(AGENCY_ZOOM_TASK_DISPATCH_TIME, "%H:%M").time()
    except ValueError:
        logger.warning("Unusable AGENCY_ZOOM_TASK_DISPATCH_TIME %r; using 10:00",
                       AGENCY_ZOOM_TASK_DISPATCH_TIME)
        return datetime.strptime("10:00", "%H:%M").time()


def _scheduled_due_date(value: Optional[str]) -> str:
    """A validated YYYY-MM-DD date, defaulting to tomorrow in agency time."""
    chosen = (_clean_string(value) or "").split(" ")[0]
    if chosen:
        try:
            datetime.strptime(chosen, "%Y-%m-%d")
            return chosen
        except ValueError:
            raise HTTPException(status_code=400, detail="Choose a valid due date.")
    return (_agency_today() + timedelta(days=1)).strftime("%Y-%m-%d")


def _store_agency_zoom_task_id(transcript, task_id: str) -> None:
    existing = [line for line in (transcript.agency_zoom_task_ids or "").splitlines() if line.strip()]
    if str(task_id) not in existing:
        transcript.agency_zoom_task_ids = "\n".join(existing + [str(task_id)])


def _dispatch_follow_up_task(db: Session, transcript, key: str) -> str:
    """Create one previously scheduled task and mark it delivered."""
    state = _task_state(transcript)
    entry = state.get(key) or {}
    if entry.get("task_id"):
        return str(entry["task_id"])

    task_text = _clean_string(entry.get("task"))
    if not task_text:
        raise ValueError("A scheduled Agency Zoom task has no task text.")

    employee_id, agent_name = _assigned_agency_zoom_agent(db, transcript)
    task_id = create_agency_zoom_task_for_transcript(
        transcript,
        task_text,
        due_date=entry.get("due_date"),
        # Whoever the agent picked for this task, else the call's own agent.
        # agent_name stays the call's agent: it is who handled the call, which
        # the task records whoever ends up doing it.
        assignee_id=_clean_string(entry.get("assignee_id")) or employee_id,
        agent_name=agent_name,
    )
    if not task_id:
        raise ValueError("Agency Zoom accepted the task but returned no id.")

    # Reload before saving because the due date may have been edited while the
    # Agency Zoom request was in flight.
    db.refresh(transcript)
    state = _task_state(transcript)
    entry = state.setdefault(key, {"task": task_text})
    entry.update({
        "task_id": str(task_id),
        "status": "added",
        "added_at": datetime.utcnow().isoformat(),
    })
    _save_task_state(transcript, state)
    _store_agency_zoom_task_id(transcript, str(task_id))
    db.commit()
    return str(task_id)


def _dispatch_due_agency_zoom_tasks_once() -> int:
    """Send locally queued tasks whose due date has arrived, from 10 AM Pacific.

    A task due today waits for the dispatch time rather than going at midnight,
    so it lands in the agent's Agency Zoom list during the working day. A task
    whose date has already passed (the app was down, or the agent picked a past
    date) goes at once.
    """
    db = SessionLocal()
    delivered = 0
    now = _agency_now()
    today = now.date()
    dispatch_open = now.time() >= _task_dispatch_time()
    try:
        transcripts = (
            db.query(models.TranscriptResponse)
            .filter(models.TranscriptResponse.follow_up_task_state.isnot(None))
            .all()
        )
        for transcript in transcripts:
            state = _task_state(transcript)
            due_keys = []
            for key, entry in state.items():
                if not isinstance(entry, dict) or entry.get("task_id"):
                    continue
                if entry.get("status") != "scheduled":
                    continue
                try:
                    due = datetime.strptime(str(entry.get("due_date") or ""), "%Y-%m-%d").date()
                except ValueError:
                    logger.error(
                        "Scheduled Agency Zoom task %s on transcript %s has an invalid due date %r",
                        key, transcript.id, entry.get("due_date"),
                    )
                    continue
                if due < today or (due == today and dispatch_open):
                    due_keys.append(key)

            for key in due_keys:
                try:
                    _dispatch_follow_up_task(db, transcript, key)
                    delivered += 1
                except Exception:
                    db.rollback()
                    logger.exception(
                        "Could not dispatch scheduled Agency Zoom task %s for transcript %s",
                        key, transcript.id,
                    )
        return delivered
    finally:
        db.close()


def _agency_zoom_task_dispatch_loop() -> None:
    while True:
        try:
            delivered = _dispatch_due_agency_zoom_tasks_once()
            if delivered:
                logger.info("Dispatched %s scheduled Agency Zoom task(s)", delivered)
        except Exception:
            logger.exception("Scheduled Agency Zoom task dispatcher failed")
        time.sleep(max(15, AGENCY_ZOOM_TASK_DISPATCH_INTERVAL_SECONDS))


@app.on_event("startup")
def start_agency_zoom_task_dispatcher():
    worker = getattr(app.state, "agency_zoom_task_dispatcher", None)
    if worker and worker.is_alive():
        return
    app.state.agency_zoom_task_dispatcher = threading.Thread(
        target=_agency_zoom_task_dispatch_loop,
        name="agency-zoom-task-dispatcher",
        daemon=True,
    )
    app.state.agency_zoom_task_dispatcher.start()


@app.post("/api/transcripts/{id}/follow-up/add")
# Schedule one follow-up task for Agency Zoom, with its own due date.
def add_follow_up_task(
    id: str,
    request: Request,
    task: str = Form(...),
    due_date: str = Form(""),
    assignee_id: str = Form(""),
    db: Session = Depends(get_db),
):
    """Queue a single task, creating it only when its due date arrives.

    Tasks are written by the analysis but not sent anywhere until somebody adds
    them. A suggestion nobody read is not a commitment the agency should be
    making to a client. Future tasks remain local until the selected calendar
    date begins in the agency's timezone.
    """
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = _load_transcript_or_404(db, id)
    task_text = _clean_string(task)
    if not task_text:
        raise HTTPException(status_code=400, detail="There is no task text to add.")

    state = _task_state(transcript)
    key = _task_key(task_text)
    if state.get(key, {}).get("task_id"):
        raise HTTPException(status_code=409, detail="That task has already been added to Agency Zoom.")

    resolved_due_date = _scheduled_due_date(
        _clean_string(due_date) or getattr(transcript, "agency_zoom_due_date", None)
    )
    previous = state.get(key) or {}
    state[key] = {
        "task": task_text,
        "due_date": resolved_due_date,
        "status": "scheduled",
        "scheduled_at": datetime.utcnow().isoformat(),
    }
    _set_task_assignee(state[key], _clean_string(assignee_id) or previous.get("assignee_id"))
    _save_task_state(transcript, state)
    db.commit()

    # The dispatcher is the only code path that creates the Agency Zoom task.
    # Keeping even today's task in the queue avoids a route request and the
    # background worker creating the same task at the same time.
    return JSONResponse(content={
        "status": "scheduled", "task_id": None, "key": key, "due_date": resolved_due_date,
        "assignee_id": state[key].get("assignee_id"), "assignee_name": state[key].get("assignee_name"),
    })


@app.post("/api/transcripts/{id}/follow-up/due-date")
# Remember a due date for one task, before it is added.
def set_follow_up_due_date(
    id: str,
    request: Request,
    task: str = Form(...),
    due_date: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = _load_transcript_or_404(db, id)
    task_text = _clean_string(task)
    if not task_text:
        raise HTTPException(status_code=400, detail="There is no task to set a date on.")

    state = _task_state(transcript)
    entry = state.setdefault(_task_key(task_text), {"task": task_text})
    if entry.get("status") == "scheduled" and not entry.get("task_id"):
        entry["due_date"] = _scheduled_due_date(due_date)
    else:
        entry["due_date"] = _clean_string(due_date) or None
    _save_task_state(transcript, state)
    db.commit()
    return JSONResponse(content={"status": "ok", "due_date": entry.get("due_date")})


@app.get("/api/transcripts/{id}/follow-up/state")
# Which follow-up tasks have been added, and the date set against each.
def get_follow_up_state(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    state = _task_state(transcript)
    tasks = [line.strip() for line in (transcript.follow_up_task or "").splitlines() if line.strip()]
    return JSONResponse(content={
        "tasks": [
            {
                "task": text,
                "key": _task_key(text),
                "task_id": state.get(_task_key(text), {}).get("task_id"),
                "due_date": state.get(_task_key(text), {}).get("due_date"),
                "status": state.get(_task_key(text), {}).get("status"),
                "assignee_id": state.get(_task_key(text), {}).get("assignee_id"),
                "assignee_name": state.get(_task_key(text), {}).get("assignee_name"),
            }
            for text in tasks
        ],
        "default_due_date": transcript.agency_zoom_due_date,
    })


# Agency Zoom users change rarely, and the list is asked for on every call page
_task_assignee_cache: dict = {"at": 0.0, "employees": []}
_TASK_ASSIGNEE_CACHE_SECONDS = 600


def _task_assignee_choices() -> tuple[list, Optional[str]]:
    """Every Agency Zoom user a task can be assigned to, and why not if none."""
    if _task_assignee_cache["employees"] and time.time() - _task_assignee_cache["at"] < _TASK_ASSIGNEE_CACHE_SECONDS:
        return _task_assignee_cache["employees"], None
    employees, error = list_agency_zoom_employees_with_error()
    if employees:
        _task_assignee_cache.update(at=time.time(), employees=employees)
    return employees, error


def _set_task_assignee(entry: dict, assignee_id: Optional[str]) -> None:
    """Record who a task goes to, by id and by name, or clear it for the call's agent."""
    assignee_id = _clean_string(assignee_id)
    if not assignee_id:
        entry.pop("assignee_id", None)
        entry.pop("assignee_name", None)
        return
    employees, _ = _task_assignee_choices()
    match = next((e for e in employees if str(e.get("id")) == assignee_id), None)
    if employees and match is None:
        raise HTTPException(status_code=400, detail="That Agency Zoom user could not be found.")
    entry["assignee_id"] = assignee_id
    entry["assignee_name"] = (match or {}).get("name")


@app.get("/api/transcripts/{id}/follow-up/assignees")
# The Agency Zoom users a task can be assigned to, and the call's own agent.
def get_follow_up_assignees(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    employees, error = _task_assignee_choices()
    default_id, default_name = _assigned_agency_zoom_agent(db, transcript)
    return JSONResponse(content={
        "employees": [{"id": e["id"], "name": e["name"]} for e in employees],
        "default_id": default_id,
        "default_name": default_name,
        "error": error,
    })


@app.post("/api/transcripts/{id}/follow-up/assignee")
# Remember who a task goes to, before it is sent to Agency Zoom.
def set_follow_up_assignee(
    id: str,
    request: Request,
    task: str = Form(...),
    assignee_id: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = _load_transcript_or_404(db, id)
    task_text = _clean_string(task)
    if not task_text:
        raise HTTPException(status_code=400, detail="There is no task to assign.")

    state = _task_state(transcript)
    entry = state.setdefault(_task_key(task_text), {"task": task_text})
    if entry.get("task_id"):
        raise HTTPException(status_code=409, detail="That task is already in Agency Zoom; reassign it there.")
    _set_task_assignee(entry, assignee_id)
    _save_task_state(transcript, state)
    db.commit()
    return JSONResponse(content={
        "status": "ok", "assignee_id": entry.get("assignee_id"), "assignee_name": entry.get("assignee_name"),
    })


_CLIENT_LINE = re.compile(r"^\s*Client:.*(?:\r?\n)+", re.IGNORECASE)


def _prose_name(full_name: str) -> str:
    """How a name reads mid-sentence: the given name for a person, all of it
    for a business, since "Ochoa called about the renewal" is wrong for a farm."""
    words = full_name.replace(",", " ").split()
    if not words:
        return full_name
    if any(word.lower().strip(".,") in client_note_email._BUSINESS_MARKERS for word in words):
        return full_name
    if "," in full_name:
        after = full_name.split(",", 1)[1].split()
        if after:
            return after[0]
    return words[0]


def _rename_client_in_note(note: str, old_names: list[str | None], new_name: str) -> str:
    """Put the linked customer's name where the analysis wrote somebody else's.

    Whisper hears a first name and the analysis writes the whole note around it,
    so a call on the Martinez file comes back saying "Sirio called". The name
    the agency knows the client by is the one that belongs on the record, so
    once the call is linked the note is rewritten to use it.

    Only the name the analysis identified as the client is touched, matched
    whole-word, so other people named in the call -- a second driver, a
    body shop, a spouse -- are left exactly as written.
    """
    replacement = _prose_name(new_name)
    for old in old_names:
        cleaned = _clean_string(old)
        if not cleaned or cleaned.lower() == new_name.lower():
            continue
        for variant in {cleaned, _prose_name(cleaned)}:
            if len(variant) < 3 or variant.lower() == replacement.lower():
                continue
            note = re.sub(rf"\b{re.escape(variant)}\b", replacement, note, flags=re.IGNORECASE)
    return note


def _stamp_client_on_note(note: str | None, linked_name: str | None,
                          spoken_names: list[str | None] | None = None) -> str | None:
    """Head the note with the customer whose file it belongs on, and use their name.

    The analysis names whoever spoke, which is not always the name the account
    is under. The agency files the call against the linked customer, so that is
    the name the note carries: the header states it, and the prose is rewritten
    to match rather than leaving a name nobody at the agency recognises.
    """
    body = _CLIENT_LINE.sub("", _clean_string(note) or "", count=1).strip()
    body = client_note_email.strip_boilerplate(body)
    if not body:
        return _clean_string(note)

    cleaned_name = _clean_string(linked_name)
    if not cleaned_name:
        return body

    body = _rename_client_in_note(body, spoken_names or [], cleaned_name)
    return f"Client: {cleaned_name}\n\n{body}"


@app.post("/api/transcripts/{id}/agencyzoom/link")
# Link a transcript to a specific Agency Zoom customer or lead.
def agency_zoom_link(
    id: str,
    request: Request,
    customer_id: str = Form(""),
    customer_type: str = Form("customer"),
    customer_name: str = Form(""),
    apply_to_number: str = Form(""),
    policy_number: str = Form(""),
    db: Session = Depends(get_db),
):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    # An empty customer_id clears the link
    linked_id = _clean_string(customer_id)
    linked_type = (_clean_string(customer_type) or "customer") if linked_id else None
    linked_name = _clean_string(customer_name) if linked_id else None

    transcript.agency_zoom_customer_id = linked_id
    transcript.agency_zoom_customer_type = linked_type
    transcript.agency_zoom_customer_name = linked_name
    # Linked from a policy: that policy's producer is the one emailed
    transcript.agency_zoom_policy_number = _clean_string(policy_number) if linked_id else None
    # The note follows the link immediately: the page shows the change, and the
    # email built from the note is right before anybody presses send.
    # The names the analysis used for the caller, which the linked customer's
    # name replaces. Captured before client_name is updated to the linked one.
    spoken_names = [transcript.client_name, transcript.from_name]
    transcript.crm_note = _stamp_client_on_note(transcript.crm_note, linked_name, spoken_names)
    if linked_name:
        transcript.client_name = linked_name

    # Optionally apply the same link to every other call from this number
    also_updated = 0
    # Never for a carrier's or lender's number: those calls are about many clients
    if (apply_to_number.strip().lower() in {"1", "true", "yes", "on"}
            and not transcript.on_behalf_of_client and _known_third_party(db, transcript) is None):
        digits = _last_ten_digits(transcript.client_number) or _last_ten_digits(transcript.caller_number)
        if digits:
            siblings = (
                db.query(models.TranscriptResponse)
                .filter(models.TranscriptResponse.id != transcript.id)
                .filter(
                    or_(
                        models.TranscriptResponse.client_number.like(f"%{digits[-7:]}%"),
                        models.TranscriptResponse.caller_number.like(f"%{digits[-7:]}%"),
                    )
                )
                .all()
            )
            for sibling in siblings:
                sibling_digits = _last_ten_digits(sibling.client_number) or _last_ten_digits(sibling.caller_number)
                if sibling_digits != digits or sibling.on_behalf_of_client:
                    continue
                sibling.agency_zoom_customer_id = linked_id
                sibling.agency_zoom_customer_type = linked_type
                sibling.agency_zoom_customer_name = linked_name
                sibling.crm_note = _stamp_client_on_note(
                    sibling.crm_note, linked_name, [sibling.client_name, sibling.from_name])
                if linked_name:
                    sibling.client_name = linked_name
                also_updated += 1

    db.commit()

    return JSONResponse(content={
        "status": "ok",
        "linked": bool(transcript.agency_zoom_customer_id),
        "customer_id": transcript.agency_zoom_customer_id,
        "customer_type": transcript.agency_zoom_customer_type,
        "customer_name": transcript.agency_zoom_customer_name,
        "policy_number": transcript.agency_zoom_policy_number,
        "crm_note": transcript.crm_note,
        "also_updated": also_updated,
    })


@app.post("/api/transcripts/{id}/due-date")
# Set the due date used when this call's follow-up tasks reach Agency Zoom.
def set_due_date(id: str, request: Request, due_date: str = Form(""), db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    transcript.agency_zoom_due_date = _clean_string(due_date)
    db.commit()
    return JSONResponse(content={"status": "ok", "due_date": transcript.agency_zoom_due_date})


@app.post("/admin/transcripts/{id}/reprocess")
# Delete a transcript and rewind the scheduler so the call is transcribed again.
def reprocess_transcript(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    call_time = transcript.start_time
    if call_time is None:
        return RedirectResponse(
            url=f"/user/transcripts/{id}?error=This+call+has+no+start+time,+so+it+cannot+be+reprocessed",
            status_code=303,
        )

    recording_id = _clean_string(transcript.recordingID)
    _clear_transcription_attempts(db, recording_id)  # a deliberate retry starts fresh
    # Reprocessing also deletes the call, but asks for it back -- so whatever a
    # previous delete recorded about this recording has to be lifted, or the
    # sync would honour it and the call would never return.
    _forget_deleted_recording(db, recording_id)
    delete_local_audio_file(getattr(transcript, "local_audio_path", None))
    db.delete(transcript)

    # Register the request first: while it exists the cursor cannot advance past
    # this call, so a newer call saving afterwards cannot strand it.
    if recording_id:
        db.merge(models.ReprocessRequest(
            recording_id=recording_id,
            start_time=_to_utc_naive(call_time),
            requested_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
    db.commit()

    _rewind_webhook_start_time(call_time)

    return RedirectResponse(url="/admin/transcripts?reprocessing=1", status_code=303)


@app.post("/admin/rescan")
# Rewind the scheduler so every call since a chosen time is fetched again.
def rescan_from_date(request: Request, rescan_from: str = Form(""), db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    parsed = _parse_iso_datetime(rescan_from)
    if parsed is None:
        return RedirectResponse(
            url="/admin/transcripts?error=Enter+a+valid+date+to+rescan+from", status_code=303)

    # +1s because the rewind helper subtracts a second
    _rewind_webhook_start_time(_ensure_utc_datetime(parsed) + timedelta(seconds=1))
    logger.info("Rescan requested from %s", _format_utc_timestamp(_ensure_utc_datetime(parsed)))
    return RedirectResponse(url="/admin/transcripts?rescanning=1", status_code=303)


@app.post("/admin/transcripts/{id}/delete")
# Delete a transcript record, and remember it so the sync leaves it deleted.
def delete_transcript(id: str, request: Request, db: Session = Depends(get_db)):
    # Deleting a client's call is not something an unauthenticated request
    # should be able to do; the bulk route has always checked, this one did not.
    if not get_logged_in_admin(request, db):
        return RedirectResponse(url="/", status_code=303)

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()

    if transcript:
        _remember_deleted_recording(db, transcript)
        delete_local_audio_file(getattr(transcript, "local_audio_path", None))
        db.delete(transcript)
        db.commit()

    return RedirectResponse(url="/admin/transcripts", status_code=303)



def _assigned_agency_zoom_agent(db: Session, transcript) -> tuple[Optional[str], Optional[str]]:
    """Return the Agency Zoom employee id and name for the assigned agent."""
    assignee = _clean_string(getattr(transcript, "assigned_to", None)) or _clean_string(
        getattr(transcript, "extension_number", None))
    if not assignee:
        return None, None

    user = db.query(models.UserToken).filter(models.UserToken.user_id == assignee).first()
    if user is None:
        return None, None

    employee_id = _clean_string(user.agency_zoom_employee_id)
    employee_name = _clean_string(user.agency_zoom_employee_name)

    # First time through, match the app user to an Agency Zoom employee by email
    if not employee_id and _clean_string(user.email):
        try:
            employee = find_agency_zoom_employee_by_email(user.email)
        except Exception:
            logger.exception("Could not look up an Agency Zoom employee for %s", user.email)
            employee = None
        if employee:
            user.agency_zoom_employee_id = employee_id = employee["id"]
            user.agency_zoom_employee_name = employee_name = employee["name"]
            db.commit()
            logger.info("Mapped user %s to Agency Zoom employee %s", assignee, employee["id"])

    return employee_id, employee_name


def _assigned_review_email(db: Session, transcript) -> Optional[str]:
    """Direct email for the employee who will own this call's Agency Zoom task.

    The extension record can contain an old shared mailbox. Task ownership is
    decided by the mapped Agency Zoom employee, so review mail follows that
    same mapping instead of blindly using the extension record's email.
    """
    assignee = _clean_string(getattr(transcript, "assigned_to", None)) or _clean_string(
        getattr(transcript, "extension_number", None))
    if not assignee:
        return None

    user = db.query(models.UserToken).filter(models.UserToken.user_id == assignee).first()
    if user is None:
        return None

    employee_id, _ = _assigned_agency_zoom_agent(db, transcript)
    if employee_id:
        try:
            employee = next(
                (
                    item for item in list_agency_zoom_employees()
                    if _clean_string(item.get("id")) == _clean_string(employee_id)
                ),
                None,
            )
        except Exception:
            logger.exception(
                "Could not look up the review email for Agency Zoom employee %s", employee_id)
            employee = None

        agency_zoom_email = _clean_string((employee or {}).get("email"))
        if agency_zoom_email:
            if agency_zoom_email.lower() in ASSIGNMENT_EMAIL_BLOCKLIST:
                logger.warning(
                    "Review email skipped: Agency Zoom employee %s uses blocked shared mailbox %s",
                    employee_id, agency_zoom_email,
                )
                return None
            return agency_zoom_email

        # An explicit Agency Zoom assignee without a direct address should not
        # fall back to a shared extension mailbox and notify the wrong person.
        logger.warning(
            "Review email skipped: Agency Zoom employee %s has no direct email", employee_id)
        return None

    # Older users without an Agency Zoom mapping may still have a direct email
    # saved locally. Keep that working, but never use a shared mailbox.
    local_email = _clean_string(getattr(user, "email", None))
    if local_email and local_email.lower() not in ASSIGNMENT_EMAIL_BLOCKLIST:
        return local_email
    if local_email:
        logger.warning("Review email skipped: %s is a blocked shared mailbox", local_email)
    return None


@app.post("/api/transcripts")
# Store a new transcript and notify the assigned user.
def create_transcript(
    data: TranscriptCreate,
    db: Session = Depends(get_db),
):
    is_outbound = (data.direction or "").strip().lower() == "outbound"
    # On a shared line every call carries the same phone number, so the extension
    # that handled it is what actually identifies the agent.
    extension_number = _clean_string(data.extension_number)
    if OWNER_ID_FROM_EXTENSION and extension_number:
        resolved_owner_id = extension_number
    else:
        resolved_owner_id = _clean_string(data.caller_number) if is_outbound else _clean_string(data.owner_id) # default  owner id   assume the call is inbound
        if not resolved_owner_id:
            resolved_owner_id = _clean_string(data.owner_id) or _clean_string(data.to_phoneNumber) or UNKNOWN_VALUE

    
    # handle the client  number

    if is_outbound:
        resolved_client_number = _clean_string(data.to_phoneNumber) 
    else:
        resolved_client_number = _clean_string(data.caller_number) or _clean_string(data.client_number) 

    normalized_recording_id = _clean_string(data.recordingID)

    if normalized_recording_id:
        existing_transcript = (
            db.query(models.TranscriptResponse)
            .filter(models.TranscriptResponse.recordingID == normalized_recording_id)
            .first()
        )
        if existing_transcript:
            _release_transcription_claim(db, normalized_recording_id)
            return JSONResponse(
                content={
                    "message": "Transcript with this recordingID already exists",
                    "id": str(existing_transcript.id),
                    "recordingID": existing_transcript.recordingID,
                    "duplicate": True,
                },
                status_code=200,
            )

        # Somebody deleted this call. Answered as success rather than as an
        # error because nothing went wrong and there is nothing to retry: the
        # call was handled, by being thrown away.
        if _is_deleted_recording(db, normalized_recording_id):
            _release_transcription_claim(db, normalized_recording_id)
            logger.info("Ignoring %s: the call was deleted", normalized_recording_id)
            return JSONResponse(
                content={
                    "message": "This call was deleted and will not be imported again",
                    "recordingID": normalized_recording_id,
                    "deleted": True,
                },
                status_code=200,
            )

    new_transcript = models.TranscriptResponse(
        file_link=data.file_link,
        owner_id=resolved_owner_id,
        transcription=_blank_if_placeholder(data.transcription),
        transcription_original=_blank_if_placeholder(data.transcription_original),
        client_name=_blank_if_placeholder(data.client_name),
        client_number=resolved_client_number,
        policy_type=_blank_if_placeholder(data.policy_type),
        reason_for_call=_blank_if_placeholder(data.reason_for_call),
        key_points=_blank_if_placeholder(data.key_points),
        customer_sentiment=_blank_if_placeholder(data.customer_sentiment),
        follow_up_needed=data.follow_up_needed,
        follow_up_task=_blank_if_placeholder(data.follow_up_task),
        crm_note=client_note_email.strip_boilerplate(_blank_if_placeholder(data.crm_note)) or None,
        recordingID=normalized_recording_id,
        caller_number=data.caller_number,
        from_name=_blank_if_placeholder(data.from_name),
        extension_number=extension_number,
        extension_name=data.extension_name,
        queue_name=_blank_if_placeholder(data.queue_name),
        original_language=data.original_language,
        usage_type=_blank_if_placeholder(data.usage_type),
        usage_sec=data.usage_sec,
        start_time=_parse_iso_datetime(data.start_time),
        call_type=_blank_if_placeholder(data.call_type),
        direction=data.direction,
        to_phoneNumber=data.to_phoneNumber,
        to_name=_blank_if_placeholder(data.to_name),
        insured_intent=_blank_if_placeholder(data.insured_intent),
        material_risk_facts=_blank_if_placeholder(data.material_risk_facts),
        coverage_discussed=_blank_if_placeholder(data.coverage_discussed),
        monetary_values=_blank_if_placeholder(data.monetary_values),
        options_presented=_blank_if_placeholder(data.options_presented),
        client_selection=_blank_if_placeholder(data.client_selection),
        agent_recommendation=_blank_if_placeholder(data.agent_recommendation),
        eo_red_flags=_blank_if_placeholder(data.eo_red_flags),
        agent_statements_liability=_blank_if_placeholder(data.agent_statements_liability),
        missing_information=_blank_if_placeholder(data.missing_information),
        confidence_score=data.confidence_score,
    )

    # If this caller was matched to an Agency Zoom record on an earlier call,
    # carry that link forward instead of re-searching.
    try:
        _apply_known_third_party(db, new_transcript)
        _reuse_known_agency_zoom_link(db, new_transcript)
    except Exception:
        logger.exception("Could not reuse a previous Agency Zoom link for %s", new_transcript.recordingID)

    # Auto-assign to the user registered for this extension (or owner id), so
    # calls land on the right agent's plate without manual triage.
    if AUTO_ASSIGN_FROM_OWNER and not new_transcript.assigned_to:
        for candidate in (extension_number, resolved_owner_id):
            if not candidate:
                continue
            registered_user = (
                db.query(models.UserToken)
                .filter(models.UserToken.user_id == candidate)
                .first()
            )
            if registered_user:
                new_transcript.assigned_to = registered_user.user_id
                break

    db.add(new_transcript)
    db.commit()
    db.refresh(new_transcript)
    _release_transcription_claim(db, normalized_recording_id)

    # Released before moving the cursor, so this call stops holding it back
    was_reprocess = _clear_reprocess_request(normalized_recording_id)
    _set_latest_webhook_start_time(new_transcript.start_time, data.start_time)
    if was_reprocess:
        _advance_cursor_to_newest_transcript()

    # Follow-up tasks are written by the analysis and shown on the call, but
    # nothing reaches Agency Zoom until an agent adds one. A task the CRM is
    # holding is work the agency has taken on, and that should be somebody's
    # decision rather than a side effect of a call being transcribed.

    # Tell the assigned agent their call is ready to review
    if ASSIGNMENT_EMAILS_ENABLED:
        recipient_email = _assigned_review_email(db, new_transcript)
        if recipient_email:
            try:
                _send_assignment_email(new_transcript, recipient_email)
            except Exception:
                logger.exception("Failed to send assignment email for transcript %s", new_transcript.id)

    data.owner_id = resolved_owner_id
    data.client_number = resolved_client_number
    structured_response = _extract_structured_fields(data)
    user_token = db.query(models.UserToken).filter(models.UserToken.user_id == new_transcript.owner_id).first()
    if user_token and _clean_string(user_token.token):
        send_push_notification(str(new_transcript.id), user_token.token, structured_response)

    return JSONResponse(content=structured_response, status_code=200)



def _record_transcription_attempt(db: Session, recording_id: Optional[str], result: dict) -> int:
    """Count a poor transcription result, returning the attempt number."""
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return 1
    row = db.query(models.TranscriptionAttempt).filter_by(recording_id=cleaned).first()
    if row is None:
        row = models.TranscriptionAttempt(recording_id=cleaned, attempts=0)
        db.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.last_error = (
        f"{result['audio_bytes']} bytes, {result['audio_seconds']}s, {result['word_count']} words"
    )
    db.commit()
    return row.attempts


def _clear_transcription_attempts(db: Session, recording_id: Optional[str]) -> None:
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return
    row = db.query(models.TranscriptionAttempt).filter_by(recording_id=cleaned).first()
    if row is not None:
        db.delete(row)
        db.commit()


def _existing_transcription(db: Session, recording_id: Optional[str]) -> Optional[dict]:
    """The transcript already stored for a recording, if there is a usable one."""
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return None

    transcript = (
        db.query(models.TranscriptResponse)
        .filter(models.TranscriptResponse.recordingID == cleaned)
        .first()
    )
    text = _clean_string(getattr(transcript, "transcription", None)) if transcript else None
    if not text:
        return None

    return {
        "audio_seconds": transcript.usage_sec or 0,
        "text": text,
        "text_original": _clean_string(transcript.transcription_original) or "",
        "original_language": _clean_string(transcript.original_language) or "unknown",
        "audio_bytes": 0,
        "chunks": 0,
        "short_download": False,
        "word_count": len(text.split()),
        "reused": True,
    }


def _release_transcription_claim(db: Session, recording_id: Optional[str]) -> None:
    """Release the lease after a save or a failed transcription attempt."""
    cleaned = _clean_string(recording_id)
    if not cleaned:
        return
    deleted = (
        db.query(models.TranscriptionClaim)
        .filter(models.TranscriptionClaim.recording_id == cleaned)
        .delete(synchronize_session=False)
    )
    if deleted:
        db.commit()


def _acquire_transcription_claim(db: Session, recording_id: Optional[str]) -> Optional[str]:
    """Atomically claim a recording, returning a token only to the winner."""
    cleaned = _clean_string(recording_id)
    if not cleaned:
        # RingCentral recordings always have IDs. Keep the endpoint usable for
        # manual URL-only troubleshooting without creating a fake global lock.
        return str(uuid.uuid4())

    cutoff = datetime.utcnow() - timedelta(minutes=max(1, TRANSCRIPTION_CLAIM_TTL_MINUTES))
    (
        db.query(models.TranscriptionClaim)
        .filter(
            models.TranscriptionClaim.recording_id == cleaned,
            models.TranscriptionClaim.claimed_at < cutoff,
        )
        .delete(synchronize_session=False)
    )
    db.commit()

    token = str(uuid.uuid4())
    db.add(models.TranscriptionClaim(
        recording_id=cleaned,
        claim_token=token,
        claimed_at=datetime.utcnow(),
    ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return token


@app.post("/api/transcribe-recording")
# Download a recording and transcribe it here, rather than in the workflow.
def transcribe_recording_endpoint(payload: dict, db: Session = Depends(get_db)):
    recording_id = _clean_string(payload.get("recording_id"))
    audio_url = _clean_string(payload.get("file_link")) or build_ringcentral_recording_url(recording_id)
    if not audio_url:
        raise HTTPException(status_code=400, detail="file_link or recording_id is required")

    # Deleted on purpose. Refused rather than transcribed, because the sync
    # offers this call again on every run while the lookback window reaches it,
    # and reading a discarded call costs the same as reading a real one.
    # Checked before anything else: whether a call was thrown away has nothing
    # to do with whether the server can reach OpenAI.
    if _is_deleted_recording(db, recording_id):
        logger.info("Not transcribing %s: the call was deleted", recording_id)
        raise HTTPException(status_code=409, detail="This call was deleted and will not be transcribed")

    if not transcription.is_configured():
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured on the server")

    # Already transcribed once. A repeated sync must not pay to read the same
    # call again; the stored text is what would be produced anyway.
    existing = _existing_transcription(db, recording_id)
    if existing is not None:
        _release_transcription_claim(db, recording_id)
        logger.info("Reusing the stored transcript for %s instead of transcribing again", recording_id)
        return JSONResponse(content=existing)

    claim_token = _acquire_transcription_claim(db, recording_id)
    if claim_token is None:
        logger.info("Recording %s is already being processed by another execution", recording_id)
        raise HTTPException(status_code=409, detail="Recording is already being processed")

    try:
        audio, audio_seconds = transcription.load_recording(audio_url)
    except Exception as exc:
        _release_transcription_claim(db, recording_id)
        logger.exception("Could not download %s", audio_url)
        raise HTTPException(status_code=502, detail=f"Could not download the recording: {exc}") from exc

    # A download too small to hold a conversation is refused before any of it is
    # sent to Whisper, so the retries while a recording is still being written
    # cost nothing.
    if len(audio) < transcription.MIN_EXPECTED_AUDIO_BYTES:
        attempts = _record_transcription_attempt(db, recording_id, {
            "audio_bytes": len(audio), "audio_seconds": round(audio_seconds, 1), "word_count": 0})
        if attempts < MAX_TRANSCRIBE_ATTEMPTS:
            _release_transcription_claim(db, recording_id)
            logger.warning(
                "Recording %s is only %s bytes (%.0fs); attempt %s of %s, not transcribing yet",
                recording_id or audio_url, len(audio), audio_seconds, attempts, MAX_TRANSCRIBE_ATTEMPTS,
            )
            raise HTTPException(
                status_code=422,
                detail=f"Recording is not fully available yet ({len(audio)} bytes, {audio_seconds:.0f}s)",
            )

    try:
        result = transcription.transcribe_audio(audio, audio_seconds, audio_url)
    except transcription.OpenAIQuotaError as exc:
        _release_transcription_claim(db, recording_id)
        logger.error("OpenAI quota unavailable while transcribing %s: %s", recording_id, exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except requests.HTTPError as exc:
        _release_transcription_claim(db, recording_id)
        detail = getattr(exc.response, "text", str(exc))[:400]
        logger.error("Transcription failed for %s: %s", audio_url, detail)
        raise HTTPException(status_code=502, detail=f"Transcription failed: {detail}") from exc
    except Exception as exc:
        _release_transcription_claim(db, recording_id)
        logger.exception("Transcription failed for %s", audio_url)
        raise HTTPException(status_code=502, detail=f"Transcription failed: {exc}") from exc

    # A download far shorter than a real call means the recording was not fully
    # served; report it so the workflow can leave the call for a later run
    # instead of saving the announcement as if it were the conversation.
    if result["short_download"] or result["word_count"] < 15:
        attempts = _record_transcription_attempt(db, recording_id, result)
        if attempts < MAX_TRANSCRIBE_ATTEMPTS:
            _release_transcription_claim(db, recording_id)
            logger.warning(
                "Recording %s produced only %s bytes (%ss) / %s words; attempt %s of %s, will retry",
                recording_id or audio_url, result["audio_bytes"], result["audio_seconds"],
                result["word_count"], attempts, MAX_TRANSCRIBE_ATTEMPTS,
            )
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Recording is not fully available yet "
                    f"({result['audio_bytes']} bytes, {result['audio_seconds']}s, "
                    f"{result['word_count']} words transcribed)"
                ),
            )

        # Out of attempts: accept what there is so the call is visible and the
        # sync can move on. The agent can listen and reprocess if it matters.
        logger.warning(
            "Recording %s still yields only %s words after %s attempts; accepting it so the "
            "sync can continue", recording_id or audio_url, result["word_count"], attempts,
        )
        result["low_quality"] = True
        # The counter deliberately stays: clearing it here would send the next
        # sync back to attempt one and restart the loop.
        result["text"] = (
            (result["text"] or "").strip()
            + f"\n\n[Automatic transcription captured only {result['word_count']} words from "
              f"{result['audio_seconds']}s of audio. Listen to the recording and use Reprocess "
              f"if the conversation is missing.]"
        ).strip()

        return JSONResponse(content=result)

    # A good transcript clears the history, so a recording that recovers later
    # is treated as healthy again.
    _clear_transcription_attempts(db, recording_id)
    return JSONResponse(content=result)


@app.get("/api/transcripts/check-recording/{recording_id}")
# Check whether a transcript already exists for the given recording ID.
def check_recording_id_exists(
    recording_id: str,
    db: Session = Depends(get_db),
):
    normalized_recording_id = _clean_string(recording_id)
    if not normalized_recording_id:
        raise HTTPException(status_code=400, detail="recording_id is required")

    transcript = (
        db.query(models.TranscriptResponse)
        .filter(models.TranscriptResponse.recordingID == normalized_recording_id)
        .first()
    )

    # A deleted call answers as handled. This is the question the sync asks
    # before it does anything, so answering it here is what stops the call
    # being downloaded and transcribed all over again -- which it was, on every
    # run for as long as the lookback window reached it, at Whisper's expense.
    deleted = transcript is None and _is_deleted_recording(db, normalized_recording_id)

    return JSONResponse(
        content={
            "recordingID": normalized_recording_id,
            "exists": transcript is not None or deleted,
            "id": str(transcript.id) if transcript else None,
            "deleted": deleted,
        },
        status_code=200,
    )


@app.get("/user/transcripts/{id}")
# Render the transcript detail page for a single record.
def transcript_detail(id: str, request: Request, db: Session = Depends(get_db)):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    error_message = request.query_params.get("error")
    _clean_stored_note(db, transcript)
    if transcript is not None and _apply_known_third_party(db, transcript):
        db.commit()
    return render_template(
        request,
        "transcript_detail.html",
        {"transcript": transcript, "error_message": error_message, "agents": _agent_choices(db),
         "on_behalf_hint": transcript is not None and transcript.on_behalf_of_client is None
                           and _looks_on_behalf(transcript)},
    )


@app.post("/api/transcripts/{id}/call-party")
# Say whether the call was with the client, or with a carrier or mortgagee on their behalf.
def set_call_party(id: str, request: Request, on_behalf: str = Form(""), other_party: str = Form(""),
                   remember_number: str = Form(""), db: Session = Depends(get_db)):
    admin = get_logged_in_admin(request, db)
    if not admin:
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    behalf = on_behalf.strip().lower() in {"1", "true", "yes", "on"}
    party = _clean_string(other_party)
    if behalf and not party:
        raise HTTPException(status_code=400, detail="Say who the call was with, such as the carrier or mortgagee.")

    transcript.on_behalf_of_client = behalf
    transcript.other_party = party if behalf else None

    # Remembering the number marks later calls with it the same way; saying a
    # call was with the client forgets it, since the number is evidently theirs
    digits = _call_digits(transcript)
    known = _known_third_party(db, transcript)
    remembered = None
    if behalf and digits and remember_number.strip().lower() in {"1", "true", "yes", "on"}:
        if known is None:
            known = models.ThirdPartyNumber(digits=digits, name=party)
            db.add(known)
        known.name = party
        known.set_by = getattr(admin, "username", None)
        known.set_at = datetime.utcnow()
        remembered = party
    elif not behalf and known is not None:
        db.delete(known)
    db.commit()
    return JSONResponse(content={
        "on_behalf": bool(transcript.on_behalf_of_client),
        "other_party": transcript.other_party,
        "remembered": remembered,
    })


@app.get("/api/transcripts/{id}/agencyzoom/status")
# Report whether this transcript resolves to an Agency Zoom customer or lead.
def agency_zoom_status(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    try:
        match = resolve_transcript_agency_zoom_match(transcript)
    except Exception:
        logger.exception("Agency Zoom match lookup failed for transcript %s", id)
        return JSONResponse(content={"match": None, "error": "Agency Zoom lookup failed"}, status_code=200)

    return JSONResponse(content={"match": match})


def _audio_file_response(path: str, content_type: str,
                         download_name: str | None = None) -> FileResponse:
    """Serve a recording so a player can jump around inside it.

    FileResponse answers a Range request with 206 and a Content-Range, which is
    what lets someone drag to the part of the call they care about instead of
    listening from the top. Inline for the player; an attachment when someone
    asked to download it, because a phone has no "save audio as" -- served as
    an attachment, iOS offers to keep it in Files and Android puts it in
    Downloads.
    """
    return FileResponse(
        path,
        media_type=content_type,
        filename=download_name or os.path.basename(path),
        content_disposition_type="attachment" if download_name else "inline",
    )


def _audio_download_name(transcript, path: str) -> str:
    """A file name that says whose call it was and when, e.g. call-Maria-Lopez-2026-10-08-1042.mp3."""
    client = (_clean_string(transcript.agency_zoom_customer_name)
              or _clean_string(transcript.client_name)
              or _clean_string(transcript.from_name) or "")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", client).strip("-")
    stamp = ""
    if transcript.start_time:
        moment = transcript.start_time
        moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
        try:
            moment = moment.astimezone(ZoneInfo(BUSINESS_TZ))
        except Exception:
            pass
        stamp = moment.strftime("%Y-%m-%d-%H%M")
    extension = os.path.splitext(path)[1] or ".mp3"
    return "-".join(part for part in ("call", slug, stamp) if part) + extension


@app.get("/api/transcripts/{id}/audio")
# Stream the transcript audio file, adding RingCentral auth when configured.
def stream_transcript_audio(id: str, request: Request, db: Session = Depends(get_db),
                            download: bool = False):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    cached_audio_path = get_existing_local_audio_path(getattr(transcript, "local_audio_path", None))
    if cached_audio_path:
        return _audio_file_response(
            cached_audio_path, guess_audio_content_type(cached_audio_path),
            _audio_download_name(transcript, cached_audio_path) if download else None)

    audio_url = resolve_transcript_audio_url(transcript)
    if not audio_url:
        raise HTTPException(
            status_code=404,
            detail="Audio file is not available for this transcript. Add file_link or configure RingCentral account playback from recordingID.",
        )

    try:
        relative_audio_path, content_type = cache_audio_file(transcript, audio_url)
        transcript.local_audio_path = relative_audio_path
        db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else 502
        if is_ringcentral_url(audio_url):
            detail = "Unable to fetch RingCentral audio. Check RingCentral account, token refresh settings, and recording access."
        else:
            detail = f"Unable to fetch audio file from upstream source (status {status_code})."
        raise HTTPException(status_code=502, detail=detail) from exc
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="Unable to connect to the upstream audio source.") from exc

    cached_audio_path = resolve_local_audio_absolute_path(relative_audio_path)
    if not cached_audio_path or not os.path.exists(cached_audio_path):
        raise HTTPException(status_code=500, detail="Audio was downloaded but the local cache file could not be found.")

    # The file is on disk now, so it is served the same way a cached one is.
    # A range used to be answered by fetching from RingCentral a second time and
    # returning 200 with no Content-Range, which is not an answer a browser can
    # seek against: dragging the scrub bar did nothing, because the response
    # never said which part of the recording it was. FileResponse answers 206
    # with the range it actually sent.
    return _audio_file_response(
        cached_audio_path, content_type,
        _audio_download_name(transcript, cached_audio_path) if download else None)


def _producer_for_transcript(db: Session, transcript) -> Optional[dict]:
    """The linked client's producer: the one chosen here, else Agency Zoom's, else None."""
    record_id = _clean_string(transcript.agency_zoom_customer_id)
    if not record_id:
        return None
    chosen = db.query(models.ClientProducer).filter(
        models.ClientProducer.agency_zoom_customer_id == record_id).first()
    if chosen is not None:
        employees, _ = _task_assignee_choices()
        employee = next((e for e in employees if str(e.get("id")) == str(chosen.employee_id)), None)
        return {
            "name": (employee or {}).get("name") or chosen.employee_name,
            "email": (employee or {}).get("email"),
            "employee_id": chosen.employee_id,
            "policy": None,
            "source": "chosen",
        }
    return find_agency_zoom_producer(
        record_id, record_type=transcript.agency_zoom_customer_type,
        policy_type=_clean_string(transcript.policy_type),
        policy_number=_clean_string(getattr(transcript, "agency_zoom_policy_number", None)))


def _producer_approval_error(db: Session, transcript) -> Optional[str]:
    """Why the call cannot be approved yet for want of a producer, or None.

    Every approved call's note goes to the client's producer, so the producer
    has to be known -- and reachable -- before the call is approved.
    """
    try:
        producer = _producer_for_transcript(db, transcript)
    except Exception as exc:
        logger.exception("Could not look up the producer of transcript %s", transcript.id)
        return f"Could not look up the producer in Agency Zoom ({exc}). Choose the producer on this page, then approve."
    if not producer or not (producer.get("name") or producer.get("employee_id")):
        return "Assign the producer for this client (under Match the client) before approving this call."
    if not producer.get("email"):
        return (f"{producer.get('name') or 'The producer'} has no email address in Agency Zoom, "
                "so the note cannot be sent. Choose another producer, or add the address in Agency Zoom.")
    return None


def _email_producer(db: Session, transcript) -> tuple[bool, str]:
    """Send the producer the note summary; say who it went to, or why it did not go."""
    if not _clean_string(transcript.crm_note):
        return False, "There is no CRM note on this call to send."
    producer = _producer_for_transcript(db, transcript)
    if not producer:
        return False, "No producer is set for this client. Choose one on the call page."
    if not producer.get("email"):
        return False, f"No email address in Agency Zoom for {producer.get('name') or 'the producer'}."

    _, handled_by = _assigned_agency_zoom_agent(db, transcript)
    link = f"{FRONTEND_BASE_URL}/user/transcripts/{transcript.id}" if FRONTEND_BASE_URL else None
    subject, body = producer_note_email.compose(
        transcript, producer,
        client_name=_clean_string(transcript.agency_zoom_customer_name) or _clean_string(transcript.client_name),
        handled_by=handled_by or _clean_string(transcript.extension_name),
        link=link)
    sent, message = alerts.send_email_result(subject=subject, body_text=body, to_addresses=[producer["email"]])
    if not sent:
        return False, message
    transcript.producer_note_emailed_at = datetime.utcnow()
    transcript.producer_note_emailed_to = f"{producer.get('name') or ''} <{producer['email']}>".strip()
    db.commit()
    return True, f"Emailed the note to {producer.get('name') or producer['email']}."


def _email_producer_in_background(transcript_id) -> None:
    db = SessionLocal()
    try:
        transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == transcript_id).first()
        if transcript is None or transcript.producer_note_emailed_at is not None:
            return
        sent, message = _email_producer(db, transcript)
        logger.info("Producer note email for %s: %s", transcript_id, message)
    except Exception:
        logger.exception("Could not email the producer for transcript %s", transcript_id)
    finally:
        db.close()


@app.get("/api/transcripts/{id}/producer")
# Who the client's producer is, and whether they have been emailed the note.
def get_transcript_producer(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    producer, error = None, None
    try:
        producer = _producer_for_transcript(db, transcript)
    except Exception:
        logger.exception("Producer lookup failed for transcript %s", id)
        error = "Agency Zoom could not be reached."
    return JSONResponse(content={
        "producer": {key: producer.get(key) for key in ("name", "email", "policy", "source", "employee_id")} if producer else None,
        "linked": bool(_clean_string(transcript.agency_zoom_customer_id)),
        "emailed_at": transcript.producer_note_emailed_at.isoformat() if transcript.producer_note_emailed_at else None,
        "emailed_to": transcript.producer_note_emailed_to,
        "required": PRODUCER_NOTE_EMAILS_ENABLED and transcript.producer_note_emailed_at is None,
        "error": error,
    })


@app.post("/api/transcripts/{id}/producer")
# Choose the producer for this call's client; an empty choice goes back to Agency Zoom's.
def set_transcript_producer(id: str, request: Request, employee_id: str = Form(""),
                            db: Session = Depends(get_db)):
    admin = get_logged_in_admin(request, db)
    if not admin:
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    record_id = _clean_string(transcript.agency_zoom_customer_id)
    if not record_id:
        raise HTTPException(status_code=400, detail="Link the client to Agency Zoom before choosing a producer.")

    existing = db.query(models.ClientProducer).filter(
        models.ClientProducer.agency_zoom_customer_id == record_id).first()
    chosen_id = _clean_string(employee_id)
    if not chosen_id:
        if existing is not None:
            db.delete(existing)
            db.commit()
        return get_transcript_producer(id, request, db)

    employees, _ = _task_assignee_choices()
    employee = next((e for e in employees if str(e.get("id")) == chosen_id), None)
    if employees and employee is None:
        raise HTTPException(status_code=400, detail="That Agency Zoom user could not be found.")
    if existing is None:
        existing = models.ClientProducer(agency_zoom_customer_id=record_id, employee_id=chosen_id)
        db.add(existing)
    existing.employee_id = chosen_id
    existing.employee_name = (employee or {}).get("name")
    existing.set_by = getattr(admin, "username", None)
    existing.set_at = datetime.utcnow()
    db.commit()
    return get_transcript_producer(id, request, db)


@app.post("/api/transcripts/{id}/producer/email")
# Email the producer the note now: for calls approved before this existed, or a retry.
def email_transcript_producer(id: str, request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_admin(request, db):
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)
    try:
        sent, message = _email_producer(db, transcript)
    except Exception:
        logger.exception("Producer email failed for transcript %s", id)
        sent, message = False, "Agency Zoom could not be reached."
    if not sent:
        raise HTTPException(status_code=400, detail=message.removeprefix("__blocked__"))
    return JSONResponse(content={
        "status": "sent", "message": message,
        "emailed_at": transcript.producer_note_emailed_at.isoformat(),
        "emailed_to": transcript.producer_note_emailed_to,
    })


@app.post("/user/transcripts/{id}/update")
# Update transcript status and trigger Agency Zoom actions on approval.
def update_status(
    id: str,
    request: Request,
    status: str = Form(...),
    crm_reviewed: bool = Form(False),
    reviewed_crm_note: str = Form(""),
    send_email: bool = Form(False),
    # Typed by the agent when the CRM holds no email for this client. The email
    # is sent by approving, so the address has to travel with the approval --
    # otherwise a client with no address on file gets approved past silently and
    # someone has to remember to come back and send it.
    client_email: str = Form(""),
    db: Session = Depends(get_db),
):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()

    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    previous_status = transcript.status.value if hasattr(transcript.status, "value") else str(transcript.status)
    if status == models.TranscriptStatus.approved.value and previous_status != models.TranscriptStatus.approved.value:
        crm_note = _clean_string(reviewed_crm_note)
        error = None
        if not _clean_string(transcript.agency_zoom_customer_id):
            error = "Link the client to AgencyZoom before approving this call."
        elif not crm_reviewed or not crm_note:
            error = "Read and confirm the CRM note before approving this call."
        elif PRODUCER_NOTE_EMAILS_ENABLED and transcript.producer_note_emailed_at is None:
            error = _producer_approval_error(db, transcript)
        if error:
            return render_template(request, "transcript_detail.html",
                {"transcript": transcript, "error_message": error}, status_code=400)
        transcript.crm_note = crm_note

        employee_id, agent_name = _assigned_agency_zoom_agent(db, transcript)

        # The write-up is a note and the follow-ups are tasks. These used to be
        # alternatives, so a call with any follow-up never had its note posted
        # at all and the write-up was only ever visible inside the tasks.
        #
        # Each step is committed as it succeeds, so retrying after a refusal
        # does only what is still missing instead of duplicating what worked.
        try:
            if crm_note and transcript.agency_zoom_note_posted_at is None:
                create_agency_zoom_customer_note_for_transcript(
                    transcript, agent_name=agent_name, employee_id=employee_id)
                transcript.agency_zoom_note_posted_at = datetime.utcnow()
                db.commit()

            # Follow-ups are not created here. They are suggestions until an
            # agent adds one, each with the date that task is actually due --
            # approving a call is not the same as committing the agency to every
            # follow-up the analysis thought of.
        except Exception as exc:
            logger.exception("Agency Zoom rejected the approval of transcript %s", id)
            posted = "The call note was saved to Agency Zoom. " if transcript.agency_zoom_note_posted_at else ""
            return render_template(
                request,
                "transcript_detail.html",
                {
                    "transcript": transcript,
                    "error_message": f"{posted}Agency Zoom could not be updated: {exc}",
                },
                status_code=502,
            )

    transcript.status = status
    db.commit()

    # The producer hears about their client's call whether or not the client is
    # emailed. In the background, because it waits on Agency Zoom and a summary,
    # and the agent approving the call should not.
    if (PRODUCER_NOTE_EMAILS_ENABLED and status == models.TranscriptStatus.approved.value
            and previous_status != status and transcript.producer_note_emailed_at is None):
        threading.Thread(target=_email_producer_in_background, args=(transcript.id,),
                         name="producer-note-email", daemon=True).start()

    # Email is optional and sends only when explicitly selected on approval.
    if send_email and status == models.TranscriptStatus.approved.value and previous_status != status:
        admin = get_logged_in_admin(request, db)
        typed_email = _clean_string(client_email)
        if typed_email and not client_note_email.normalize_email(typed_email):
            # Said rather than swallowed: falling back to the address on file
            # would send a typo's worth of doubt to whoever is on that record
            sent, message = False, f"{typed_email} is not an email address, so nothing was emailed."
        else:
            try:
                sent, message = _send_note_email(
                    db, transcript, admin.username if admin else "approval", to_email=typed_email)
            except Exception:
                logger.exception("The note email failed on approval of transcript %s", transcript.id)
                sent, message = False, "The email could not be sent."

        if not sent:
            # The approval stands -- it has already posted to Agency Zoom, and
            # undoing that because an address is missing would be worse than
            # saying plainly that the email did not go.
            reason = message.removeprefix("__blocked__")
            logger.info("Approved transcript %s without emailing the client: %s", transcript.id, reason)
            return RedirectResponse(
                url=f"/user/transcripts/{id}?email_failed={quote(reason)}", status_code=303)
        return RedirectResponse(url=f"/user/transcripts/{id}?emailed=1", status_code=303)

    return RedirectResponse(url=f"/user/transcripts/{id}", status_code=303)


@app.post("/api/transcripts/{id}/crm-reviewed")
# Remember that somebody read the CRM note, so they are not asked again.
def set_crm_reviewed(id: str, payload: dict, request: Request, db: Session = Depends(get_db)):
    admin = get_logged_in_admin(request, db)
    if not admin:
        raise HTTPException(status_code=401, detail="Not authenticated")
    transcript = _load_transcript_or_404(db, id)

    reviewed = bool(payload.get("reviewed"))
    transcript.crm_reviewed_at = datetime.utcnow() if reviewed else None
    transcript.crm_reviewed_by = admin.username if reviewed else None
    db.commit()

    return JSONResponse(content={
        "reviewed": reviewed,
        "reviewed_by": transcript.crm_reviewed_by,
        "reviewed_at": transcript.crm_reviewed_at.isoformat() if transcript.crm_reviewed_at else None,
    })


@app.put("/api/transcripts/{id}/transcription")
# Update editable transcript analysis fields.
def update_transcription(
    id: str,
    data: UpdateTranscriptRequest,
    db: Session = Depends(get_db),
):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    if data.transcription is not None:
        transcript.transcription = data.transcription
    if data.reason_for_call is not None:
        transcript.reason_for_call = data.reason_for_call
    if data.key_points is not None:
        transcript.key_points = data.key_points
    if data.follow_up_task is not None:
        transcript.follow_up_task = data.follow_up_task
    if data.crm_note is not None:
        # Only a real change withdraws the confirmation. Saving the same words
        # again -- which "Save Note Changes" does whether or not anything was
        # typed -- is not a reason to make somebody read it a second time.
        if (data.crm_note or "") != (transcript.crm_note or ""):
            transcript.crm_reviewed_at = None
            transcript.crm_reviewed_by = None
        transcript.crm_note = data.crm_note

    db.commit()
    db.refresh(transcript)

    return {
        "message": "Transcription updated successfully",
        "id": str(transcript.id),
        "transcription": transcript.transcription,
        "reason_for_call": transcript.reason_for_call,
        "key_points": transcript.key_points,
        "follow_up_task": transcript.follow_up_task,
        "crm_note": transcript.crm_note,
    }


def _follow_up_task_position(tasks: list[str], data) -> int:
    """Which task an edit or delete refers to.

    The position sent by the page is trusted first. Matching on text alone used
    to fail whenever the stored wording differed from the wording on screen by
    any punctuation, which is why automatically written tasks could not be
    edited or deleted at all.
    """
    if data.index is not None and 0 <= data.index < len(tasks):
        return data.index

    wanted = (_clean_string(data.task) or "").strip()
    if wanted:
        for position, existing in enumerate(tasks):
            if existing.strip() == wanted:
                return position
        # Fall back to comparing the words alone, so a stray bullet or dash on
        # one side does not hide an otherwise identical task.
        simplified = _simplify_task_text(wanted)
        for position, existing in enumerate(tasks):
            if _simplify_task_text(existing) == simplified:
                return position

    raise HTTPException(status_code=404, detail="That follow-up task is no longer on this call")


def _simplify_task_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


@app.post("/api/transcripts/{id}/follow-up")
# Add, edit, or remove follow-up tasks for a transcript.
def update_follow_up_task(
    id: str,
    data: FollowUpTaskUpdate,
    db: Session = Depends(get_db),
):
    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    action = (data.action or "").strip().lower()
    if action not in {"add", "delete", "edit"}:
        raise HTTPException(status_code=400, detail="Invalid action")

    existing = normalize_follow_up_task(transcript.follow_up_task) or ""
    tasks = [t for t in existing.splitlines() if t.strip()]

    if action == "add":
        task = normalize_follow_up_task(data.task)
        if not task:
            raise HTTPException(status_code=400, detail="Task is required")
        tasks.append(task)
    elif action == "delete":
        position = _follow_up_task_position(tasks, data)
        removed_task = tasks.pop(position)
        state = _task_state(transcript)
        removed_key = _task_key(removed_task)
        # Deleting a task before its due date cancels the queued Agency Zoom
        # delivery. A task already created in Agency Zoom keeps its audit state.
        if not state.get(removed_key, {}).get("task_id"):
            state.pop(removed_key, None)
            _save_task_state(transcript, state)
    else:
        new_task = normalize_follow_up_task(data.new_task)
        if not new_task:
            raise HTTPException(status_code=400, detail="new_task is required")
        position = _follow_up_task_position(tasks, data)
        previous_task = tasks[position]
        tasks[position] = new_task
        state = _task_state(transcript)
        previous_key = _task_key(previous_task)
        previous_state = state.get(previous_key)
        # Editing a future scheduled task keeps its date and scheduled status,
        # but the dispatcher must use the new words and new key.
        if previous_state and not previous_state.get("task_id"):
            state.pop(previous_key, None)
            previous_state["task"] = new_task
            state[_task_key(new_task)] = previous_state
            _save_task_state(transcript, state)

    transcript.follow_up_task = "\n".join(tasks) if tasks else None
    db.commit()
    db.refresh(transcript)

    return {
        "message": "Follow up task updated successfully",
        "id": str(transcript.id),
        "follow_up_task": transcript.follow_up_task or "",
    }


# ---------------------------------------------------------------------------
def _require_admin(request: Request, db: Session) -> str:
    admin = get_logged_in_admin(request, db)
    if not admin:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return admin.username


def _load_transcript_or_404(db: Session, id: str):
    try:
        uuid.UUID(str(id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Transcript not found")

    transcript = db.query(models.TranscriptResponse).filter(models.TranscriptResponse.id == id).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return transcript


def _note_email_history(db: Session, transcript_id) -> list:
    return (
        db.query(models.ClientNoteEmail)
        .filter(models.ClientNoteEmail.transcript_id == transcript_id)
        .order_by(desc(models.ClientNoteEmail.created_at))
        .all()
    )


def _open_note_email_draft(db: Session, transcript_id):
    latest = (
        db.query(models.ClientNoteEmail)
        .filter(models.ClientNoteEmail.transcript_id == transcript_id)
        .order_by(desc(models.ClientNoteEmail.created_at))
        .first()
    )
    return latest if latest is not None and latest.status == "draft" else None


def _last_note_email_address(db: Session, transcript_id) -> Optional[str]:
    """The address this call's note was last emailed to, if any.

    An address the agent typed exists nowhere else -- not on the transcript, not
    in Agency Zoom, which is why it had to be typed at all. Once the row
    carrying it is marked sent it is no longer an open draft, so without this
    the box empties and a correction has to be addressed from memory.
    """
    for row in _note_email_history(db, transcript_id):
        address = client_note_email.normalize_email(row.to_email)
        if address:
            return address
    return None


def _note_email_json(record) -> dict:
    if record is None:
        return {}
    return {
        "id": str(record.id),
        "subject": record.subject,
        "body": record.body,
        "to_email": record.to_email,
        "from_email": record.from_email,
        "status": record.status,
        "error": record.error,
        "sent_by": record.sent_by,
        "sent_at": record.sent_at.isoformat() if record.sent_at else None,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }


def _linked_agency_zoom_record(transcript) -> Optional[dict]:
    """The Agency Zoom record this call is linked to, if it can be found.

    Searched by the linked record's own name first. Looking it up by the call's
    phone number found nothing whenever that number was not the client's -- an
    outbound call to a carrier's 1-800 line is filed against the customer it
    concerns, and searching Agency Zoom for the carrier's number returns her not
    at all.

    Best effort by design. A lookup that fails should leave the agent typing an
    address rather than stopping them sending. The directory is cached for
    minutes at a time, so asking for the record on each page load costs a scan
    of a list already in memory rather than a call to Agency Zoom.
    """
    customer_id = _clean_string(getattr(transcript, "agency_zoom_customer_id", None))
    if not customer_id:
        return None

    # The name identifies the record; the numbers are a fallback for a link made
    # before names were stored against it.
    queries = [
        _clean_string(getattr(transcript, "agency_zoom_customer_name", None)),
        _clean_string(getattr(transcript, "client_number", None)),
        _clean_string(getattr(transcript, "caller_number", None)),
    ]
    seen: set[str] = set()
    try:
        for query in queries:
            if not query or query in seen:
                continue
            seen.add(query)
            for finder in (search_agency_zoom_customers, search_agency_zoom_leads):
                for record in finder(query) or []:
                    if str(record.get("id")) == customer_id:
                        return record
    except Exception:
        logger.exception("Could not read the Agency Zoom record for transcript %s", transcript.id)
    return None


def _linked_agency_zoom_email(transcript) -> Optional[str]:
    """The email on the Agency Zoom record this call is linked to, if any."""
    record = _linked_agency_zoom_record(transcript)
    return client_note_email.normalize_email(record.get("email")) if record else None


def _chosen_client_language(db: Optional[Session], transcript):
    """The language an agent set for this client on a call page, if any."""
    customer_id = _clean_string(getattr(transcript, "agency_zoom_customer_id", None))
    if db is None or not customer_id:
        return None
    try:
        return db.query(models.ClientLanguage).filter(
            models.ClientLanguage.agency_zoom_customer_id == customer_id).first()
    except Exception:
        logger.exception("Could not read the language set for client %s", customer_id)
        return None


def _client_language_tag(transcript, db: Optional[Session] = None) -> Optional[str]:
    """The language the agency has said this client reads, if it has.

    The language set on a call page comes first, then the client's Agency Zoom
    tags. Either decides which language the note is emailed in, so a client the
    agency knows reads Spanish gets the Spanish copy whichever language this
    particular call happened to be taken in.
    """
    chosen = _chosen_client_language(db, transcript)
    if chosen is not None and chosen.language:
        return chosen.language
    record = _linked_agency_zoom_record(transcript)
    return client_note_email.tag_language(record.get("tags")) if record else None


def _client_language_source(db: Optional[Session], transcript, code: Optional[str]) -> str:
    if not code:
        return "call"
    return "chosen" if _chosen_client_language(db, transcript) is not None else "tag"


@app.get("/api/transcripts/{id}/client-tags")
# The linked client's Agency Zoom tags, and the language their emails go in.
def get_client_tags(id: str, request: Request, db: Session = Depends(get_db)):
    _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)
    linked = bool(_clean_string(transcript.agency_zoom_customer_id))
    record = _linked_agency_zoom_record(transcript) if linked else None
    tags = list((record or {}).get("tags") or [])
    chosen = _chosen_client_language(db, transcript)
    tag_code = client_note_email.tag_language(tags)
    code = (chosen.language if chosen is not None else None) or tag_code
    language = client_note_email.resolve_language(transcript, code)
    return JSONResponse(content={
        "linked": linked,
        "found": record is not None,
        "tags": tags,
        "chosen": chosen.language if chosen is not None else None,
        "chosen_by": chosen.set_by if chosen is not None else None,
        "tag_language": tag_code,
        "language": language,
        "language_name": client_note_email.language_name(language),
        "language_source": "chosen" if chosen is not None else ("tag" if tag_code else "call"),
    })


@app.post("/api/transcripts/{id}/client-language")
# Set the language this client is emailed in: "en", "es", or "" to go back to their tags.
def set_client_language(id: str, request: Request, language: str = Form(""), db: Session = Depends(get_db)):
    admin = _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)
    customer_id = _clean_string(transcript.agency_zoom_customer_id)
    if not customer_id:
        raise HTTPException(status_code=400, detail="Link the client to AgencyZoom first.")
    code = (language or "").strip().lower()
    if code not in {"", "en", "es"}:
        raise HTTPException(status_code=400, detail="Choose English or Spanish.")
    existing = _chosen_client_language(db, transcript)
    if not code:
        if existing is not None:
            db.delete(existing)
    else:
        if existing is None:
            existing = models.ClientLanguage(agency_zoom_customer_id=customer_id, language=code)
            db.add(existing)
        existing.language = code
        existing.set_by = admin
        existing.set_at = datetime.utcnow()
    db.commit()
    return get_client_tags(id, request, db)


def _assigned_agent_name(db: Session, transcript) -> Optional[str]:
    """The real name of the agent this call is assigned to, if we know one.

    The assignment is stored as an extension number, which is not a name a
    client would recognise, so this reaches for the name recorded against that
    user before falling back to the extension's own name on the transcript.
    """
    assignee = _clean_string(getattr(transcript, "assigned_to", None)) or _clean_string(
        getattr(transcript, "extension_number", None))
    if not assignee:
        return None
    user = db.query(models.UserToken).filter(models.UserToken.user_id == assignee).first()
    if user is None:
        return None
    return _clean_string(getattr(user, "agency_zoom_employee_name", None))


def _staff_names(db: Session) -> set[str]:
    """Every name that belongs to the agency rather than to a client.

    Drawn from the users registered here, by their Agency Zoom name and by the
    name on their RingCentral extension. Both full names and first names go in,
    so a note or a caller-ID field carrying either is recognised.
    """
    names: set[str] = set()

    def add(value):
        cleaned = (_clean_string(value) or "").replace(",", " ").strip().lower()
        if not cleaned:
            return
        names.add(cleaned)
        first = cleaned.split()[0]
        if len(first) > 2:
            names.add(first)

    try:
        for user in db.query(models.UserToken).all():
            add(getattr(user, "agency_zoom_employee_name", None))
        # Extension names name the person whose line it is, which on an outbound
        # call is exactly the name caller ID reports
        for row in db.query(models.TranscriptResponse.extension_name).distinct().limit(200):
            add(row[0])
    except Exception:
        logger.exception("Could not build the list of agency names")
    return names


def _note_names_staff_as_client(transcript, staff_names: set[str]) -> Optional[str]:
    """A staff name appearing in the note where the client's name should be.

    The analysis occasionally writes up the agent as though they were the
    caller. It cannot be corrected automatically without rewriting the note,
    which is the one thing this must not do -- so it is reported, and a person
    decides.
    """
    note = (_clean_string(getattr(transcript, "crm_note", None)) or "").lower()
    if not note or not staff_names:
        return None
    client = (_clean_string(getattr(transcript, "agency_zoom_customer_name", None)) or "").lower()
    if client and client.split()[0] in note:
        return None
    found = sorted({name for name in staff_names if len(name) > 2 and name in note})
    return found[0].title() if found else None


def _misattribution_warning(transcript, staff_names: set[str]) -> Optional[str]:
    warnings = []

    who = _note_names_staff_as_client(transcript, staff_names)
    if who:
        client = _clean_string(getattr(transcript, "agency_zoom_customer_name", None))
        warnings.append(
            f"This note names {who}, who works at the agency, and does not name "
            f"{client or 'the client'}. Check it is not describing the agent as the caller."
        )

    # The analysis fills gaps: a call that only ever said "el 24" comes back as
    # "June 24th". Anything it states that cannot be found in the recording is
    # worth a second look before it reaches a customer's file.
    known = {name for name in staff_names}
    for field in ("agency_zoom_customer_name", "client_name", "from_name"):
        value = _clean_string(getattr(transcript, field, None))
        if value:
            known.update(part.lower() for part in value.replace(",", " ").split())
    invented = client_note_email.unsupported_details(
        getattr(transcript, "crm_note", None),
        getattr(transcript, "transcription", None),
        getattr(transcript, "transcription_original", None),
        known_names=known,
    )
    if invented:
        warnings.append(
            f"This note mentions {', '.join(invented)}, which does not appear anywhere in the "
            f"call. Check it against the recording before this goes out."
        )

    return " ".join(warnings) if warnings else None


# The one blocker an agent can clear where they stand, by typing an address.
# Held as a constant because both the panel and the list preview have to tell it
# apart from the blockers that mean "not from here" -- and because a client the
# CRM has no email for is still a client the agency may need to write to.
NO_ADDRESS_BLOCKER = ("No email address on file for this client. Type one in Send to, "
                      "then press Send Email.")


def _note_email_blocker(transcript, to_email: str | None) -> str | None:
    """Why this note email cannot go yet, in words the agent can act on.

    The address is checked last so that a missing one is the blocker reported
    only when everything else is already in order -- which is what lets the
    pages offer the agent a box to type one into rather than a dead end.
    """
    status = transcript.status.value if hasattr(transcript.status, "value") else str(transcript.status)
    if status != models.TranscriptStatus.approved.value:
        return "Approve the transcript first — the note should only go out once it has been checked."
    if not alerts.is_smtp_configured():
        return "Email is not configured on the server. Set SMTP_HOST, SMTP_USER and SMTP_PASSWORD in Railway."
    if not client_note_email.has_note(transcript):
        return "There is no CRM note on this call to send."
    if not client_note_email.normalize_email(to_email):
        return NO_ADDRESS_BLOCKER
    return None


def _note_email_body(db: Session, transcript, draft) -> str:
    """What is in the box: the agent's own edits, or the note itself.

    There is no drafting step. The CRM note is the message -- it goes in
    verbatim, wrapped in the greeting and the sign-off -- so the email is ready
    to send the moment the page opens, and nothing rewrites, shortens or
    reinterprets what was written on the file.

    A saved body is only kept while the note it was made from is unchanged.
    Correcting a note and then emailing the client the version you just fixed
    would be worse than not having the email at all, so a changed note wins over
    a stale edit.
    """
    if not client_note_email.has_note(transcript):
        return ""

    agent = _assigned_agent_name(db, transcript)
    staff = _staff_names(db)
    # The language tag is part of the wording, so a tag changed in Agency Zoom
    # changes the fingerprint and the email follows it, the same way a corrected
    # note does
    tag = _client_language_tag(transcript, db)
    if (draft is not None and (draft.body or "").strip()
            and draft.note_fingerprint == client_note_email.note_fingerprint(
                transcript, agent, staff, tag)):
        return draft.body
    return client_note_email.compose(transcript, agent, staff, tag)


def _note_email_state(db: Session, transcript) -> dict:
    history = _note_email_history(db, transcript.id)
    draft = history[0] if history and history[0].status == "draft" else None
    # The CRM is the authority where it holds an address; where it does not, the
    # one an agent typed to send this note is the only one anybody has.
    to_email = ((draft.to_email if draft else None)
                or _linked_agency_zoom_email(transcript)
                or _last_note_email_address(db, transcript.id))
    blocker = _note_email_blocker(transcript, to_email)
    try:
        body = _note_email_body(db, transcript, draft)
    except ValueError as exc:
        body = ""
        blocker = str(exc)
    staff = _staff_names(db)

    # Which language this is going in, and on whose say-so. An agent about to
    # email a client is entitled to know that before they press Send, and
    # whether it came from the client's tag or from the call itself is the part
    # they can do something about.
    tag = _client_language_tag(transcript, db)
    language = client_note_email.resolve_language(transcript, tag)

    return {
        "language": language,
        "language_name": client_note_email.language_name(language),
        "language_source": _client_language_source(db, transcript, tag),
        "configured": alerts.is_smtp_configured(),
        "from_email": client_note_email.CLIENT_EMAIL_FROM,
        "subject": (draft.subject if draft else None) or client_note_email.SUBJECT,
        "to_email": to_email,
        "has_note": client_note_email.has_note(transcript),
        # The message as it stands, whether or not anyone has saved a draft
        "body": body,
        "edited": bool(draft),
        "draft": _note_email_json(draft),
        "can_send": blocker is None and bool(body.strip()),
        "blocked_reason": blocker,
        # Nothing stands in the way but an address, which the agent can type
        "needs_address": blocker == NO_ADDRESS_BLOCKER,
        "warning": _misattribution_warning(transcript, staff),
        "history": [_note_email_json(row) for row in history if row.status != "draft"],
    }


@app.get("/api/transcripts/{id}/note-email/preview")
# What the client would receive, composed but not saved as a draft.
def preview_note_email(id: str, request: Request, db: Session = Depends(get_db)):
    _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)

    # An unsent draft is what would actually go, edits included; only when there
    # is none does the preview show what drafting would produce.
    draft = _open_note_email_draft(db, transcript.id)
    sent = next((row for row in _note_email_history(db, transcript.id) if row.status == "sent"), None)

    if draft is not None and (draft.body or "").strip():
        body, subject, state = draft.body, draft.subject, "draft"
    elif sent is not None:
        # Already gone. What the client actually received is the only version
        # worth showing; recomposing would display words nobody was ever sent,
        # and the note may well have been edited since.
        body, subject, state = sent.body, sent.subject, "sent"
    elif client_note_email.has_note(transcript):
        try:
            body = client_note_email.compose(
                transcript, _assigned_agent_name(db, transcript), _staff_names(db),
                _client_language_tag(transcript, db))
        except ValueError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        subject, state = client_note_email.SUBJECT, "not drafted yet"
    else:
        body, subject, state = "", client_note_email.SUBJECT, "no note on this call"

    to_email = ((draft.to_email if draft else None)
                or _linked_agency_zoom_email(transcript)
                or _last_note_email_address(db, transcript.id))
    # The preview is where an afternoon of calls gets checked, so it carries
    # what the panel carries: whether this one could go, what is stopping it,
    # and which language it is written in
    blocker = _note_email_blocker(transcript, to_email)
    preview_tag = _client_language_tag(transcript, db)
    preview_language = client_note_email.resolve_language(transcript, preview_tag)

    return JSONResponse(content={
        "state": state,
        "subject": subject,
        "body": body,
        "from_email": client_note_email.CLIENT_EMAIL_FROM,
        "to_email": to_email,
        "already_sent": bool(sent),
        "sent_at": sent.sent_at.isoformat() if sent and sent.sent_at else None,
        "client_name": _clean_string(transcript.client_name) or "",
        "can_send": blocker is None and bool(body.strip()),
        "blocked_reason": blocker,
        "needs_address": blocker == NO_ADDRESS_BLOCKER,
        "language_name": client_note_email.language_name(preview_language),
        "language_source": _client_language_source(db, transcript, preview_tag),
    })


@app.get("/api/transcripts/{id}/note-email")
# Current note-email draft, send history, and whether it can go out.
def get_note_email(id: str, request: Request, db: Session = Depends(get_db)):
    _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)
    return JSONResponse(content=_note_email_state(db, transcript))


@app.put("/api/transcripts/{id}/note-email")
# Save the agent's edits before the note email is sent.
def save_note_email(id: str, data: ClientNoteEmailUpdate, request: Request, db: Session = Depends(get_db)):
    _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)

    body = (data.body or "").strip()
    if not body:
        raise HTTPException(status_code=400, detail="The email cannot be empty")

    to_email = None
    if data.to_email is not None and _clean_string(data.to_email):
        to_email = client_note_email.normalize_email(data.to_email)
        if not to_email:
            raise HTTPException(status_code=400, detail=f"{data.to_email} is not an email address")

    draft = _open_note_email_draft(db, transcript.id)
    if draft is None:
        draft = models.ClientNoteEmail(
            id=uuid.uuid4(), transcript_id=transcript.id,
            subject=client_note_email.SUBJECT, body=body)
        db.add(draft)
    draft.body = body
    draft.subject = _clean_string(data.subject) or draft.subject or client_note_email.SUBJECT
    draft.to_email = to_email or draft.to_email or _linked_agency_zoom_email(transcript)
    # Pinned to the note it was written against, so the edit survives until the
    # note itself changes and then gives way to it
    draft.note_fingerprint = client_note_email.note_fingerprint(
        transcript, _assigned_agent_name(db, transcript), _staff_names(db),
        _client_language_tag(transcript, db))
    db.commit()

    return JSONResponse(content=_note_email_state(db, transcript))


def _send_note_email(db: Session, transcript, sent_by: str,
                     to_email: str | None = None) -> tuple[bool, str]:
    """Email the file note and record the outcome. Returns (sent, message).

    Nobody has to press anything to compose this: with no saved edits the note
    itself is the message, and a row is written here either way, so what was
    sent is stored exactly as it went and a refusal is stored as an attempt.

    An address typed by the agent wins over anything already on the draft or the
    linked record. A client the CRM holds no email for is still a client, and
    the address the agent has in front of them is newer than the one the CRM
    does not have; it is kept on the row, so the record shows where this
    actually went.
    """
    draft = _open_note_email_draft(db, transcript.id)
    # Read before a row is written for this send, so it is the address of an
    # earlier email rather than the empty one this send is about to fill in
    previous = _last_note_email_address(db, transcript.id)
    try:
        body = _note_email_body(db, transcript, draft)
    except ValueError as exc:
        return False, f"__blocked__{exc}"
    if client_note_email.resolve_language(transcript, _client_language_tag(transcript, db)) == "es" and "-" * 40 not in body:
        return False, "__blocked__The Spanish and English email copies must both be present before sending."
    if not body.strip():
        return False, "__blocked__There is no CRM note on this call to send."

    if draft is None:
        draft = models.ClientNoteEmail(
            id=uuid.uuid4(), transcript_id=transcript.id,
            subject=client_note_email.SUBJECT, body=body)
        db.add(draft)
    else:
        # A note corrected since the draft was written wins over the draft
        draft.body = body

    typed = client_note_email.normalize_email(to_email)
    draft.to_email = (typed or draft.to_email
                      or _linked_agency_zoom_email(transcript) or previous)
    blocker = _note_email_blocker(transcript, draft.to_email)
    if blocker:
        return False, f"__blocked__{blocker}"

    sent, message = alerts.send_email_result(
        subject=draft.subject or client_note_email.SUBJECT,
        body_text=draft.body,
        to_addresses=[draft.to_email],
        from_address=client_note_email.CLIENT_EMAIL_FROM,
    )

    draft.from_email = client_note_email.CLIENT_EMAIL_FROM
    draft.note_fingerprint = client_note_email.note_fingerprint(
        transcript, _assigned_agent_name(db, transcript), _staff_names(db),
        _client_language_tag(transcript, db))
    draft.sent_by = sent_by
    draft.error = None if sent else message
    draft.status = "sent" if sent else "failed"
    if sent:
        draft.sent_at = datetime.utcnow()
    db.commit()
    return sent, message


@app.post("/api/transcripts/{id}/note-email/send")
# Email the file note to the client and record the outcome either way. An
# address may be typed here for a client the CRM has no email for.
def send_note_email(id: str, request: Request, db: Session = Depends(get_db),
                    data: Optional[ClientNoteEmailSend] = None):
    admin_username = _require_admin(request, db)
    transcript = _load_transcript_or_404(db, id)

    typed = _clean_string(data.to_email) if data else None
    if typed and not client_note_email.normalize_email(typed):
        raise HTTPException(status_code=400, detail=f"{typed} is not an email address")

    sent, message = _send_note_email(db, transcript, admin_username, to_email=typed)
    if message.startswith("__blocked__"):
        raise HTTPException(status_code=409, detail=message.removeprefix("__blocked__"))

    state = _note_email_state(db, transcript)
    state["message"] = message
    return JSONResponse(content=state, status_code=200 if sent else 502)


def callable_carriers(db: Session) -> dict:
    from carrier_connect_portal import carrier_key
    return {carrier_key(row.name): {"phone": row.phone, "notes": row.notes}
            for row in db.query(models.CarrierLine).all()}


@app.get("/admin/carriers", response_class=HTMLResponse)
# The carriers Carrier Connect may call.
def carriers_page(request: Request, db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)
    from zoom_agency_utils import agency_zoom_carrier_names
    carriers = db.query(models.CarrierLine).order_by(func.lower(models.CarrierLine.name)).all()
    return templates.TemplateResponse(request, "carriers.html", {
        "request": request, "carriers": carriers, "known": agency_zoom_carrier_names(),
        "notice": request.query_params.get("notice")})


def _carriers_notice(message: str):
    from urllib.parse import quote_plus
    return RedirectResponse(url="/admin/carriers?notice=" + quote_plus(message[:600]), status_code=303)


@app.post("/admin/carriers/add")
# Add carriers from a pasted list, one per line; a name already there gets the new number.
def add_carriers(request: Request, carriers: str = Form(""), db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)
    from carrier_connect_portal import carrier_key, parse_carriers
    found, bad = parse_carriers(carriers[:20000])
    existing = {carrier_key(row.name): row for row in db.query(models.CarrierLine).all()}
    for name, phone in found:
        row = existing.get(carrier_key(name))
        if row:
            row.phone = phone
        else:
            db.add(models.CarrierLine(line_id=str(uuid.uuid4()), name=name, phone=phone))
    db.commit()
    message = f"Saved {len(found)} carrier{'' if len(found) == 1 else 's'}."
    if bad:
        message += " Could not read: " + "; ".join(bad) + ". Use one per line, like: Progressive, 877-555-0100"
    return _carriers_notice(message)


@app.post("/admin/carriers/{line_id}")
# Change or remove one carrier.
def save_carrier(line_id: str, request: Request, name: str = Form(""), phone: str = Form(""),
                 notes: str = Form(""), action: str = Form("save"), db: Session = Depends(get_db)):
    if not get_logged_in_transcript_admin(request, db):
        return RedirectResponse(url="/", status_code=303)
    from carrier_connect_portal import carrier_key, clean_notes, us_number
    row = db.query(models.CarrierLine).filter(models.CarrierLine.line_id == line_id).first()
    if not row:
        return _carriers_notice("That carrier is no longer on the list.")
    if action == "remove":
        removed = row.name
        db.delete(row)
        db.commit()
        return _carriers_notice(f"Removed {removed}.")
    name, number, tips = " ".join(name.split())[:100], us_number(phone), clean_notes(notes)
    if not name or not number:
        return _carriers_notice("Nothing was saved. A carrier needs a name and a 10-digit US phone number.")
    if tips is None:
        return _carriers_notice("Nothing was saved. Keep menu tips under 300 characters, without long numbers such as policy or agent codes.")
    if any(carrier_key(other.name) == carrier_key(name) for other in db.query(models.CarrierLine).filter(
            models.CarrierLine.line_id != line_id)):
        return _carriers_notice(f"Nothing was saved. {name} is already on the list.")
    row.name, row.phone, row.notes = name, number, tips or None
    db.commit()
    return _carriers_notice(f"Saved {name}.")


# Carrier Connect: opt-in routes only; no changes to transcript jobs or data.
if _env_flag("CBI_CARRIER_PORTAL_ENABLED", "false"):
    from carrier_connect_portal import register_portal
    from zoom_agency_utils import list_agency_zoom_policies
    # Agents use Carrier Connect too, so any signed-in user will do.
    register_portal(app, templates, get_db, get_logged_in_admin,
                    search_agency_zoom_customers, list_agency_zoom_policies,
                    carrier_transfer_number, callable_carriers)
