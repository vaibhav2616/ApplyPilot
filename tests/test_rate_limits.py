"""Unit tests for outreach rate limits, IST windows, jitter, bounce breaker, caps & grounded Q&A."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from job_engine.applier import FormFieldDescriptor, resolve_standard_field_value, synthesize_grounded_answer
from job_engine.browser_bridge import detect_human_blocker_from_signals
from job_engine.config import AppConfig
from job_engine.db import (
    Application,
    ApplicationStatus,
    Database,
    HRContact,
    Job,
    OutreachEmail,
    OutreachStatus,
    VerificationStatus,
)
from job_engine.mailer import (
    OutreachEngine,
    add_business_days,
    compose_initial_email,
    evaluate_send_gates,
    is_within_active_window,
    validate_email_content,
)


def _ist_to_naive_utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime(year, month, day, hour, minute, tzinfo=ist).astimezone(timezone.utc).replace(
        tzinfo=None
    )


def test_active_sending_window_ist_and_business_days(app_config: AppConfig) -> None:
    win = app_config.outreach.active_window

    # 2026-11-30 is Monday
    inside, next_dt = is_within_active_window(_ist_to_naive_utc(2026, 11, 30, 11, 0), win)
    assert inside is True
    assert next_dt is None

    # Monday 08:15 IST (before 09:30)
    early, next_early = is_within_active_window(_ist_to_naive_utc(2026, 11, 30, 8, 15), win)
    assert early is False
    assert next_early == _ist_to_naive_utc(2026, 11, 30, 9, 30)

    # Saturday 12:00 IST -> deferred to Monday 09:30 IST
    sat, next_sat = is_within_active_window(_ist_to_naive_utc(2026, 12, 5, 12, 0), win)
    assert sat is False
    assert next_sat == _ist_to_naive_utc(2026, 12, 7, 9, 30)

    # 4 business days from Thursday Dec 3 -> Wednesday Dec 9 (skips Sat Dec 5 & Sun Dec 6)
    thu = _ist_to_naive_utc(2026, 12, 3, 14, 0)
    due = add_business_days(thu, 4, win.allowed_days, win.timezone)
    assert due == _ist_to_naive_utc(2026, 12, 9, 14, 0)


async def test_hourly_daily_jitter_and_one_thread_per_company(
    app_config: AppConfig, db: Database
) -> None:
    now = _ist_to_naive_utc(2026, 11, 30, 14, 0)  # Monday 14:00 IST

    async with db.session() as sess:
        c1 = await db.get_or_create_company(sess, "Acme", "acme.io")
        c2 = await db.get_or_create_company(sess, "Beta", "beta.io")
        hr1 = HRContact(
            company_id=c1.id,
            full_name="Priya Sharma",
            title="Recruiter",
            email="priya@acme.io",
            company_domain="acme.io",
            source="career_page",
            verification_status=VerificationStatus.VERIFIED.value,
        )
        hr1_second = HRContact(
            company_id=c1.id,
            full_name="Rahul Verma",
            title="Engineering Manager",
            email="rahul@acme.io",
            company_domain="acme.io",
            source="career_page",
            verification_status=VerificationStatus.VERIFIED.value,
        )
        hr2 = HRContact(
            company_id=c2.id,
            full_name="Neha Gupta",
            title="TA Lead",
            email="neha@beta.io",
            company_domain="beta.io",
            source="career_page",
            verification_status=VerificationStatus.VERIFIED.value,
        )
        sess.add_all([hr1, hr1_second, hr2])
        await sess.flush()

        # Simulate 1 active SENT email to hr1 2 minutes ago (jitter min is 4 min = 240s)
        sess.add(
            OutreachEmail(
                hr_contact_id=hr1.id,
                company_id=c1.id,
                recipient_email=hr1.email,
                subject="Subj",
                body_text="Hello",
                status=OutreachStatus.SENT.value,
                sent_at=now - timedelta(seconds=120),
            )
        )
        await sess.flush()

        # Second HR at SAME company Acme blocked by max_hr_contacts_per_company=1
        d_same_co = await evaluate_send_gates(sess, db, app_config, hr1_second, now_utc=now)
        assert d_same_co.allowed is False
        assert "active HR thread" in d_same_co.reason

        # HR at DIFFERENT company Beta blocked by 4-12 min jitter (last sent 120s ago)
        d_jitter = await evaluate_send_gates(
            sess, db, app_config, hr2, now_utc=now, rng=random.Random(42)
        )
        assert d_jitter.allowed is False
        assert "jitter" in d_jitter.reason.lower()

        # Advance time by 15 minutes (past max jitter) -> allowed
        d_ok = await evaluate_send_gates(
            sess,
            db,
            app_config,
            hr2,
            now_utc=now + timedelta(minutes=15),
            rng=random.Random(42),
        )
        assert d_ok.allowed is True

        # Fill hourly cap (5 total in last hour)
        for i in range(4):
            other_c = await db.get_or_create_company(sess, f"Co{i}", f"co{i}.io")
            other_hr = HRContact(
                company_id=other_c.id,
                full_name=f"HR {i}",
                email=f"hr{i}@co{i}.io",
                company_domain=f"co{i}.io",
                source="hunter",
                verification_status=VerificationStatus.VERIFIED.value,
            )
            sess.add(other_hr)
            await sess.flush()
            sess.add(
                OutreachEmail(
                    hr_contact_id=other_hr.id,
                    company_id=other_c.id,
                    recipient_email=other_hr.email,
                    subject="Subj",
                    body_text="Body",
                    status=OutreachStatus.SENT.value,
                    sent_at=now - timedelta(minutes=20 + i),
                )
            )
        await sess.flush()

        d_hourly = await evaluate_send_gates(
            sess, db, app_config, hr2, now_utc=now + timedelta(minutes=15)
        )
        assert d_hourly.allowed is False
        assert "hourly" in d_hourly.reason.lower()


async def test_bounce_circuit_breaker_and_reply_cancels_followup(
    app_config: AppConfig, db: Database
) -> None:
    now = _ist_to_naive_utc(2026, 11, 30, 15, 0)
    async with db.session() as sess:
        c = await db.get_or_create_company(sess, "Gamma", "gamma.io")
        hr = HRContact(
            company_id=c.id,
            full_name="Ananya Rao",
            email="ananya@gamma.io",
            company_domain="gamma.io",
            source="apollo",
            verification_status=VerificationStatus.VERIFIED.value,
        )
        sess.add(hr)
        await sess.flush()

        # Add 19 healthy SENT emails + 1 BOUNCED email = 5.0% bounce (> 3.0% threshold, sample >= 10)
        for i in range(19):
            sess.add(
                OutreachEmail(
                    hr_contact_id=hr.id,
                    company_id=c.id,
                    recipient_email=f"u{i}@other.io",
                    subject="S",
                    body_text="B",
                    status=OutreachStatus.SENT.value,
                    sent_at=now - timedelta(days=2, hours=i),
                )
            )
        sess.add(
            OutreachEmail(
                hr_contact_id=hr.id,
                company_id=c.id,
                recipient_email="bounced@other.io",
                subject="S",
                body_text="B",
                status=OutreachStatus.BOUNCED.value,
                sent_at=now - timedelta(days=2),
                bounced_at=now - timedelta(days=2),
            )
        )
        await sess.flush()

        c_new = await db.get_or_create_company(sess, "Delta", "delta.io")
        hr_new = HRContact(
            company_id=c_new.id,
            full_name="Karan Mehta",
            email="karan@delta.io",
            company_domain="delta.io",
            source="career_page",
            verification_status=VerificationStatus.VERIFIED.value,
        )
        sess.add(hr_new)
        await sess.flush()

        decision = await evaluate_send_gates(sess, db, app_config, hr_new, now_utc=now)
        assert decision.allowed is False
        assert decision.circuit_broken is True
        assert await db.get_state(sess, "outreach_paused") == "true"

        # Reply sync cancels pending followups
        fu = OutreachEmail(
            hr_contact_id=hr_new.id,
            company_id=c_new.id,
            recipient_email=hr_new.email,
            subject="Re: Role",
            body_text="Bump",
            sequence_step=1,
            status=OutreachStatus.QUEUED.value,
            scheduled_for=now + timedelta(days=4),
        )
        sess.add(fu)
        await sess.flush()

        engine = OutreachEngine(app_config, db)
        cancelled = await engine.cancel_pending_followups(sess, hr_new.id)
        assert cancelled == 1
        assert fu.status == OutreachStatus.CANCELLED.value


def test_spam_guard_and_grounded_qa_and_blocker_detection(app_config: AppConfig) -> None:
    job = Job(
        company_name="Razorpay",
        company_domain="razorpay.com",
        role_title="Backend Engineer",
        normalized_role_title="backend engineer",
        dedupe_key="k1",
        canonical_url="https://razorpay.com/jobs/1",
        url_hash="h1",
        source_name="greenhouse",
        portal_type="greenhouse",
        jd_text="Python FastAPI PostgreSQL Kafka distributed systems",
        matched_resume_id="backend",
    )
    hr = HRContact(
        company_id=1,
        full_name="Meera Nair",
        email="meera@razorpay.com",
        company_domain="razorpay.com",
        source="career_page",
        verification_status=VerificationStatus.VERIFIED.value,
    )
    subj, body = compose_initial_email(app_config, job, hr, "backend")
    ok, issues = validate_email_content(subj, body, app_config.outreach.spam_guard)
    assert ok is True, issues

    bad_ok, bad_issues = validate_email_content(
        "ACT NOW",
        "Click here for guaranteed 100% free job <img src='track.png'/> " + ("word " * 130),
        app_config.outreach.spam_guard,
    )
    assert bad_ok is False
    assert len(bad_issues) >= 3

    # Grounded Q&A uses profile facts only
    field = FormFieldDescriptor(role="textbox", label="Notice Period")
    val, src = resolve_standard_field_value(
        field, app_config.profile, app_config.resumes.resumes[0], None, job
    )
    assert src == "profile"
    assert "30 days" in (val or "")

    open_ans = synthesize_grounded_answer(
        "Tell us about your relevant backend project experience",
        app_config.profile,
        app_config.resumes.resumes[0],
        None,
        job,
    )
    assert "1.5 years" in open_ans
    assert "FastAPI" in open_ans

    # Blocker detection catches CAPTCHA/OTP/Login
    det = detect_human_blocker_from_signals(
        url="https://boards.greenhouse.io/x",
        title="Just a moment...",
        body_text="Verify you are human to continue",
        matched_selectors=[],
        rules=app_config.rules.human_intervention,
    )
    assert det.blocked is True
    assert det.blocker_type == "CAPTCHA"


async def test_platform_daily_apply_cap_count(app_config: AppConfig, db: Database) -> None:
    now = _ist_to_naive_utc(2026, 11, 30, 12, 0)
    async with db.session() as sess:
        c = await db.get_or_create_company(sess, "CapCo", "capco.io")
        j = Job(
            company_id=c.id,
            company_name="CapCo",
            company_domain="capco.io",
            role_title="SDE",
            normalized_role_title="sde",
            dedupe_key="d_cap",
            canonical_url="https://capco.io/1",
            url_hash="u_cap",
            source_name="workday",
            portal_type="workday",
        )
        sess.add(j)
        await sess.flush()
        for _ in range(4):
            sess.add(
                Application(
                    job_id=j.id,
                    resume_id="general_sde",
                    resume_path="r.pdf",
                    source_name="workday",
                    status=ApplicationStatus.SUBMITTED.value,
                    applied_at=now,
                )
            )
        await sess.flush()

        from job_engine.db import start_of_local_day_utc

        day_start = start_of_local_day_utc("Asia/Kolkata", now)
        count = await db.count_applications_since(sess, "workday", day_start)
        workday_cap = app_config.sources.get_source("workday").daily_apply_cap
        assert count == workday_cap == 4
