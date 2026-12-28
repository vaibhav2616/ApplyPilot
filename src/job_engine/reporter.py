"""Module G (Diagnostics & Digest): Doctor health check and Daily Markdown Reporter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from job_engine.browser_bridge import check_cdp_endpoint
from job_engine.config import AppConfig
from job_engine.db import (
    ActionLog,
    Application,
    ApplicationStatus,
    Database,
    HRContact,
    HumanInterventionItem,
    HumanQueueStatus,
    Job,
    JobStatus,
    OutreachEmail,
    OutreachStatus,
    VerificationStatus,
)
from job_engine.mailer import GmailClient
from job_engine.matcher import ResumeCache


async def run_doctor(config: AppConfig, db: Database) -> dict[str, Any]:
    """Verify Chrome CDP, Gmail OAuth2, SQLite DB, config customizations, and PDFs."""
    checks: list[dict[str, Any]] = []

    # 1. Profile customization check
    placeholder_email = config.profile.personal.email == "you@example.com"
    checks.append(
        {
            "component": "config.profile",
            "ok": not placeholder_email,
            "status": "WARN" if placeholder_email else "OK",
            "detail": (
                "profile.yaml still contains placeholder email 'you@example.com'."
                if placeholder_email
                else f"Loaded profile for {config.profile.personal.full_name}."
            ),
        }
    )

    # 2. Resume PDFs check
    cache = ResumeCache(config)
    missing_pdfs: list[str] = []
    parsed_count = 0
    for r in config.resumes.resumes:
        p = config.resolve_path(r.pdf_path)
        if not p.exists():
            missing_pdfs.append(f"{r.id} -> {p}")
    if missing_pdfs:
        checks.append(
            {
                "component": "resumes.pdfs",
                "ok": False,
                "status": "WARN",
                "detail": f"Missing resume PDFs: {'; '.join(missing_pdfs)}",
            }
        )
    else:
        parsed = cache.get_parsed_resumes(allow_missing_pdf=False)
        parsed_count = len(parsed)
        checks.append(
            {
                "component": "resumes.pdfs",
                "ok": True,
                "status": "OK",
                "detail": f"All {parsed_count} resume PDFs exist and parsed cleanly.",
            }
        )

    # 3. Database health check
    try:
        await db.init_db()
        async with db.session() as sess:
            await sess.execute(text("SELECT 1"))
            paused = await db.get_state(sess, "outreach_paused", "false")
        checks.append(
            {
                "component": "sqlite.db",
                "ok": True,
                "status": "OK",
                "detail": f"SQLite ready ({config.database_url}); outreach_paused={paused}.",
            }
        )
    except Exception as exc:
        checks.append(
            {
                "component": "sqlite.db",
                "ok": False,
                "status": "FAIL",
                "detail": f"Database error: {exc}",
            }
        )

    # 4. Chrome CDP check
    cdp = await check_cdp_endpoint(config.env.chrome_cdp_url)
    checks.append(
        {
            "component": "chrome.cdp",
            "ok": bool(cdp["reachable"]),
            "status": "OK" if cdp["reachable"] else "WARN",
            "detail": (
                f"Connected to {cdp.get('browser')} at {cdp['url']}"
                if cdp["reachable"]
                else f"Chrome CDP unreachable at {cdp['url']} ({cdp.get('error')})"
            ),
        }
    )

    # 5. Gmail OAuth2 status
    gmail = GmailClient(config)
    g_status = gmail.credentials_status()
    gmail_ok = g_status["credentials_present"] and g_status["token_present"]
    checks.append(
        {
            "component": "gmail.oauth2",
            "ok": gmail_ok,
            "status": "OK" if gmail_ok else "WARN",
            "detail": (
                f"Credentials and OAuth token ready for {g_status['sender_email'] or 'sender'}."
                if gmail_ok
                else f"Missing credentials/token (creds={g_status['credentials_present']}, token={g_status['token_present']})."
            ),
        }
    )

    all_ok = all(c["status"] != "FAIL" for c in checks)
    return {"healthy": all_ok, "checks": checks}


def _day_bounds_utc(date_str: str, tz_name: str) -> tuple[datetime, datetime]:
    tz = ZoneInfo(tz_name)
    day_local = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=tz)
    next_local = day_local + timedelta(days=1)
    start_utc = day_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = next_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


async def generate_daily_report(
    config: AppConfig,
    db: Database,
    target_date: str | None = None,
) -> tuple[Path, str]:
    """Generate and persist `/reports/YYYY-MM-DD.md` summarizing daily activity."""
    tz_name = config.outreach.active_window.timezone
    tz = ZoneInfo(tz_name)
    if target_date is None:
        target_date = datetime.now(tz).strftime("%Y-%m-%d")

    start_utc, end_utc = _day_bounds_utc(target_date, tz_name)

    async with db.session() as sess:
        apps = (
            await sess.execute(
                select(Application, Job)
                .join(Job, Application.job_id == Job.id)
                .where(Application.created_at >= start_utc, Application.created_at < end_utc)
            )
        ).all()

        jobs_today = (
            await sess.execute(
                select(Job).where(Job.discovered_at >= start_utc, Job.discovered_at < end_utc)
            )
        ).scalars().all()

        hrs_today = (
            await sess.execute(
                select(HRContact).where(
                    HRContact.discovered_at >= start_utc, HRContact.discovered_at < end_utc
                )
            )
        ).scalars().all()

        emails_today = (
            await sess.execute(
                select(OutreachEmail).where(
                    OutreachEmail.created_at >= start_utc, OutreachEmail.created_at < end_utc
                )
            )
        ).scalars().all()

        open_human = (
            await sess.execute(
                select(HumanInterventionItem).where(
                    HumanInterventionItem.status == HumanQueueStatus.OPEN.value
                )
            )
        ).scalars().all()

        errors_today = (
            await sess.execute(
                select(ActionLog).where(
                    ActionLog.created_at >= start_utc,
                    ActionLog.created_at < end_utc,
                    ActionLog.level.in_(("ERROR", "WARNING")),
                )
            )
        ).scalars().all()

        total_sent, total_bounced, bounce_rate = await db.compute_bounce_stats(sess)
        paused_flag = await db.get_state(sess, "outreach_paused", "false")

    applied = [(a, j) for a, j in apps if a.status == ApplicationStatus.SUBMITTED.value]
    queued_drafts = [(a, j) for a, j in apps if a.status == ApplicationStatus.QUEUED_REVIEW.value]
    skipped = [j for j in jobs_today if j.status.startswith("SKIPPED_")]

    verified_hrs = [h for h in hrs_today if h.verification_status == VerificationStatus.VERIFIED.value]
    quarantined_hrs = [h for h in hrs_today if h.verification_status != VerificationStatus.VERIFIED.value]

    drafted_emails = [e for e in emails_today if e.status == OutreachStatus.DRAFTED.value]
    sent_emails = [e for e in emails_today if e.status == OutreachStatus.SENT.value]
    replied_emails = [e for e in emails_today if e.status == OutreachStatus.REPLIED.value]
    bounced_emails = [e for e in emails_today if e.status == OutreachStatus.BOUNCED.value]

    lines: list[str] = [
        f"# Daily Job & Outreach Digest — {target_date}",
        "",
        f"- **Timezone:** `{tz_name}`",
        f"- **Outreach Mode:** `{config.outreach.sending.mode}` | **Review Before Submit:** `{config.rules.application.review_before_submit}`",
        f"- **Bounce Rate (All-Time):** `{total_bounced}/{total_sent}` (`{bounce_rate:.1%}`) | **Circuit Breaker Paused:** `{paused_flag}`",
        "",
        "## Summary",
        f"- Applied Jobs: **{len(applied)}**",
        f"- Queued Review Drafts: **{len(queued_drafts)}**",
        f"- Skipped JDs: **{len(skipped)}**",
        f"- HR Contacts Discovered: **{len(hrs_today)}** (Verified: {len(verified_hrs)}, Quarantined: {len(quarantined_hrs)})",
        f"- HR Outreach Emails: Drafted **{len(drafted_emails)}**, Sent **{len(sent_emails)}**, Replied **{len(replied_emails)}**, Bounced **{len(bounced_emails)}**",
        f"- Open Manual Interventions (`NEEDS_HUMAN` / `REVIEW_REQUIRED`): **{len(open_human)}**",
        f"- Warnings / Errors: **{len(errors_today)}**",
        "",
        "## Applied Jobs",
    ]
    if applied:
        for a, j in applied:
            lines.append(
                f"- **{j.role_title}** @ {j.company_name} (`{j.source_name}`) — Resume: `{a.resume_id}`, Fit: `{j.fit_score or 0:.1f}`, Screenshot: `{a.screenshot_path}`"
            )
    else:
        lines.append("- None today.")

    lines.extend(["", "## Queued Application Drafts"])
    if queued_drafts:
        for a, j in queued_drafts:
            lines.append(
                f"- **{j.role_title}** @ {j.company_name} — Resume: `{a.resume_id}`, Fit: `{j.fit_score or 0:.1f}` (Status: `{a.status}`)"
            )
    else:
        lines.append("- None today.")

    lines.extend(["", "## Skipped JDs"])
    if skipped:
        for j in skipped:
            lines.append(
                f"- **{j.role_title}** @ {j.company_name} (`{j.status}`): {j.skip_reason}"
            )
    else:
        lines.append("- None today.")

    lines.extend(["", "## HR Outreach"])
    if emails_today:
        for e in emails_today:
            lines.append(
                f"- `{e.status}` -> `{e.recipient_email}` | Subject: *{e.subject}* (Step {e.sequence_step})"
            )
    else:
        lines.append("- None today.")

    lines.extend(["", "## Manual Intervention Required"])
    if open_human:
        for item in open_human:
            lines.append(
                f"- `[{item.blocker_type}]` {item.reason} | URL: {item.url} | Screenshot: `{item.screenshot_path}`"
            )
    else:
        lines.append("- Clear — no open items.")

    lines.extend(["", "## Errors & Warnings"])
    if errors_today:
        for log in errors_today:
            lines.append(f"- `[{log.level}]` ({log.stage}) {log.message}")
    else:
        lines.append("- None today.")

    content = "\n".join(lines) + "\n"
    config.reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = config.reports_dir / f"{target_date}.md"
    report_path.write_text(content, encoding="utf-8")
    return report_path, content
