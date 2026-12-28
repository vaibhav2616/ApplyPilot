"""Async SQLite persistence layer using SQLAlchemy 2.0 + aiosqlite."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
    select,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Return naive UTC datetime for deterministic SQLite timestamp handling."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class JobStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    SKIPPED_BLACKLIST = "SKIPPED_BLACKLIST"
    SKIPPED_COOLDOWN = "SKIPPED_COOLDOWN"
    SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
    SKIPPED_YOE = "SKIPPED_YOE"
    SKIPPED_LOW_FIT = "SKIPPED_LOW_FIT"
    MATCHED = "MATCHED"
    QUEUED_REVIEW = "QUEUED_REVIEW"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    APPLIED = "APPLIED"
    APPLY_FAILED = "APPLY_FAILED"


class ApplicationStatus(str, Enum):
    QUEUED_REVIEW = "QUEUED_REVIEW"
    SUBMITTED = "SUBMITTED"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    FAILED = "FAILED"
    REJECTED_BY_USER = "REJECTED_BY_USER"


class VerificationStatus(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    SYNTAX_OK = "SYNTAX_OK"
    MX_OK = "MX_OK"
    VERIFIED = "VERIFIED"
    INVALID = "INVALID"
    QUARANTINED = "QUARANTINED"


class OutreachStatus(str, Enum):
    DRAFTED = "DRAFTED"
    QUEUED = "QUEUED"
    SENT = "SENT"
    REPLIED = "REPLIED"
    BOUNCED = "BOUNCED"
    CANCELLED = "CANCELLED"
    PAUSED_CIRCUIT_BREAKER = "PAUSED_CIRCUIT_BREAKER"
    QUARANTINED = "QUARANTINED"


class HumanQueueStatus(str, Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    DISMISSED = "DISMISSED"


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    is_blacklisted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_contacted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="SET NULL"), nullable=True
    )
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    company_domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role_title: Mapped[str] = mapped_column(String(300), nullable=False)
    normalized_role_title: Mapped[str] = mapped_column(String(300), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    source_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    portal_type: Mapped[str] = mapped_column(String(64), nullable=False)
    location: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    remote_type: Mapped[str] = mapped_column(String(64), default="unknown", nullable=False)
    yoe_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    yoe_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    salary_text: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    jd_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    apply_url: Mapped[str] = mapped_column(Text, default="", nullable=False)

    fit_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    matched_resume_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fit_rationale: Mapped[str] = mapped_column(Text, default="", nullable=False)
    score_breakdown_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)

    status: Mapped[str] = mapped_column(
        String(32), default=JobStatus.DISCOVERED.value, nullable=False, index=True
    )
    skip_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    resume_id: Mapped[str] = mapped_column(String(64), nullable=False)
    resume_path: Mapped[str] = mapped_column(Text, nullable=False)
    source_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), default=ApplicationStatus.QUEUED_REVIEW.value, nullable=False, index=True
    )
    answers_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    screenshot_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    confirmation_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    human_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class HRContact(Base):
    __tablename__ = "hr_contacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    company_domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    linkedin_url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    verification_status: Mapped[str] = mapped_column(
        String(32), default=VerificationStatus.UNVERIFIED.value, nullable=False, index=True
    )
    verification_details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    is_active_thread: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OutreachEmail(Base):
    __tablename__ = "outreach_emails"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hr_contact_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("hr_contacts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    resume_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    gmail_draft_id: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    gmail_message_id: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    gmail_thread_id: Mapped[str] = mapped_column(String(255), default="", nullable=False, index=True)
    recipient_email: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    attachment_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    sequence_step: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=OutreachStatus.DRAFTED.value, nullable=False, index=True
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bounce_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class HumanInterventionItem(Base):
    __tablename__ = "human_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_name: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    blocker_type: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    screenshot_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=HumanQueueStatus.OPEN.value, nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class EngineState(Base):
    __tablename__ = "engine_state"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class ActionLog(Base):
    __tablename__ = "action_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stage: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(16), default="INFO", nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)


class Database:
    """Async SQLAlchemy database handle and domain queries."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        if database_url.startswith("sqlite+aiosqlite:///"):
            raw_path = database_url[len("sqlite+aiosqlite:///") :]
            if raw_path != ":memory:":
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        self.engine: AsyncEngine = create_async_engine(database_url, echo=False, future=True)
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def init_db(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as sess:
            try:
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    async def get_or_create_company(
        self,
        sess: AsyncSession,
        name: str,
        domain: str,
        is_blacklisted: bool = False,
    ) -> Company:
        norm_domain = domain.strip().lower().removeprefix("www.")
        result = await sess.execute(select(Company).where(Company.domain == norm_domain))
        company = result.scalar_one_or_none()
        if company is not None:
            if is_blacklisted and not company.is_blacklisted:
                company.is_blacklisted = True
            return company
        company = Company(
            name=name.strip() or norm_domain,
            domain=norm_domain,
            is_blacklisted=is_blacklisted,
        )
        sess.add(company)
        await sess.flush()
        return company

    async def is_company_in_cooldown(
        self,
        sess: AsyncSession,
        company_domain: str,
        cooldown_days: int,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        """Check whether a company was contacted/applied within `cooldown_days`."""
        if cooldown_days <= 0:
            return False, None
        ref_now = now or utcnow()
        norm_domain = company_domain.strip().lower().removeprefix("www.")
        result = await sess.execute(select(Company).where(Company.domain == norm_domain))
        company = result.scalar_one_or_none()
        if company is None:
            return False, None

        if company.cooldown_until and company.cooldown_until > ref_now:
            return True, company.cooldown_until

        latest_touch: datetime | None = None
        for dt in (company.last_applied_at, company.last_contacted_at):
            if dt is not None and (latest_touch is None or dt > latest_touch):
                latest_touch = dt

        if latest_touch is None:
            return False, None
        until = latest_touch + timedelta(days=cooldown_days)
        if until > ref_now:
            return True, until
        return False, None

    async def find_duplicate_job(
        self, sess: AsyncSession, url_hash: str, dedupe_key: str
    ) -> Job | None:
        stmt = select(Job).where((Job.url_hash == url_hash) | (Job.dedupe_key == dedupe_key))
        result = await sess.execute(stmt)
        return result.scalars().first()

    async def count_applications_since(
        self, sess: AsyncSession, source_name: str, since_utc: datetime
    ) -> int:
        stmt = (
            select(func.count(Application.id))
            .where(Application.source_name == source_name)
            .where(Application.status == ApplicationStatus.SUBMITTED.value)
            .where(Application.applied_at >= since_utc)
        )
        res = await sess.execute(stmt)
        return int(res.scalar_one() or 0)

    async def count_scrapes_since(
        self, sess: AsyncSession, source_name: str, since_utc: datetime
    ) -> int:
        stmt = (
            select(func.count(Job.id))
            .where(Job.source_name == source_name)
            .where(Job.discovered_at >= since_utc)
        )
        res = await sess.execute(stmt)
        return int(res.scalar_one() or 0)

    async def count_active_hr_threads_for_company(
        self, sess: AsyncSession, company_id: int
    ) -> int:
        active_statuses = (
            OutreachStatus.DRAFTED.value,
            OutreachStatus.QUEUED.value,
            OutreachStatus.SENT.value,
        )
        stmt = (
            select(func.count(func.distinct(OutreachEmail.hr_contact_id)))
            .where(OutreachEmail.company_id == company_id)
            .where(OutreachEmail.status.in_(active_statuses))
        )
        res = await sess.execute(stmt)
        email_threads = int(res.scalar_one() or 0)

        hr_stmt = (
            select(func.count(HRContact.id))
            .where(HRContact.company_id == company_id)
            .where(HRContact.is_active_thread.is_(True))
        )
        hr_res = await sess.execute(hr_stmt)
        flagged_threads = int(hr_res.scalar_one() or 0)
        return max(email_threads, flagged_threads)

    async def count_sent_emails_since(self, sess: AsyncSession, since_utc: datetime) -> int:
        sent_statuses = (
            OutreachStatus.SENT.value,
            OutreachStatus.REPLIED.value,
            OutreachStatus.BOUNCED.value,
        )
        stmt = (
            select(func.count(OutreachEmail.id))
            .where(OutreachEmail.status.in_(sent_statuses))
            .where(OutreachEmail.sent_at >= since_utc)
        )
        res = await sess.execute(stmt)
        return int(res.scalar_one() or 0)

    async def get_last_sent_email_time(self, sess: AsyncSession) -> datetime | None:
        sent_statuses = (
            OutreachStatus.SENT.value,
            OutreachStatus.REPLIED.value,
            OutreachStatus.BOUNCED.value,
        )
        stmt = select(func.max(OutreachEmail.sent_at)).where(
            OutreachEmail.status.in_(sent_statuses)
        )
        res = await sess.execute(stmt)
        return res.scalar_one()

    async def compute_bounce_stats(
        self, sess: AsyncSession, since_utc: datetime | None = None
    ) -> tuple[int, int, float]:
        sent_statuses = (
            OutreachStatus.SENT.value,
            OutreachStatus.REPLIED.value,
            OutreachStatus.BOUNCED.value,
        )
        sent_stmt = select(func.count(OutreachEmail.id)).where(
            OutreachEmail.status.in_(sent_statuses)
        )
        bounced_stmt = select(func.count(OutreachEmail.id)).where(
            OutreachEmail.status == OutreachStatus.BOUNCED.value
        )
        if since_utc is not None:
            sent_stmt = sent_stmt.where(OutreachEmail.sent_at >= since_utc)
            bounced_stmt = bounced_stmt.where(OutreachEmail.sent_at >= since_utc)

        total_sent = int((await sess.execute(sent_stmt)).scalar_one() or 0)
        total_bounced = int((await sess.execute(bounced_stmt)).scalar_one() or 0)
        rate = (total_bounced / total_sent) if total_sent > 0 else 0.0
        return total_sent, total_bounced, rate

    async def get_state(
        self, sess: AsyncSession, key: str, default: str | None = None
    ) -> str | None:
        res = await sess.execute(select(EngineState).where(EngineState.key == key))
        row = res.scalar_one_or_none()
        return row.value if row is not None else default

    async def set_state(self, sess: AsyncSession, key: str, value: str) -> None:
        res = await sess.execute(select(EngineState).where(EngineState.key == key))
        row = res.scalar_one_or_none()
        if row is None:
            sess.add(EngineState(key=key, value=value))
        else:
            row.value = value
            row.updated_at = utcnow()

    async def add_human_item(
        self,
        sess: AsyncSession,
        entity_type: str,
        blocker_type: str,
        reason: str,
        source_name: str = "",
        url: str = "",
        entity_id: int | None = None,
        screenshot_path: str = "",
    ) -> HumanInterventionItem:
        item = HumanInterventionItem(
            entity_type=entity_type,
            entity_id=entity_id,
            source_name=source_name,
            url=url,
            blocker_type=blocker_type,
            reason=reason,
            screenshot_path=screenshot_path,
            status=HumanQueueStatus.OPEN.value,
        )
        sess.add(item)
        await sess.flush()
        return item

    async def log_action(
        self,
        sess: AsyncSession,
        stage: str,
        message: str,
        level: str = "INFO",
        details: dict[str, Any] | None = None,
    ) -> None:
        sess.add(
            ActionLog(
                stage=stage,
                level=level,
                message=message,
                details_json=json.dumps(details or {}, default=str),
            )
        )


def start_of_local_day_utc(tz_name: str, now_utc: datetime | None = None) -> datetime:
    """Return the start of today in `tz_name` converted to naive UTC datetime."""
    tz = ZoneInfo(tz_name)
    ref = (now_utc or utcnow()).replace(tzinfo=timezone.utc)
    local_now = ref.astimezone(tz)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)
