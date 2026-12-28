"""Unit tests for HR email syntax, DNS MX lookup, SMTP/API verification, and quarantine."""

from __future__ import annotations

from job_engine.config import AppConfig
from job_engine.db import Database, HRContact, Job, OutreachStatus, VerificationStatus
from job_engine.hr_finder import is_contact_sendable, verify_email_address
from job_engine.mailer import OutreachEngine


async def test_syntax_and_role_trap_quarantined(app_config: AppConfig) -> None:
    bad_syntax = await verify_email_address("not-an-email", app_config)
    assert bad_syntax.status == VerificationStatus.QUARANTINED
    assert bad_syntax.is_sendable is False
    assert bad_syntax.syntax_ok is False

    noreply = await verify_email_address("noreply@acme.io", app_config)
    assert noreply.status == VerificationStatus.QUARANTINED
    assert noreply.is_sendable is False


async def test_mx_lookup_pass_and_fail(app_config: AppConfig) -> None:
    def mock_mx_ok(domain: str) -> list[str]:
        assert domain == "goodcorp.io"
        return ["aspmx.l.google.com"]

    def mock_mx_fail(domain: str) -> list[str]:
        return []

    ok_res = await verify_email_address(
        "recruiter@goodcorp.io", app_config, mx_resolver=mock_mx_ok
    )
    assert ok_res.status == VerificationStatus.VERIFIED
    assert ok_res.is_sendable is True
    assert ok_res.mx_ok is True
    assert ok_res.mx_hosts == ["aspmx.l.google.com"]

    fail_res = await verify_email_address(
        "recruiter@nomx.invalid", app_config, mx_resolver=mock_mx_fail
    )
    assert fail_res.status == VerificationStatus.QUARANTINED
    assert fail_res.is_sendable is False
    assert fail_res.mx_ok is False


async def test_smtp_and_strict_verification_quarantine(app_config: AppConfig) -> None:
    def mock_mx(_domain: str) -> list[str]:
        return ["mx1.example.com"]

    async def smtp_reject(email: str, mx: str, helo: str, frm: str):
        return "undeliverable", "550 5.1.1 User Unknown"

    async def smtp_accept(email: str, mx: str, helo: str, frm: str):
        return "deliverable", "250 2.1.5 OK"

    async def smtp_inconclusive(email: str, mx: str, helo: str, frm: str):
        return "inconclusive", "Port 25 timed out"

    rejected = await verify_email_address(
        "ghost@example.com",
        app_config,
        mx_resolver=mock_mx,
        smtp_probe=smtp_reject,
    )
    assert rejected.status == VerificationStatus.QUARANTINED
    assert rejected.is_sendable is False

    accepted = await verify_email_address(
        "real@example.com",
        app_config,
        mx_resolver=mock_mx,
        smtp_probe=smtp_accept,
    )
    assert accepted.status == VerificationStatus.VERIFIED
    assert accepted.is_sendable is True

    # Strict mode quarantines inconclusive probe as MX_OK (not sendable)
    app_config.rules.hr_discovery.require_smtp_or_api_verification = True
    strict_res = await verify_email_address(
        "maybe@example.com",
        app_config,
        mx_resolver=mock_mx,
        smtp_probe=smtp_inconclusive,
    )
    assert strict_res.status == VerificationStatus.MX_OK
    assert strict_res.is_sendable is False


async def test_unverified_contact_never_auto_sent(
    app_config: AppConfig, db: Database
) -> None:
    async with db.session() as sess:
        c = await db.get_or_create_company(sess, "QuarantineCo", "quarantine.io")
        j = Job(
            company_id=c.id,
            company_name="QuarantineCo",
            company_domain="quarantine.io",
            role_title="Backend Engineer",
            normalized_role_title="backend engineer",
            dedupe_key="dk_q",
            canonical_url="https://quarantine.io/jobs/1",
            url_hash="uh_q",
            source_name="greenhouse",
            portal_type="greenhouse",
            matched_resume_id="backend",
        )
        hr = HRContact(
            company_id=c.id,
            full_name="Unverified Recruiter",
            email="unverified@quarantine.io",
            company_domain="quarantine.io",
            source="web_search",
            verification_status=VerificationStatus.QUARANTINED.value,
        )
        sess.add_all([j, hr])
        await sess.flush()

        assert is_contact_sendable(hr) is False

        engine = OutreachEngine(app_config, db)
        email_row = await engine.process_outreach_for_contact(
            sess=sess,
            job=j,
            hr_contact=hr,
            mode_override="auto_send",
        )
        assert email_row.status == OutreachStatus.QUARANTINED.value
        assert email_row.sent_at is None
