"""Module F: Official Gmail API OAuth2 Outreach Engine with Anti-Ban Guards."""

from __future__ import annotations

import base64
import logging
import mimetypes
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from job_engine.config import ActiveWindowSettings, AppConfig, OutreachConfig, SpamGuardSettings
from job_engine.db import (
    Company,
    Database,
    HRContact,
    Job,
    OutreachEmail,
    OutreachStatus,
    start_of_local_day_utc,
    utcnow,
)
from job_engine.hr_finder import is_contact_sendable

logger = logging.getLogger(__name__)

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]

_HTML_TAG_RE = re.compile(r"<\s*(?:html|body|div|img|script|a\s+href|table)\b", re.IGNORECASE)


@dataclass(slots=True)
class OutreachGateDecision:
    allowed: bool
    reason: str
    next_eligible_at: datetime | None = None
    circuit_broken: bool = False


def is_within_active_window(
    now_utc: datetime,
    window: ActiveWindowSettings,
) -> tuple[bool, datetime | None]:
    """Check whether `now_utc` falls within configured local days & HH:MM window."""
    tz = ZoneInfo(window.timezone)
    aware_utc = (
        now_utc.replace(tzinfo=timezone.utc)
        if now_utc.tzinfo is None
        else now_utc.astimezone(timezone.utc)
    )
    local_dt = aware_utc.astimezone(tz)
    day_abbr = local_dt.strftime("%a")
    start_t = window.start_as_time()
    end_t = window.end_as_time()

    if day_abbr in window.allowed_days and start_t <= local_dt.time() <= end_t:
        return True, None

    # Find next valid window start in local timezone
    candidate = local_dt.replace(
        hour=start_t.hour, minute=start_t.minute, second=0, microsecond=0
    )
    if day_abbr in window.allowed_days and local_dt.time() < start_t:
        return False, candidate.astimezone(timezone.utc).replace(tzinfo=None)

    for offset in range(1, 8):
        next_day = (local_dt + timedelta(days=offset)).replace(
            hour=start_t.hour, minute=start_t.minute, second=0, microsecond=0
        )
        if next_day.strftime("%a") in window.allowed_days:
            return False, next_day.astimezone(timezone.utc).replace(tzinfo=None)
    return False, None


def add_business_days(
    start_utc: datetime,
    business_days: int,
    allowed_days: list[str],
    tz_name: str,
) -> datetime:
    """Advance `start_utc` by `business_days` counting only configured allowed weekdays."""
    tz = ZoneInfo(tz_name)
    aware = (
        start_utc.replace(tzinfo=timezone.utc)
        if start_utc.tzinfo is None
        else start_utc.astimezone(timezone.utc)
    )
    local_dt = aware.astimezone(tz)
    added = 0
    while added < business_days:
        local_dt = local_dt + timedelta(days=1)
        if local_dt.strftime("%a") in allowed_days:
            added += 1
    return local_dt.astimezone(timezone.utc).replace(tzinfo=None)


def count_words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def validate_email_content(
    subject: str,
    body_text: str,
    spam_guard: SpamGuardSettings,
) -> tuple[bool, list[str]]:
    """Enforce plain-text only, < max_words, and zero spam trigger phrases."""
    issues: list[str] = []
    if not subject.strip():
        issues.append("Email subject is empty.")
    if spam_guard.plain_text_only and _HTML_TAG_RE.search(body_text or ""):
        issues.append("HTML markup or tracking pixel detected in plain-text email.")
    wc = count_words(body_text)
    if wc > spam_guard.max_words:
        issues.append(f"Word count {wc} exceeds max_words ({spam_guard.max_words}).")
    lower_all = f"{subject}\n{body_text}".lower()
    for word in spam_guard.forbidden_words:
        if word.lower() in lower_all:
            issues.append(f"Forbidden spam trigger phrase detected: {word!r}")
    return len(issues) == 0, issues


def compose_initial_email(
    config: AppConfig,
    job: Job,
    hr_contact: HRContact,
    resume_id: str,
    matched_skills: list[str] | None = None,
) -> tuple[str, str]:
    """Compose a concise (<120 word) plain-text personalized outreach email."""
    resume_cfg = next(
        (r for r in config.resumes.resumes if r.id == resume_id),
        config.resumes.resumes[0],
    )
    first_name = (hr_contact.full_name.strip().split() or ["there"])[0]
    skills = matched_skills or resume_cfg.primary_keywords[:3]
    top_skills = ", ".join(skills[:3])

    portfolio = config.profile.links.portfolio or config.profile.links.github
    portfolio_line = (
        f"Portfolio/work: {portfolio}."
        if config.outreach.sending.include_portfolio_link and portfolio
        else ""
    )

    body = config.outreach.initial_template.format(
        first_name=first_name,
        role_title=job.role_title,
        company=job.company_name,
        pitch_angle=resume_cfg.pitch_angle,
        top_skills=top_skills,
        portfolio_line=portfolio_line,
        sender_name=config.profile.personal.full_name,
        sender_linkedin=config.profile.links.linkedin,
    )
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    max_w = config.outreach.spam_guard.max_words
    if count_words(body) > max_w:
        words = body.split()
        body = " ".join(words[: max_w - 4]) + f"\n\nBest,\n{config.profile.personal.first_name}"

    subject = f"{job.role_title} at {job.company_name} - {config.profile.personal.full_name}"
    return subject, body


def compose_followup_email(
    config: AppConfig,
    job: Job,
    hr_contact: HRContact,
    initial_subject: str,
    matched_skills: list[str] | None = None,
) -> tuple[str, str]:
    resume_cfg = next(
        (r for r in config.resumes.resumes if r.id == (job.matched_resume_id or "")),
        config.resumes.resumes[0],
    )
    first_name = (hr_contact.full_name.strip().split() or ["there"])[0]
    top_skills = ", ".join((matched_skills or resume_cfg.primary_keywords)[:3])
    body = config.outreach.followup.template.format(
        first_name=first_name,
        role_title=job.role_title,
        company=job.company_name,
        top_skills=top_skills,
        sender_name=config.profile.personal.full_name,
    ).strip()
    prefix = config.outreach.followup.subject_prefix
    subject = initial_subject if initial_subject.startswith(prefix) else f"{prefix}{initial_subject}"
    return subject, body


def build_mime_message(
    sender_email: str,
    recipient_email: str,
    subject: str,
    body_text: str,
    thread_id: str | None = None,
    in_reply_to: str | None = None,
    attachment_path: Path | None = None,
) -> dict[str, Any]:
    """Build base64url-encoded plain-text MIME payload for Gmail API."""
    if attachment_path and attachment_path.exists():
        msg: Any = MIMEMultipart()
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        ctype, _ = mimetypes.guess_type(str(attachment_path))
        maintype, subtype = (ctype or "application/pdf").split("/", 1)
        part = MIMEBase(maintype, subtype)
        part.set_payload(attachment_path.read_bytes())
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=attachment_path.name)
        msg.attach(part)
    else:
        msg = MIMEText(body_text, "plain", "utf-8")

    msg["To"] = recipient_email
    if sender_email:
        msg["From"] = sender_email
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    payload: dict[str, Any] = {"raw": raw}
    if thread_id:
        payload["threadId"] = thread_id
    return payload


class GmailClient:
    """Official Gmail API (OAuth2) wrapper with zero brittle UI automation."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._service: Any = None

    def credentials_status(self) -> dict[str, Any]:
        creds_file = self.config.resolve_path(self.config.env.gmail_credentials_file)
        token_file = self.config.resolve_path(self.config.env.gmail_token_file)
        return {
            "credentials_file": str(creds_file),
            "credentials_present": creds_file.exists(),
            "token_file": str(token_file),
            "token_present": token_file.exists(),
            "sender_email": self.config.env.gmail_sender_email,
        }

    def authenticate(self, interactive: bool = False) -> Any:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        creds_file = self.config.resolve_path(self.config.env.gmail_credentials_file)
        token_file = self.config.resolve_path(self.config.env.gmail_token_file)
        creds = None
        if token_file.exists():
            creds = Credentials.from_authorized_user_file(str(token_file), GMAIL_SCOPES)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not interactive:
                    raise RuntimeError(
                        f"Gmail OAuth token missing/expired at {token_file}. Run interactive auth first."
                    )
                if not creds_file.exists():
                    raise FileNotFoundError(
                        f"Gmail OAuth client secrets file not found at {creds_file}"
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), GMAIL_SCOPES)
                creds = flow.run_local_server(port=0)
            token_file.parent.mkdir(parents=True, exist_ok=True)
            token_file.write_text(creds.to_json(), encoding="utf-8")

        self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def _svc(self) -> Any:
        if self._service is None:
            return self.authenticate(interactive=False)
        return self._service

    def create_draft(
        self,
        recipient_email: str,
        subject: str,
        body_text: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        attachment_path: Path | None = None,
    ) -> dict[str, Any]:
        mime = build_mime_message(
            sender_email=self.config.env.gmail_sender_email,
            recipient_email=recipient_email,
            subject=subject,
            body_text=body_text,
            thread_id=thread_id,
            in_reply_to=in_reply_to,
            attachment_path=attachment_path,
        )
        return self._svc().users().drafts().create(userId="me", body={"message": mime}).execute()

    def send_message(
        self,
        recipient_email: str,
        subject: str,
        body_text: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        attachment_path: Path | None = None,
    ) -> dict[str, Any]:
        mime = build_mime_message(
            sender_email=self.config.env.gmail_sender_email,
            recipient_email=recipient_email,
            subject=subject,
            body_text=body_text,
            thread_id=thread_id,
            in_reply_to=in_reply_to,
            attachment_path=attachment_path,
        )
        return self._svc().users().messages().send(userId="me", body=mime).execute()

    def inspect_thread_status(self, thread_id: str) -> str:
        """Return 'REPLIED', 'BOUNCED', or 'NONE' for an existing Gmail thread."""
        if not thread_id:
            return "NONE"
        thread = (
            self._svc()
            .users()
            .threads()
            .get(userId="me", id=thread_id, format="metadata", metadataHeaders=["From", "Subject"])
            .execute()
        )
        sender_lower = self.config.env.gmail_sender_email.strip().lower()
        bounce_patterns = [
            p.lower() for p in self.config.outreach.bounce_circuit_breaker.bounce_sender_patterns
        ]
        for msg in thread.get("messages", []):
            headers = {
                h["name"].lower(): h["value"]
                for h in msg.get("payload", {}).get("headers", [])
            }
            frm = headers.get("from", "").lower()
            subj = headers.get("subject", "").lower()
            snippet = (msg.get("snippet") or "").lower()
            combined = f"{frm} {subj} {snippet}"
            if any(bp in combined for bp in bounce_patterns):
                return "BOUNCED"
            if sender_lower and sender_lower not in frm and frm:
                return "REPLIED"
        return "NONE"


async def evaluate_send_gates(
    sess: AsyncSession,
    db: Database,
    config: AppConfig,
    hr_contact: HRContact,
    now_utc: datetime | None = None,
    rng: random.Random | None = None,
    ignore_company_thread_id: int | None = None,
) -> OutreachGateDecision:
    """Enforce verification quarantine, bounce circuit breaker, company cap, window, caps & jitter."""
    ref_now = now_utc or utcnow()
    outreach_cfg = config.outreach
    rules_cfg = config.rules

    # 1. Quarantine check: NEVER auto-send to unverified emails
    if not is_contact_sendable(hr_contact):
        return OutreachGateDecision(
            allowed=False,
            reason=f"Contact {hr_contact.email} is quarantined (status={hr_contact.verification_status}).",
        )

    # 2. Bounce circuit breaker check
    if outreach_cfg.bounce_circuit_breaker.enabled:
        paused_flag = await db.get_state(sess, "outreach_paused", "false")
        if paused_flag == "true":
            pause_reason = await db.get_state(
                sess, "outreach_pause_reason", "Outreach paused by bounce circuit breaker."
            )
            return OutreachGateDecision(
                allowed=False,
                reason=pause_reason or "Outreach paused by bounce circuit breaker.",
                circuit_broken=True,
            )

        total_sent, total_bounced, bounce_rate = await db.compute_bounce_stats(sess)
        cb = outreach_cfg.bounce_circuit_breaker
        if total_sent >= cb.min_sample_size and bounce_rate > cb.max_bounce_rate:
            reason = (
                f"Bounce circuit breaker tripped: {total_bounced}/{total_sent} "
                f"({bounce_rate:.1%}) exceeds limit ({cb.max_bounce_rate:.1%})."
            )
            await db.set_state(sess, "outreach_paused", "true")
            await db.set_state(sess, "outreach_pause_reason", reason)
            return OutreachGateDecision(allowed=False, reason=reason, circuit_broken=True)

    # 3. Max active HR contacts per company
    active_threads = await db.count_active_hr_threads_for_company(sess, hr_contact.company_id)
    if ignore_company_thread_id is not None and hr_contact.id == ignore_company_thread_id:
        active_threads = max(0, active_threads - 1)
    if active_threads >= rules_cfg.companies.max_hr_contacts_per_company:
        return OutreachGateDecision(
            allowed=False,
            reason=(
                f"Company already has {active_threads} active HR thread(s); "
                f"limit is {rules_cfg.companies.max_hr_contacts_per_company}."
            ),
        )

    # 4. Active local sending window (e.g. Mon-Fri 09:30-18:30 IST)
    in_window, next_win = is_within_active_window(ref_now, outreach_cfg.active_window)
    if not in_window:
        return OutreachGateDecision(
            allowed=False,
            reason=f"Outside active sending window ({outreach_cfg.active_window.timezone}).",
            next_eligible_at=next_win,
        )

    # 5. Daily cold email cap
    day_start = start_of_local_day_utc(outreach_cfg.active_window.timezone, ref_now)
    sent_today = await db.count_sent_emails_since(sess, day_start)
    if sent_today >= outreach_cfg.sending.daily_cold_email_cap:
        return OutreachGateDecision(
            allowed=False,
            reason=f"Daily cold email cap ({outreach_cfg.sending.daily_cold_email_cap}) reached.",
        )

    # 6. Hourly cap
    hour_ago = ref_now - timedelta(hours=1)
    sent_last_hour = await db.count_sent_emails_since(sess, hour_ago)
    if sent_last_hour >= outreach_cfg.sending.hourly_cap:
        return OutreachGateDecision(
            allowed=False,
            reason=f"Hourly email cap ({outreach_cfg.sending.hourly_cap}) reached.",
            next_eligible_at=ref_now + timedelta(minutes=15),
        )

    # 7. Randomized inter-email jitter
    last_sent = await db.get_last_sent_email_time(sess)
    if last_sent is not None and outreach_cfg.sending.max_jitter_seconds > 0:
        gen = rng or random.Random()
        required_gap = gen.randint(
            outreach_cfg.sending.min_jitter_seconds,
            outreach_cfg.sending.max_jitter_seconds,
        )
        eligible_at = last_sent + timedelta(seconds=required_gap)
        if ref_now < eligible_at:
            return OutreachGateDecision(
                allowed=False,
                reason=f"Inter-email jitter spacing active until {eligible_at.isoformat()}Z.",
                next_eligible_at=eligible_at,
            )

    return OutreachGateDecision(allowed=True, reason="All outreach gates passed.")


class OutreachEngine:
    """Coordinates personalized plain-text outreach, reply/bounce sync, and follow-ups."""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        gmail_client: GmailClient | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.gmail = gmail_client or GmailClient(config)

    async def sync_replies_and_bounces(self, sess: AsyncSession) -> dict[str, int]:
        """Inspect sent threads via Gmail API; cancel follow-ups on reply & trip breaker on bounce."""
        counts = {"checked": 0, "replied": 0, "bounced": 0, "cancelled_followups": 0}
        sent_rows = (
            await sess.execute(
                select(OutreachEmail).where(
                    OutreachEmail.status == OutreachStatus.SENT.value,
                    OutreachEmail.gmail_thread_id != "",
                )
            )
        ).scalars().all()

        for row in sent_rows:
            counts["checked"] += 1
            try:
                status = self.gmail.inspect_thread_status(row.gmail_thread_id)
            except Exception as exc:
                logger.warning("Gmail thread check failed for %s: %s", row.gmail_thread_id, exc)
                continue

            if status == "REPLIED":
                row.status = OutreachStatus.REPLIED.value
                row.replied_at = utcnow()
                counts["replied"] += 1
                counts["cancelled_followups"] += await self.cancel_pending_followups(
                    sess, row.hr_contact_id
                )
            elif status == "BOUNCED":
                row.status = OutreachStatus.BOUNCED.value
                row.bounced_at = utcnow()
                row.bounce_reason = "Delivery bounce detected on Gmail thread."
                counts["bounced"] += 1
                counts["cancelled_followups"] += await self.cancel_pending_followups(
                    sess, row.hr_contact_id
                )

        # Re-evaluate bounce circuit breaker immediately after sync
        if self.config.outreach.bounce_circuit_breaker.enabled:
            total_sent, total_bounced, rate = await self.db.compute_bounce_stats(sess)
            cb = self.config.outreach.bounce_circuit_breaker
            if total_sent >= cb.min_sample_size and rate > cb.max_bounce_rate:
                reason = (
                    f"Bounce circuit breaker tripped: {total_bounced}/{total_sent} "
                    f"({rate:.1%}) > {cb.max_bounce_rate:.1%}."
                )
                await self.db.set_state(sess, "outreach_paused", "true")
                await self.db.set_state(sess, "outreach_pause_reason", reason)

        return counts

    async def cancel_pending_followups(
        self, sess: AsyncSession, hr_contact_id: int
    ) -> int:
        """Cancel any queued/drafted follow-up messages for a contact once replied/bounced."""
        rows = (
            await sess.execute(
                select(OutreachEmail).where(
                    OutreachEmail.hr_contact_id == hr_contact_id,
                    OutreachEmail.sequence_step > 0,
                    OutreachEmail.status.in_(
                        (OutreachStatus.QUEUED.value, OutreachStatus.DRAFTED.value)
                    ),
                )
            )
        ).scalars().all()
        for r in rows:
            r.status = OutreachStatus.CANCELLED.value
        contact = await sess.get(HRContact, hr_contact_id)
        if contact is not None:
            contact.is_active_thread = False
        return len(rows)

    async def process_outreach_for_contact(
        self,
        sess: AsyncSession,
        job: Job,
        hr_contact: HRContact,
        mode_override: str | None = None,
        now_utc: datetime | None = None,
    ) -> OutreachEmail:
        """Draft or send an anti-ban personalized email to a verified HR contact."""
        ref_now = now_utc or utcnow()
        mode = mode_override or self.config.outreach.sending.mode
        resume_id = job.matched_resume_id or self.config.resumes.resumes[0].id
        resume_cfg = next(
            (r for r in self.config.resumes.resumes if r.id == resume_id),
            self.config.resumes.resumes[0],
        )
        attachment = (
            self.config.resolve_path(resume_cfg.pdf_path)
            if self.config.outreach.sending.attach_resume_pdf
            else None
        )

        subject, body = compose_initial_email(self.config, job, hr_contact, resume_id)
        valid_content, issues = validate_email_content(
            subject, body, self.config.outreach.spam_guard
        )
        if not valid_content:
            raise ValueError(f"Email failed spam_guard validation: {'; '.join(issues)}")

        if not is_contact_sendable(hr_contact):
            email_row = OutreachEmail(
                hr_contact_id=hr_contact.id,
                company_id=hr_contact.company_id,
                job_id=job.id,
                resume_id=resume_id,
                recipient_email=hr_contact.email,
                subject=subject,
                body_text=body,
                attachment_path=str(attachment) if attachment else "",
                sequence_step=0,
                status=OutreachStatus.QUARANTINED.value,
            )
            sess.add(email_row)
            await sess.flush()
            return email_row

        if mode == "draft_only":
            draft_id = ""
            thread_id = ""
            try:
                res = self.gmail.create_draft(
                    recipient_email=hr_contact.email,
                    subject=subject,
                    body_text=body,
                    attachment_path=attachment,
                )
                draft_id = str(res.get("id") or "")
                thread_id = str((res.get("message") or {}).get("threadId") or "")
            except Exception as exc:
                logger.info("Local-only draft saved (Gmail OAuth unavailable): %s", exc)

            email_row = OutreachEmail(
                hr_contact_id=hr_contact.id,
                company_id=hr_contact.company_id,
                job_id=job.id,
                resume_id=resume_id,
                gmail_draft_id=draft_id,
                gmail_thread_id=thread_id,
                recipient_email=hr_contact.email,
                subject=subject,
                body_text=body,
                attachment_path=str(attachment) if attachment else "",
                sequence_step=0,
                status=OutreachStatus.DRAFTED.value,
            )
            hr_contact.is_active_thread = True
            sess.add(email_row)
            await sess.flush()
            return email_row

        # Live auto_send mode: enforce ALL anti-ban gates
        decision = await evaluate_send_gates(
            sess=sess,
            db=self.db,
            config=self.config,
            hr_contact=hr_contact,
            now_utc=ref_now,
        )
        if not decision.allowed:
            status = (
                OutreachStatus.PAUSED_CIRCUIT_BREAKER.value
                if decision.circuit_broken
                else OutreachStatus.QUEUED.value
            )
            email_row = OutreachEmail(
                hr_contact_id=hr_contact.id,
                company_id=hr_contact.company_id,
                job_id=job.id,
                resume_id=resume_id,
                recipient_email=hr_contact.email,
                subject=subject,
                body_text=body,
                attachment_path=str(attachment) if attachment else "",
                sequence_step=0,
                status=status,
                scheduled_for=decision.next_eligible_at,
            )
            sess.add(email_row)
            await sess.flush()
            return email_row

        sent_res = self.gmail.send_message(
            recipient_email=hr_contact.email,
            subject=subject,
            body_text=body,
            attachment_path=attachment,
        )
        msg_id = str(sent_res.get("id") or "")
        thread_id = str(sent_res.get("threadId") or "")
        email_row = OutreachEmail(
            hr_contact_id=hr_contact.id,
            company_id=hr_contact.company_id,
            job_id=job.id,
            resume_id=resume_id,
            gmail_message_id=msg_id,
            gmail_thread_id=thread_id,
            recipient_email=hr_contact.email,
            subject=subject,
            body_text=body,
            attachment_path=str(attachment) if attachment else "",
            sequence_step=0,
            status=OutreachStatus.SENT.value,
            sent_at=ref_now,
        )
        hr_contact.is_active_thread = True
        sess.add(email_row)

        company = await sess.get(Company, hr_contact.company_id)
        if company:
            company.last_contacted_at = ref_now

        # Schedule polite bump if followup is enabled
        if self.config.outreach.followup.enabled and self.config.outreach.followup.max_followups > 0:
            fu_subj, fu_body = compose_followup_email(config=self.config, job=job, hr_contact=hr_contact, initial_subject=subject)
            fu_time = add_business_days(
                ref_now,
                self.config.outreach.followup.wait_business_days,
                self.config.outreach.active_window.allowed_days,
                self.config.outreach.active_window.timezone,
            )
            sess.add(
                OutreachEmail(
                    hr_contact_id=hr_contact.id,
                    company_id=hr_contact.company_id,
                    job_id=job.id,
                    resume_id=resume_id,
                    gmail_thread_id=thread_id,
                    recipient_email=hr_contact.email,
                    subject=fu_subj,
                    body_text=fu_body,
                    sequence_step=1,
                    status=OutreachStatus.QUEUED.value,
                    scheduled_for=fu_time,
                )
            )

        await sess.flush()
        return email_row

    async def process_due_followups(
        self,
        sess: AsyncSession,
        mode_override: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, int]:
        """Process follow-up emails whose `scheduled_for` timestamp has arrived."""
        ref_now = now_utc or utcnow()
        mode = mode_override or self.config.outreach.sending.mode
        stats = {"checked": 0, "sent": 0, "drafted": 0, "deferred": 0}

        due_rows = (
            await sess.execute(
                select(OutreachEmail).where(
                    OutreachEmail.sequence_step > 0,
                    OutreachEmail.status == OutreachStatus.QUEUED.value,
                    OutreachEmail.scheduled_for <= ref_now,
                )
            )
        ).scalars().all()

        for row in due_rows:
            stats["checked"] += 1
            contact = await sess.get(HRContact, row.hr_contact_id)
            if contact is None or not is_contact_sendable(contact):
                row.status = OutreachStatus.QUARANTINED.value
                continue

            if mode == "draft_only":
                try:
                    res = self.gmail.create_draft(
                        recipient_email=row.recipient_email,
                        subject=row.subject,
                        body_text=row.body_text,
                        thread_id=row.gmail_thread_id or None,
                    )
                    row.gmail_draft_id = str(res.get("id") or "")
                except Exception:
                    pass
                row.status = OutreachStatus.DRAFTED.value
                stats["drafted"] += 1
                continue

            decision = await evaluate_send_gates(
                sess=sess,
                db=self.db,
                config=self.config,
                hr_contact=contact,
                now_utc=ref_now,
                ignore_company_thread_id=contact.id,
            )
            if not decision.allowed:
                if decision.circuit_broken:
                    row.status = OutreachStatus.PAUSED_CIRCUIT_BREAKER.value
                elif decision.next_eligible_at:
                    row.scheduled_for = decision.next_eligible_at
                stats["deferred"] += 1
                continue

            sent_res = self.gmail.send_message(
                recipient_email=row.recipient_email,
                subject=row.subject,
                body_text=row.body_text,
                thread_id=row.gmail_thread_id or None,
            )
            row.gmail_message_id = str(sent_res.get("id") or "")
            row.status = OutreachStatus.SENT.value
            row.sent_at = ref_now
            stats["sent"] += 1

        await sess.flush()
        return stats

